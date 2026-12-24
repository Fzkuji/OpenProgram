"""``openprogram diagnostics`` — bundle contents and redaction.

The redaction assertions are the point of this file. Each fake secret
below is grepped for across *every* file in the produced zip, because a
bundle is something users post into public bug trackers: a leak here is
a leak in the worst possible place.
"""
from __future__ import annotations

import json
import zipfile

import pytest

from openprogram.state import paths

# Fake credentials planted in config. Shapes chosen to cover both
# redaction layers: key-name matching (opaque values under a sensitive
# key) and value-shape matching (recognisable prefixes anywhere).
FAKE_SECRETS = {
    "anthropic_api_key": "sk-ant-api03-" + "FAKEFAKEFAKEFAKEFAKEFAKE1234567890",
    "openai_api_key": "sk-proj-" + "ZZZZFAKEZZZZFAKEZZZZFAKE0987654321",
    "github_token": "ghp_" + "FAKEfakeFAKEfake0123456789ABCDEF",
    "aws_access_key_id": "AKIA" + "IOSFODNN7EXAMPLE",
    "google_api_key": "AIza" + "SyFAKEfakeFAKEfake0123456789ABCDEF",
    "slack_bot_token": "xoxb-" + "FAKETOKEN-notreal-notreal",
    "session_password": "hunter2hunter2hunter2",
    "opaque_secret": "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA==",
}


@pytest.fixture()
def isolated_home(tmp_path, monkeypatch):
    """Point every state path at a temp dir with a planted config."""
    home = tmp_path / "home"
    (home / ".openprogram").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())

    # The auth store is a process-wide singleton that binds its root at
    # first construction, so without this it keeps pointing at the real
    # ~/.openprogram no matter what HOME says.
    from openprogram.models.auth.store import AuthStore, set_store_for_testing
    set_store_for_testing(AuthStore(root=home / ".openprogram"))
    yield home
    set_store_for_testing(None)


def _write_config(home, extra=None):
    config = {
        "default_workdir": "/tmp/project",
        "providers": {
            "anthropic": {"api_key": FAKE_SECRETS["anthropic_api_key"]},
            "openai": {"openai_api_key": FAKE_SECRETS["openai_api_key"]},
        },
        "integrations": {
            "github_token": FAKE_SECRETS["github_token"],
            "aws_access_key_id": FAKE_SECRETS["aws_access_key_id"],
            "google_api_key": FAKE_SECRETS["google_api_key"],
            "slack_bot_token": FAKE_SECRETS["slack_bot_token"],
        },
        "session_password": FAKE_SECRETS["session_password"],
        "nested": [{"opaque_secret": FAKE_SECRETS["opaque_secret"]}],
    }
    if extra:
        config.update(extra)
    (home / ".openprogram" / "config.json").write_text(
        json.dumps(config), encoding="utf-8")


def _bundle_texts(zip_path):
    """Every file in the zip decoded as text, keyed by archive name."""
    with zipfile.ZipFile(zip_path) as zf:
        return {n: zf.read(n).decode("utf-8", "replace") for n in zf.namelist()}


@pytest.mark.slow
def test_no_secret_survives_into_the_bundle(isolated_home, tmp_path):
    """No planted credential appears verbatim anywhere in the zip."""
    from openprogram.interfaces.cli.commands.maintenance.diagnostics import build_bundle

    _write_config(isolated_home)
    # A log line carrying a secret with no dict key to match on.
    logs = isolated_home / ".openprogram" / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (isolated_home / ".openprogram" / "worker.log").write_text(
        "2026-12-23 09:00:00 GET /v1/messages\n"
        f"2026-12-23 09:00:00 Authorization: Bearer {FAKE_SECRETS['anthropic_api_key']}\n"
        f"2026-12-23 09:00:01 resolved token={FAKE_SECRETS['opaque_secret']}\n",
        encoding="utf-8",
    )
    (logs / "runtime.log").write_text(
        f"probe failed for key {FAKE_SECRETS['github_token']}\n", encoding="utf-8")

    out = tmp_path / "bundle.zip"
    build_bundle(out)
    texts = _bundle_texts(out)

    for label, secret in FAKE_SECRETS.items():
        for name, body in texts.items():
            assert secret not in body, f"{label} leaked verbatim into {name}"


