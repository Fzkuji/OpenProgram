"""Whether a browser with no window can be started here, which one is tried, and the Chromium download."""
import os
import sys

import pytest

from openprogram.host.resources import background_browser


def _chromium(folder, name=None, complete=True):
    """A Chromium folder; by default the build the installed Playwright starts."""
    name = name or min(next((names for names in background_browser._wanted() if any(
        n.startswith("chromium-") for n in names)), {"chromium-1223"}))  # any will do without Playwright here
    (folder / name).mkdir(parents=True)
    if complete:
        (folder / name / "INSTALLATION_COMPLETE").write_text("")


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """A state folder and a Playwright cache of the test's own, and no folder named by the environment."""
    from openprogram.state import paths
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(background_browser, "_default_cache", lambda: tmp_path / "cache")
    monkeypatch.setattr(background_browser, "_found", None)
    return tmp_path / "state" / "extras" / "playwright", tmp_path / "cache"


def test_a_browser_is_there_when_one_was_downloaded_or_the_user_has_chrome(_no_browser_of_its_own, monkeypatch, tmp_path):
    available = _no_browser_of_its_own
    monkeypatch.setattr(background_browser, "_found", None)
    monkeypatch.setattr(background_browser, "_installed", lambda: False)
    monkeypatch.setattr(background_browser, "_has_playwright", lambda: True)
    if not background_browser._wanted():
        pytest.skip("Playwright names the builds it runs, and it is not installed")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    assert available() is False
    # A download that stopped half way left a folder without the marker: not a browser.
    _chromium(tmp_path, "chromium-1200", complete=False)
    assert available() is False
    # A miss is looked for again: the browser can arrive after the process started.
    _chromium(tmp_path)
    assert available() is True
    monkeypatch.setattr(background_browser, "_found", None)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "none"))
    monkeypatch.setattr(background_browser, "_installed", lambda: True)
    assert available() is True


def test_the_shipped_browser_is_tried_before_the_users_and_the_last_failure_is_raised():
    tried = []

    class _Chromium:
        def launch(self, headless, **options):
            tried.append((headless, options.get("channel", "")))
            if options.get("channel") != "chrome":
                raise RuntimeError("missing")
            return "browser"

    playwright = type("P", (), {"chromium": _Chromium()})()
    assert background_browser.launch(playwright) == "browser"
    assert tried == [(True, "chromium"), (True, ""), (True, "chrome")]

    class _Never:
        def launch(self, headless, **options):
            raise RuntimeError(options.get("channel", "bundled"))

    try:
        background_browser.launch(type("P", (), {"chromium": _Never()})())
    except RuntimeError as exc:
        assert str(exc) == "msedge"
    else:
        raise AssertionError("no browser started, yet no failure")



def test_the_browser_is_kept_with_the_state_unless_only_playwrights_cache_has_one(folders, monkeypatch, tmp_path):
    own, cache = folders
    assert background_browser.folder() == own and not background_browser.downloaded()
    # A source checkout after `playwright install`: that Chromium is used, and is not OpenProgram's to delete.
    _chromium(cache)
    assert background_browser.folder() == cache
    assert background_browser.downloaded() and not background_browser.removable()
    _chromium(own)
    assert background_browser.folder() == own and background_browser.removable()
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "named"))
    assert background_browser.folder() == tmp_path / "named" and not background_browser.removable()


def test_playwrights_driver_is_started_with_the_folder_and_the_process_keeps_its_environment(folders, monkeypatch):
    own, _cache = folders
    with background_browser.driver_environment():
        assert os.environ["PLAYWRIGHT_BROWSERS_PATH"] == str(own)
    assert "PLAYWRIGHT_BROWSERS_PATH" not in os.environ
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/somewhere/else")
    with background_browser.driver_environment():
        assert os.environ["PLAYWRIGHT_BROWSERS_PATH"] == "/somewhere/else"
    assert os.environ["PLAYWRIGHT_BROWSERS_PATH"] == "/somewhere/else"


class _Install:
    """`playwright install`, as a process: what it prints, how it ends, and what it leaves."""

    def __init__(self, lines, code=0, leaves=None):
        self.stdout, self.code, self.leaves, self.calls = iter(lines), code, leaves, []

    def __call__(self, command, env, **_options):
        self.calls.append((command, env))
        if self.leaves is not None:
            _chromium(self.leaves)
        return self

    def wait(self):
        return self.code


