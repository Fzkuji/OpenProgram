"""The permission checks and apply_patch agree on the files a patch changes."""
from __future__ import annotations

import os
import shlex
import tempfile
from types import SimpleNamespace

import pytest

from openprogram.programs.tools.files import _post_edit_sync, apply_patch
from openprogram.runtime.permissions import identity, policy
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.runtime.permissions.file_safety import written_targets
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.rule import parse_command
from openprogram.runtime.permissions.policy import match_rule
from openprogram.runtime.security.dataflow_firewall import classify_sink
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
    assert _violation(patch) == "write outside its working directories"
    assert extract_edited_paths("apply_patch", call) == [str(secret / "a")]
    # What the checks saw is what the tool does.
    assert written_targets("apply_patch", call) == [str(work / "a"), str(secret / "a")]
    assert "Moved " in apply_patch.execute(patch)
    assert (secret / "a").exists() and not (work / "a").exists()


def test_paths_reach_the_rules_as_the_patch_writes_them(folders, monkeypatch):
    work, _secret = folders
    monkeypatch.setenv("HOME", str(work))
    monkeypatch.setenv("USERPROFILE", str(work))
    patch = ("*** Begin Patch\n*** Add File: machine://node/app/a.py\n+x\n*** Add File: ~/b\n+x\n"
             "*** Delete File: sub/c\n*** End Patch")
    machine, home, relative = parse_command("apply_patch", {"patch": patch}).split("\x1e")
    assert machine.replace("\\", "/") == "machine:/node/app/a.py"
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
    assert _violation(text) == "call apply_patch without a target path that can be read"
    assert match_rule(PermissionRules(deny=[f"apply_patch({secret}/**)"]), "apply_patch", {"patch": text})[0] == "deny"


def _writes_of(path):
    """Calls of every file tool that write ``path``."""
    def patch(*lines):
        return "apply_patch", {"patch": "\n".join(["*** Begin Patch", *lines, "*** End Patch"])}

    return {
        "edit": ("edit", {"file_path": path, "old_string": "a", "new_string": "b"}),
        "update": patch(f"*** Update File: {path}", "@@", "-a", "+b"),
        "delete": patch(f"*** Delete File: {path}"),
        "move": patch("*** Update File: a", f"*** Move to: {path}"),
        "second": patch("*** Add File: new", "+x", f"*** Add File: {path}", "+x"),
        "translate": ("translate_document", {"file_path": "report.docx", "language": "de", "output_path": path}),
    }


@pytest.mark.parametrize(
    "place",
    [".git/hooks/pre-commit", ".bashrc", "docs/profile.ps1", "../other/a.txt", "src/a.txt", ".env", ".mcp.json"],
)
@pytest.mark.parametrize("home", ["project", ".openprogram/worktrees/w1"])
def test_every_file_tool_asks_about_the_files_an_edit_asks_about(tmp_path, monkeypatch, place, home):
    from openprogram.programs import get_agent_tool

    monkeypatch.setattr(identity, "temporary_folders", list)  # The project itself lies in one here.
    project = tmp_path.resolve() / home
    project.mkdir(parents=True)
    wanted = "allow" if place in {"src/a.txt", ".env", ".mcp.json"} else "ask"
    token = set_worktree(str(project))
    try:
        for mode in ("auto", "acceptEdits"):
            req = SimpleNamespace(session_id="s-written-files", user_text="work", agent_id="main", source="web",
                                  permission_mode=mode, permission_rules=None, **local_owner_authority())
            for form, (name, args) in _writes_of(str(project / place)).items():
                found = policy.permission_decision(get_agent_tool(name), req, args)
                assert found.outcome == wanted, (mode, form, found)
        # In Auto the same action by a command is judged the same.
        req.permission_mode = "auto"
        target = shlex.quote(place)
        for command in (f"echo x >> {target}", f"cp a {target}", f"rm -rf {target}", f"mv {target} b", f"cat a | tee -a {target}",
                        f"sed -i '' '/^x/d' {target}", f"cd docs && touch ../{target}", f"bash -c 'rm {target}'",
                        f"find {target} -delete"):
            found = policy.permission_decision(get_agent_tool("bash"), req, {"command": command})
            assert found.outcome == wanted, (command, found)
    finally:
        reset_worktree(token)


def test_auto_leaves_the_folder_for_temporary_files_and_devices_alone():
    from openprogram.programs import get_agent_tool

    outside = os.path.join(tempfile.gettempdir(), "x.txt")
    req = SimpleNamespace(session_id="s-temporary", user_text="work", agent_id="main", source="web",
                          permission_mode="auto", permission_rules=None, **local_owner_authority())
    for name, args in (("write", {"file_path": outside, "content": "x"}), ("bash", {"command": f"echo x > {shlex.quote(outside)}"}),
                       ("bash", {"command": "make x > /dev/stderr 2>/dev/null"})):
        assert policy.permission_decision(get_agent_tool(name), req, args).outcome == "allow", args


def test_the_firewall_sees_the_files_a_patch_writes(folders):
    work, _secret = folders
    hook, secrets = str(work / ".git" / "hooks" / "pre-commit"), str(work / ".env")
    assert {classify_sink(*call) for call in _writes_of(hook).values()} == {"file_write_external"}
    # Its match is refused and not asked about: an edit of .env stays possible.
    assert {classify_sink(*call) for call in _writes_of(secrets).values()} == {None}
