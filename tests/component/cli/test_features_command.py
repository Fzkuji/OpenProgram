"""``openprogram features``: the Settings > Features list and its downloads from a terminal."""
from openprogram.interfaces.cli import parser as cli_parser
from openprogram.interfaces.cli.commands.maintenance import features as command
from openprogram.interfaces.server import optional_features as features


def _row(**changes):
    row = {"id": "thing", "group": "agent", "label": "Thing", "state": "not_installed", "progress": None,
           "error": "", "size": "about 1 MB", "used": None, "detail": "", "unavailable": "", "covered": False}
    return {**row, **changes}


def test_the_list_says_what_each_feature_takes_or_would_bring(monkeypatch, capsys):
    rows = [_row(), _row(id="kept", label="Kept", state="installed", used=574_042_112, size=""),
            _row(id="never", label="Never", group="voice", unavailable="Needs whisper.cpp first."),
            _row(id="spare", label="Spare", covered=True, detail="Using Google Chrome", size="about 150 MB")]
    groups = [{"id": "agent", "label": "Agent"}, {"id": "voice", "label": "Voice"}]
    monkeypatch.setattr(features, "report", lambda wait_for_sizes=False: {
        "groups": groups, "features": rows,
        "browsers": [{"label": "Safari", "engine": "safari", "ready": True}]})
    assert command.cmd_features_list() == 0
    out = capsys.readouterr().out
    # Each feature is listed under its group, in the groups' order.
    assert out.index("Agent") < out.index("Thing") < out.index("Voice") < out.index("Never")
    assert "Spare: not needed · Using Google Chrome · download about 150 MB" in out
    assert "thing  Thing: not installed · download about 1 MB" in out
    assert "kept   Kept: installed · 547 MB" in out
    assert "Never: not available: Needs whisper.cpp first." in out
    assert "Safari: ready" in out


def test_install_and_uninstall_name_a_feature_and_report_the_outcome(monkeypatch, capsys):
    calls = []

    def download_now(identifier, progress):
        if identifier != "thing":
            raise features.UnknownFeature(identifier)
        progress(0.5)
        progress(1.0)
        calls.append(identifier)
        return True

    monkeypatch.setattr(features, "download_now", download_now)
    monkeypatch.setattr(features, "uninstall", lambda identifier: calls.append(f"-{identifier}"))
    assert command.cmd_features_install("thing") == 0
    assert command.cmd_features_install("nothing") == 2
    assert command.cmd_features_uninstall("thing") == 0
    out = capsys.readouterr()
    assert "downloading 100%" in out.out and "thing: installed" in out.out and "thing: uninstalled" in out.out
    assert "no feature is called 'nothing'" in out.err
    assert calls == ["thing", "-thing"]


def test_the_command_is_parsed_with_its_verbs():
    parsed = cli_parser.build_parser().parse_args(["features", "install", "background_browser"])
    assert (parsed.command, parsed.features_verb, parsed.feature) == ("features", "install", "background_browser")


def test_update_downloads_again_what_an_earlier_version_installed_and_the_list_says_so(monkeypatch, capsys):
    rows = [_row(id="old", label="Old", state="installed", outdated=True), _row(id="kept", label="Kept",
            state="installed", used=1 << 20, size="")]
    monkeypatch.setattr(features, "report", lambda wait_for_sizes=False: {
        "groups": [{"id": "agent", "label": "Agent"}], "features": rows, "browsers": []})
    assert command.cmd_features_list() == 0
    assert "Old: an earlier version's · `openprogram features update` downloads it again" in capsys.readouterr().out

    calls = []

    def download_now(identifier, progress, *, update=False):
        progress(1.0)
        calls.append((identifier, update))
        return True

    monkeypatch.setattr(features, "download_now", download_now)
    assert command.cmd_features_update() == 0
    assert calls == [("old", True)]
    assert "updating old 100%" in capsys.readouterr().out
    rows[0]["outdated"] = False
    assert command.cmd_features_update() == 0
    assert "every feature is this version's" in capsys.readouterr().out
    parsed = cli_parser.build_parser().parse_args(["features", "update"])
    assert (parsed.command, parsed.features_verb) == ("features", "update")


def test_a_row_says_whether_it_is_an_earlier_versions(monkeypatch):
    feature = features.Feature("thing", "Thing", "东西", "", "", lambda: {"installed": True},
                               lambda progress: None, lambda: None, lambda: (), outdated=lambda: True)
    monkeypatch.setattr(features, "FEATURES", (feature,))
    monkeypatch.setattr(features, "_provided_features", lambda: ())
    monkeypatch.setattr(features, "_browsers", lambda: [])
    monkeypatch.setattr(features, "_used", lambda feature, wait: None)
    assert features.report()["features"][0]["outdated"] is True