def test_a_download_reports_its_progress_and_leaves_the_browser_in_the_folder(folders, monkeypatch):
    own, _cache = folders
    monkeypatch.setattr(background_browser, "_has_playwright", lambda: True)
    monkeypatch.setattr(sys, "platform", "darwin")
    install = _Install(["Downloading Chromium 140.0 (playwright build v1223) from https://cdn/chromium.zip\n",
                        "|■■■■      |  40% of 141.9 MiB\n", "|■■■■■■■■■■| 100% of 141.9 MiB\n",
                        "Chromium 140.0 downloaded to /x\n",
                        "Downloading FFMPEG playwright build v1011 from https://cdn/ffmpeg.zip\n",
                        "|■■■■■     |  50% of 1.3 MiB\n"], leaves=own)
    monkeypatch.setattr(background_browser.subprocess, "Popen", install)
    seen = []
    background_browser.download(seen.append)
    # FFmpeg's own percentages are not the browser's.
    assert seen == [0.4, 1.0]
    command, environment = install.calls[0]
    assert command == [sys.executable, "-I", "-m", "playwright", "install", "chromium", "--no-shell"]
    assert environment["PLAYWRIGHT_BROWSERS_PATH"] == str(own)
    assert background_browser.downloaded() and background_browser.removable()
    background_browser.remove()
    assert not own.exists() and not background_browser.downloaded()


def test_a_bare_linux_server_also_gets_the_headless_shell(folders, monkeypatch):
    own, _cache = folders
    monkeypatch.setattr(background_browser, "_has_playwright", lambda: True)
    monkeypatch.setattr(sys, "platform", "linux")
    install = _Install(["Downloading Chromium 140.0 (playwright build v1223) from https://cdn/chromium.zip\n",
                        "|■■■■■     |  50% of 170.1 MiB\n", "|■■■■■■■■■■| 100% of 170.1 MiB\n",
                        "Downloading Chromium Headless Shell 140.0 (playwright build v1223) from https://cdn/shell.zip\n",
                        "|■■■■■     |  50% of 104.3 MiB\n", "|■■■■■■■■■■| 100% of 104.3 MiB\n"], leaves=own)
    monkeypatch.setattr(background_browser.subprocess, "Popen", install)
    seen = []
    background_browser.download(seen.append)
    assert install.calls[0][0][-2:] == ["install", "chromium"]
    # The two downloads share one bar, which never goes back.
    assert seen == [0.25, 0.5, 0.75, 1.0]


def test_a_download_that_fails_says_why_and_leaves_no_browser(folders, monkeypatch):
    monkeypatch.setattr(background_browser, "_has_playwright", lambda: True)
    monkeypatch.setattr(background_browser.subprocess, "Popen", _Install(
        ["Downloading Chromium 140.0 from https://cdn/chromium.zip\n",
         "Error: getaddrinfo ENOTFOUND cdn.playwright.dev\n", "Failed to install browsers\n"], code=1))
    with pytest.raises(background_browser.DownloadFailed, match="Failed to install browsers"):
        background_browser.download()
    assert not background_browser.downloaded()


def test_only_openprograms_own_folder_is_ever_deleted(folders):
    _own, cache = folders
    _chromium(cache)
    background_browser.remove()
    assert (cache / "chromium-1223").is_dir()


def test_only_the_chromium_this_playwright_starts_counts_and_an_earlier_one_is_outdated(folders, monkeypatch):
    own, cache = folders
    monkeypatch.setattr(background_browser, "_wanted",
                        lambda: [{"chromium-1223"}, {"chromium_headless_shell-1223"}])
    # What an earlier Playwright downloaded: it cannot start this one's.
    _chromium(own, "chromium-1208")
    _chromium(own, "chromium_headless_shell-1208")
    assert not background_browser.downloaded() and background_browser.outdated()
    # Either build of this one's will do.
    _chromium(own, "chromium_headless_shell-1223")
    assert background_browser.downloaded() and not background_browser.outdated()


def test_the_wanted_builds_are_read_from_the_installed_playwright():
    pytest.importorskip("playwright")
    wanted = background_browser._wanted()
    assert len(wanted) == 2
    assert all(len(names) >= 1 for names in wanted)
    assert {name.rsplit("-", 1)[0] for names in wanted for name in names} == {"chromium", "chromium_headless_shell"}


