"""External harness readable roots in ``attachments``."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.state import attachments as att
from tests.support.conversations import keep_conversation


SID_AG = "local_ag_1"
SID_OTHER = "local_ag_2"
SID_BAD = "local_ag_bad"
SID_CODEX = "local_cx_1"
AG_ID = "ed95a908-5c2b-4584-87e4-8065f5b83e5e"
AG_OTHER_ID = "11111111-2222-3333-4444-555555555555"


def _write(path: Path, data: bytes = b"PNG") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    state = home / ".openprogram"
    project_dir = tmp_path / "other-project"
    project_dir.mkdir(parents=True)
    cwd_dir = tmp_path / "codex-cwd"
    cwd_dir.mkdir(parents=True)
    ag_home = home / ".gemini" / "antigravity"
    ag_brain = ag_home / "brain" / AG_ID
    ag_other_brain = ag_home / "brain" / AG_OTHER_ID
    ag_brain.mkdir(parents=True)
    ag_other_brain.mkdir(parents=True)

    keep_conversation(
        state, SID_AG,
        imported_from={"agent": "antigravity", "source_id": AG_ID, "cwd": str(cwd_dir)},
    )
    keep_conversation(
        state, SID_OTHER,
        imported_from={"agent": "antigravity", "source_id": AG_OTHER_ID, "cwd": str(cwd_dir)},
    )
    keep_conversation(
        state, SID_CODEX,
        imported_from={"agent": "codex", "source_id": "cx-1", "cwd": str(cwd_dir)},
    )

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr(
        "openprogram.state.store.session.session_store.shared._default_store", None)
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(ag_home))

    from openprogram.state.store.project import project_store
    bound = SimpleNamespace(id="proj-other", path=str(project_dir), is_default=False, machine_id="local")
    monkeypatch.setattr(project_store, "project_for_session", lambda _sid: bound)
    monkeypatch.setattr(project_store, "folder_is_here", lambda _proj: True)
    return SimpleNamespace(
        home=home, state=state, project_dir=project_dir, cwd_dir=cwd_dir,
        ag_home=ag_home, ag_brain=ag_brain, ag_other_brain=ag_other_brain,
    )


def test_antigravity_brain_media_resolves_only_for_its_own_session(env) -> None:
    own_img = _write(env.ag_brain / "opt_b_table.png")
    other_img = _write(env.ag_other_brain / "secret_chart.png")
    secret_env = _write(env.ag_brain / ".env", b"API_KEY=123")
    sys_log = _write(env.ag_brain / ".system_generated" / "logs" / "transcript_full.jsonl", b"{}")

    own_roots = att.readable_roots(SID_AG)
    assert att.resolve_within(own_img, own_roots) == own_img.resolve()
    # Another conversation's brain dir stays refused.
    assert att.resolve_within(other_img, own_roots) is None
    # Dot-files and .system_generated stay refused under WorkdirRoot.
    assert att.resolve_within(secret_env, own_roots) is None
    assert att.resolve_within(sys_log, own_roots) is None
    # A different session cannot read the first session's artifact.
    other_roots = att.readable_roots(SID_OTHER)
    assert att.resolve_within(own_img, other_roots) is None
    assert att.resolve_within(other_img, other_roots) == other_img.resolve()
    # sendable_roots stays narrow: brain dir is never exposed to send_file.
    assert att.resolve_within(own_img, att.sendable_roots(SID_AG)) is None


@pytest.mark.parametrize("bad_source_id", ["../" + AG_OTHER_ID, "..", ".", "", "a/b", "a\\b", ".hidden"])
def test_antigravity_rejects_traversal_in_source_id(env, bad_source_id: str) -> None:
    other_img = _write(env.ag_other_brain / "target.png")
    keep_conversation(
        env.state, SID_BAD,
        imported_from={"agent": "antigravity", "source_id": bad_source_id},
    )
    roots = att.readable_roots(SID_BAD)
    assert att.resolve_within(other_img, roots) is None
    assert att.resolve_within(env.ag_home / "brain", roots) is None


def test_antigravity_brain_symlink_escape_is_refused(env) -> None:
    outside = _write(env.home / "outside.txt", b"secret")
    link = env.ag_brain / "escape.txt"
    link.symlink_to(outside)
    assert att.resolve_within(link, att.readable_roots(SID_AG)) is None


def test_antigravity_brain_intra_brain_symlink_alias_is_refused(env) -> None:
    other_img = _write(env.ag_other_brain / "private.png", b"other")
    alias_id = "22222222-3333-4444-5555-666666666666"
    alias_dir = env.ag_home / "brain" / alias_id
    alias_dir.symlink_to(env.ag_other_brain)
    keep_conversation(
        env.state, "local_ag_alias",
        imported_from={"agent": "antigravity", "source_id": alias_id},
    )
    roots = att.readable_roots("local_ag_alias")
    assert att.resolve_within(alias_dir / "private.png", roots) is None
    assert att.resolve_within(other_img, roots) is None


def test_imported_cwd_inside_sensitive_dirs_is_refused(env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: env.home))
    ssh_cfg = _write(env.home / ".ssh" / "config", b"Host secret")
    lib_file = _write(env.home / "Library" / "Keychains" / "login.keychain-db", b"K")
    other_brain_img = _write(env.ag_other_brain / "secret_chart.png", b"PNG")
    state_file = _write(env.state / "config.yaml", b"token: x")

    # External ANTIGRAVITY_HOME outside $HOME must also be refused.
    ext_ag_home = env.home.parent / "ext-antigravity"
    ext_other_img = _write(ext_ag_home / "brain" / AG_OTHER_ID / "other.png", b"PNG")
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(ext_ag_home))

    for sid, bad_cwd, probe in [
        ("local_cwd_ssh", ssh_cfg.parent, ssh_cfg),
        ("local_cwd_lib", lib_file.parent.parent, lib_file),
        ("local_cwd_brain", env.ag_home / "brain", other_brain_img),
        ("local_cwd_ext_brain", ext_ag_home / "brain", ext_other_img),
        ("local_cwd_ext_ag", ext_ag_home, ext_other_img),
        ("local_cwd_state", env.state, state_file),
    ]:
        keep_conversation(
            env.state, sid,
            imported_from={"agent": "codex", "source_id": sid, "cwd": str(bad_cwd)},
        )
        assert att.resolve_within(probe, att.readable_roots(sid)) is None, (sid, bad_cwd, probe)


def test_imported_cwd_resolves_for_non_default_project_with_secret_guards(env) -> None:
    output = _write(env.cwd_dir / "outputs" / "Downhill-EP01.mp4", b"video")
    env_file = _write(env.cwd_dir / ".env", b"SECRET=1")
    ssh_key = _write(env.cwd_dir / ".ssh" / "id_rsa", b"KEY")
    creds = _write(env.cwd_dir / "credentials.json", b"{}")

    roots = att.readable_roots(SID_CODEX)
    assert att.resolve_within(output, roots) == output.resolve()
    assert att.resolve_within(env_file, roots) is None
    assert att.resolve_within(ssh_key, roots) is None
    assert att.resolve_within(creds, roots) is None
    # sendable_roots stays narrow.
    assert att.resolve_within(output, att.sendable_roots(SID_CODEX)) is None


def test_imported_cwd_at_filesystem_root_is_ignored(env) -> None:
    root_path = Path(env.cwd_dir).anchor
    keep_conversation(
        env.state, "local_root_cwd",
        imported_from={"agent": "codex", "source_id": "cx-root", "cwd": root_path},
    )
    roots = att.readable_roots("local_root_cwd")
    assert Path(root_path) not in roots
    assert not any(r == Path(root_path) for r in roots)