@pytest.mark.parametrize("name", ["home", "张三", "Žofie O'Neil"])
def test_the_home_folder_is_in_no_file_of_the_bundle(isolated_home, tmp_path, monkeypatch, name):
    """Its name is usually the person's, and the JSON files write what is outside ASCII as escapes."""
    from openprogram.operations.diagnostics import bundle

    home = tmp_path / "users" / name
    home.mkdir(parents=True)
    monkeypatch.setattr(bundle.Path, "home", staticmethod(lambda: home))
    monkeypatch.setattr(bundle, "_config_snapshot", lambda: {"folder": str(home / "work"), "other": str(home) + "2"})
    monkeypatch.setattr(bundle, "_environment_probes", lambda: {"state": str(home / ".openprogram")})
    log = json.dumps({"cwd": str(home)}) + "\n" + str(home / "x.py")
    monkeypatch.setattr(bundle, "_log_excerpts", lambda _lines: [("logs/worker.log", log)])
    out = tmp_path / "b.zip"
    bundle.build_bundle(out)
    with zipfile.ZipFile(out) as zf:
        config = json.loads(zf.read("config.json"))
        assert config["folder"].replace("\\", "/") == "~/work" and config["other"] == str(home) + "2"
        assert json.loads(zf.read("environment.json"))["state"].replace("\\", "/") == "~/.openprogram"
        lines = zf.read("logs/worker.log").decode("utf-8").splitlines()
        assert json.loads(lines[0]) == {"cwd": "~"} and lines[1].replace("\\", "/") == "~/x.py"


def test_credential_files_are_not_collected(isolated_home, tmp_path):
    """The auth store is reported by provider name, never by content."""
    from openprogram.interfaces.cli.commands.maintenance.diagnostics import build_bundle

    _write_config(isolated_home)
    auth = isolated_home / ".openprogram" / "auth" / "anthropic"
    auth.mkdir(parents=True)
    payload = "sk-ant-oauth-CREDENTIALFILECONTENTS999"
    (auth / "credentials.json").write_text(
        json.dumps({"credentials": [{"payload": {"auth_value": payload}}]}), encoding="utf-8")

    out = tmp_path / "bundle.zip"
    build_bundle(out)
    texts = _bundle_texts(out)

    for name, body in texts.items():
        assert payload not in body, f"credential file content leaked into {name}"

    report = json.loads(texts["credentials.json"])
    assert report["providers"] == ["anthropic"]


@pytest.mark.slow
def test_bundle_has_expected_files_and_manifest(isolated_home, tmp_path):
    from openprogram.interfaces.cli.commands.maintenance.diagnostics import build_bundle

    _write_config(isolated_home)
    out = tmp_path / "bundle.zip"
    names = build_bundle(out)

    for expected in ("version.json", "config.json", "credentials.json",
                     "environment.json", "manifest.json"):
        assert expected in names

    texts = _bundle_texts(out)
    manifest = json.loads(texts["manifest.json"])
    listed = {f["name"] for f in manifest["files"]}
    # Manifest describes every file except itself.
    assert listed == set(names) - {"manifest.json"}
    assert all("source" in f for f in manifest["files"])

    # Non-secret config survives, so the snapshot is still useful.
    assert json.loads(texts["config.json"])["default_workdir"] == "/tmp/project"


def test_redact_text_leaves_ordinary_text_alone():
    from openprogram.models.auth.redaction import redact_text

    line = "Traceback: FileNotFoundError: /Users/me/projects/app/main.py line 42"
    assert redact_text(line) == line


@pytest.mark.slow
def test_command_prints_contents_and_review_warning(isolated_home, tmp_path, capsys):
    from openprogram.interfaces.cli.commands.maintenance.diagnostics import _cmd_diagnostics

    _write_config(isolated_home)
    out = tmp_path / "named.zip"
    assert _cmd_diagnostics(str(out)) == 0

    printed = capsys.readouterr().out
    assert "manifest.json" in printed
    assert "Review the contents yourself before sharing" in printed
    assert out.exists()


def test_parser_accepts_diagnostics_command():
    from openprogram.interfaces.cli.application import build_parser

    args = build_parser().parse_args(["diagnostics", "--output", "/tmp/x.zip"])
    assert (args.command, args.output) == ("diagnostics", "/tmp/x.zip")


def test_the_home_directory_is_not_named(isolated_home, monkeypatch):
    from openprogram.operations.diagnostics import bundle

    home = str(isolated_home)
    text = json.dumps({"state": home + "/.openprogram", "other": home + "-2/x"})
    cleaned = json.loads(bundle._without_home(text))
    assert cleaned == {"state": "~/.openprogram", "other": home + "-2/x"}
    assert bundle._without_home(f"in {home.replace(chr(92), '/')}.") == "in ~."


def test_the_report_names_no_path(isolated_home):
    from openprogram.operations.diagnostics import bundle

    facts = bundle.report_facts()
    assert facts["issue_url"].endswith("/issues/new") and facts["version"]
    assert str(isolated_home) not in "".join(facts.values())