def test_nothing_downloaded_is_not_outdated(folders, monkeypatch):
    monkeypatch.setattr(background_browser, "_wanted", lambda: [{"chromium-1223"}])
    assert not background_browser.outdated()


_ALL_LIBRARIES = "\n".join(f"\t{library} (libc6,x86-64) => /usr/lib/{library}"
                            for library, _, _ in background_browser._LINUX_LIBRARIES)


def test_linux_names_the_packages_chromium_still_needs(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(background_browser, "_installed", lambda: False)
    monkeypatch.setattr(background_browser, "_time64", lambda: False)
    cache = _ALL_LIBRARIES.replace("libnss3.so", "x").replace("libasound.so.2", "x")
    assert background_browser.missing_libraries(cache) == ["libnss3", "libasound2"]
    assert background_browser.missing_libraries(_ALL_LIBRARIES) == []
    # Ubuntu 24.04 and Debian 13 renamed some packages for 64-bit time.
    monkeypatch.setattr(background_browser, "_time64", lambda: True)
    assert background_browser.missing_libraries(cache) == ["libnss3", "libasound2t64"]


def test_chrome_on_linux_a_linker_that_cannot_be_asked_and_other_systems_need_nothing(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(background_browser, "_installed", lambda: True)
    assert background_browser.missing_libraries("") == []
    assert background_browser.missing_libraries("libc.so.6") == []
    monkeypatch.setattr(background_browser, "_installed", lambda: False)
    assert background_browser.missing_libraries("") == []
    monkeypatch.setattr(sys, "platform", "darwin")
    assert background_browser.missing_libraries("libc.so.6") == []


def test_the_warning_gives_the_apt_line_where_there_is_apt(monkeypatch):
    monkeypatch.setattr(background_browser.shutil, "which", lambda name: "/usr/bin/apt-get" if name == "apt-get" else None)
    english, chinese = background_browser.libraries_warning(["libnss3", "libgbm1"])
    assert english.endswith("sudo apt-get update && sudo apt-get install -y libnss3 libgbm1")
    assert chinese.endswith("sudo apt-get update && sudo apt-get install -y libnss3 libgbm1")
    monkeypatch.setattr(background_browser.shutil, "which", lambda name: None)
    english, _ = background_browser.libraries_warning(["libnss3"])
    assert "package manager" in english and english.endswith(": libnss3")


def test_the_features_row_and_the_host_feature_say_what_chromium_waits_for(monkeypatch):
    from openprogram.interfaces.server import host_features, optional_features
    monkeypatch.setattr(background_browser, "missing_libraries", lambda: ["libnss3"])
    monkeypatch.setattr(background_browser, "removable", lambda: True)
    monkeypatch.setattr(background_browser, "available", lambda: True)
    monkeypatch.setattr(background_browser.shutil, "which", lambda name: "/usr/bin/apt-get" if name == "apt-get" else None)
    found = optional_features._browser_probe()
    assert found["installed"] and "libnss3" in found["warning"] and "libnss3" in found["warning_zh"]
    state = host_features._background_browser()
    assert not state["available"] and "libnss3" in state["reason"]
    monkeypatch.setattr(background_browser, "missing_libraries", lambda: [])
    assert "warning" not in optional_features._browser_probe()
    assert host_features._background_browser() == {"available": True, "reason": ""}


@pytest.mark.skipif(sys.platform != "win32", reason="Windows does not move a folder with an open file")
def test_a_browser_in_use_stays_whole_when_it_cannot_be_removed(tmp_path, monkeypatch):
    own = tmp_path / "playwright"
    (own / "chromium-1").mkdir(parents=True)
    for name in ("chrome.dll", "icudtl.dat"):
        (own / "chromium-1" / name).write_bytes(b"x")
    monkeypatch.setattr(background_browser, "own_folder", lambda: own)
    monkeypatch.setattr(background_browser, "folder", lambda: own)
    clock = iter(range(0, 10_000, 100))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))
    with open(own / "chromium-1" / "icudtl.dat", "rb"), pytest.raises(PermissionError):
        background_browser.remove()
    assert len(list((own / "chromium-1").iterdir())) == 2
    background_browser.remove()
    assert list(tmp_path.iterdir()) == []
