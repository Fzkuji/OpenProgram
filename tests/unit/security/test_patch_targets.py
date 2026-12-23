"""The permission checks and apply_patch agree on the files a patch changes."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.programs.tools.files import _post_edit_sync, apply_patch
from openprogram.runtime.permissions import identity
from openprogram.runtime.permissions.file_safety import written_targets
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.rule import parse_command
from openprogram.runtime.permissions.policy import match_rule
from openprogram.runtime.verification import extract_edited_paths
from openprogram.state.worktree.context import reset_worktree, set_worktree

SPELLINGS = ["*** Move to: {}", "*** Move to:{}", "*** Move to:   {}  ", "*** Move to:\t{}"]


@pytest.fixture
def folders(tmp_path, monkeypatch):
    monkeypatch.setattr(_post_edit_sync, "sync_after_file_mutation", lambda *_args, **_options: "")
    monkeypatch.setattr(identity, "unattended", lambda _req: True)
    monkeypatch.setattr(identity, "audit_path", lambda *_args: None)
    work, secret = tmp_path.resolve() / "work", tmp_path.resolve() / "secret"
    work.mkdir()
    (work / "a").write_text("one\n")
    token = set_worktree(str(work))
    yield work, secret
    reset_worktree(token)


def _violation(patch):
    return identity.scope_violation("apply_patch", {"patch": patch}, SimpleNamespace(source="mcp", session_id="s"))


@pytest.mark.parametrize("spelling", SPELLINGS, ids=ascii)
@pytest.mark.parametrize("hunk", ["", "@@\n-one\n+two\n"], ids=["whole", "hunk"])
def test_a_moves_destination_is_judged_however_its_header_is_spelled(folders, spelling, hunk):
    work, secret = folders
    patch = (f"*** Begin Patch\n*** Update File: {work}/a\n{spelling.format(secret / 'a')}\n"
             f"{hunk}*** End Patch")
    call = {"patch": patch}
    assert parse_command("apply_patch", call).split("\x1e") == [str(work / "a"), str(secret / "a")]
    assert match_rule(PermissionRules(deny=[f"apply_patch({secret}/**)"]), "apply_patch", call)[0] == "deny"
    assert match_rule(PermissionRules(allow=[f"apply_patch({work}/**)"]), "apply_patch", call)[0] is None
    assert _violation(patch) == "apply a patch outside its working directories"
    assert extract_edited_paths("apply_patch", call) == [str(secret / "a")]
    # What the checks saw is what the tool does.
    assert written_targets("apply_patch", call) == [str(work / "a"), str(secret / "a")]
    assert "Moved " in apply_patch.execute(patch)
    assert (secret / "a").exists() and not (work / "a").exists()


def test_paths_reach_the_rules_as_the_patch_writes_them(folders, monkeypatch):
    work, _secret = folders
    monkeypatch.setenv("HOME", str(work))
    monkeypatch.setenv("USERPROFILE", str(work))
    patch = ("*** Begin Patch\n*** Add File: mesh://node/app/a.py\n+x\n*** Add File: ~/b\n+x\n"
             "*** Delete File: sub/c\n*** End Patch")
    mesh, home, relative = parse_command("apply_patch", {"patch": patch}).split("\x1e")
    assert mesh.replace("\\", "/") == "mesh:/node/app/a.py"
    assert (home, relative.replace("\\", "/")) == (str(work / "b"), "sub/c")


def test_text_that_only_looks_like_a_header_names_no_file(folders):
    work, secret = folders
    patch = (f"*** Begin Patch\n*** Add File: {work}/notes\n+x\u2028*** Delete File: {secret}/a\n"
             "*** End Patch")
    assert parse_command("apply_patch", {"patch": patch}) == str(work / "notes")
    assert _violation(patch) is None
    assert not identity.destructive_delete("apply_patch", {"patch": patch})


@pytest.mark.parametrize("patch", [
    "*** Update File: {work}/a\n*** Move to:{secret}/a",
    "*** Begin Patch\n*** Update File: {work}/a\n@@\n-one\n+two\n*** Move to:{secret}/a\n*** End Patch",
    "*** Begin Patch\n*** Add File: {work}/b\n+x\n*** Move to:{secret}/a\n*** End Patch",
])
def test_a_patch_the_tool_cannot_read_is_refused_unattended_and_still_denied(folders, patch):
    work, secret = folders
    text = patch.format(work=work, secret=secret)
    assert apply_patch.execute(text).startswith("Error parsing patch")
    assert _violation(text) == "apply a patch whose target paths cannot be read"
    assert match_rule(PermissionRules(deny=[f"apply_patch({secret}/**)"]), "apply_patch", {"patch": text})[0] == "deny"
