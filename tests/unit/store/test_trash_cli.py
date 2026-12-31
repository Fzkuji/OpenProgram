import os

import pytest


def _record_one_deletion(tmp_path, monkeypatch):
    from openprogram.host.sandbox.recoverable_delete import move_to_trash

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    source = tmp_path / "deleted.txt"
    source.write_text("recover")
    trash_root = home / ".openprogram" / "trash" / "session-one" / "turn-two"
    return source, move_to_trash(source, trash_root=trash_root)


def test_trash_list_reports_records_and_capture_limit(tmp_path, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.maintenance.trash import _cmd_trash_list

    source, entry = _record_one_deletion(tmp_path, monkeypatch)

    assert _cmd_trash_list() == 0

    output = capsys.readouterr().out
    assert entry["id"] in output
    assert str(source) in output
    assert "available" in output
    assert "Not covered: absolute paths such as /bin/rm" in output


def test_trash_restore_finds_record_without_overwriting(tmp_path, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.maintenance.trash import _cmd_trash_restore

    source, entry = _record_one_deletion(tmp_path, monkeypatch)

    assert _cmd_trash_restore(entry["id"]) == 0
    assert source.read_text() == "recover"
    assert str(source) in capsys.readouterr().out

    assert _cmd_trash_restore(entry["id"]) == 1
    assert "Refusing to overwrite existing path" in capsys.readouterr().err


@pytest.mark.parametrize("name", [".env", ".mcp.json"])
def test_a_refused_restore_says_where_the_item_is_kept(tmp_path, monkeypatch, capsys, name):
    from openprogram.host.sandbox.recoverable_delete import move_to_trash
    from openprogram.interfaces.cli.commands.maintenance.trash import _cmd_trash_restore

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    source = tmp_path / name
    source.write_text("KEY=1")
    entry = move_to_trash(source, trash_root=tmp_path / "state" / "trash" / "s1" / "e1")

    assert _cmd_trash_restore(entry["id"]) == 1

    message = capsys.readouterr().err
    assert "refusing to restore" in message and f"kept at {entry['trash_path']}" in message
    with open(entry["trash_path"], encoding="utf-8") as kept:
        assert kept.read() == "KEY=1"
    assert not source.exists()


def test_trash_parser_exposes_list_and_restore_verbs():
    from openprogram.interfaces.cli.application import build_parser

    list_args = build_parser().parse_args(["trash", "list"])
    restore_args = build_parser().parse_args(["trash", "restore", "entry-id"])

    assert (list_args.command, list_args.trash_verb) == ("trash", "list")
    assert (restore_args.command, restore_args.trash_verb, restore_args.entry_id) == (
        "trash",
        "restore",
        "entry-id",
    )


def test_the_size_limit_leaves_the_last_day_and_removes_one_large_run_before_many_small_ones(tmp_path):
    from openprogram.host.sandbox.trash_retention import Policy, prune

    now = 1_800_000_000.0

    def run(name, size, hours):
        folder = tmp_path / "owner" / name
        folder.mkdir(parents=True)
        (folder / "manifest.jsonl").write_bytes(b"x" * size)
        for path in (folder / "manifest.jsonl", folder):
            os.utime(path, (now - hours * 3600,) * 2)
        return folder

    small, large, larger_today = run("small", 10, 480), run("large", 900, 25), run("today", 900, 1)

    assert prune(tmp_path, Policy(max_age_days=30, max_bytes=100), now=now) == [large]
    assert small.exists() and larger_today.exists()
