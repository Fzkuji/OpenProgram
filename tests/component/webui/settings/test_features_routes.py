"""Settings > Features: what is downloaded only when asked, and the browsers found on this computer."""
import sys
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from openprogram.host.resources import background_browser
from openprogram.interfaces.server import optional_features as features
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.settings import features as routes
from openprogram.runtime.permissions import authority

PROVIDED_FEATURES = features._provided_features


@pytest.fixture(autouse=True)
def _no_downloads_left_over(monkeypatch, tmp_path):
    monkeypatch.setattr(features, "_jobs", {})
    monkeypatch.setattr(features, "_sizes", None)
    monkeypatch.setattr(features, "_measuring", set())
    monkeypatch.setattr(features, "_announce", lambda: None)
    monkeypatch.setattr(features, "_state_dir", lambda: tmp_path / "state")
    # Applications' own rows are tested on their own, without loading the Programs.
    monkeypatch.setattr(features, "_provided_features", lambda: ())


@pytest.fixture
def api(tmp_path, monkeypatch):
    from openprogram.state import paths as state_paths
    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "profile")
    authority._reset_owner_cache_for_tests()
    auth = OwnerAuthState.from_raw_token(bytes(range(32)), owner_principal_id=authority.owner_principal_id(),
                                        bind_host="127.0.0.1", port=18100, allowed_origins=())
    app = FastAPI()
    app.add_middleware(OwnerAuthMiddleware, auth_state=auth)
    routes.register(app)
    client = TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 12345))
    yield client, {"Authorization": f"Bearer {auth.token}"}
    client.close()
    authority._reset_owner_cache_for_tests()


def _one(monkeypatch, probe, install=lambda progress: None, remove=lambda: None, folders=lambda: (),
         cancellable=False):
    """The report with a single feature in it, so a test reads one row."""
    feature = features.Feature("thing", "Thing", "东西", "What it is for.", "用途。", probe, install, remove,
                               folders, cancellable)
    monkeypatch.setattr(features, "FEATURES", (feature,))
    monkeypatch.setattr(features, "_browsers", lambda: [])
    return feature


def _wait_until_done(identifier="thing"):
    for thread in threading.enumerate():
        if thread.name in (f"feature-{identifier}", f"feature-size-{identifier}"):
            thread.join(timeout=5)


def test_the_real_rows_say_what_is_there_without_downloading_anything(monkeypatch, tmp_path):
    monkeypatch.setattr(background_browser, "removable", lambda: False)
    monkeypatch.setattr(background_browser, "downloaded", lambda: False)
    monkeypatch.setattr(background_browser, "installed_program", lambda: "Google Chrome")
    from openprogram.state.memory.retrieval import embedding_model
    monkeypatch.setattr(embedding_model, "semantic_available", lambda: False)
    monkeypatch.setattr(embedding_model, "packages_available", lambda: False)
    # As where numpy is here and tokenizers and huggingface_hub (about 6 MB) are not.
    monkeypatch.setattr(features, "_shared_megabytes", lambda huggingface=False: 6 if huggingface else 0)
    from openprogram.interfaces.speech import diarize, speech_to_text
    from openprogram.state import paths as state_paths
    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr(speech_to_text, "read_settings", lambda: speech_to_text.VoiceSettings())
    monkeypatch.setattr(speech_to_text, "local_cli", lambda: None)
    # As on an Intel Mac: no whisper.cpp wheel to download.
    monkeypatch.setattr(speech_to_text, "local_package_offered", lambda: False)
    monkeypatch.setattr(diarize, "installed", lambda: True)
    monkeypatch.setattr(diarize, "models_ready", lambda: False)
    from openprogram.programs.tools.code.semble import shared as code_search
    monkeypatch.setattr(code_search, "installed", lambda: False)
    monkeypatch.setattr(code_search, "model_ready", lambda: False)
    monkeypatch.setattr(features, "_browsers", lambda: [])
    report = features.report()
    rows = {row["id"]: row for row in report["features"]}
    # Grouped by where each is used, in the Settings sidebar's order; the Office editor's row is its
    # application's (tested on its own).
    assert [(row["group"], row["id"]) for row in report["features"]] == [
        ("agent", "background_browser"), ("agent", "code_search"), ("memory", "memory_embedding"),
        ("voice", "local_speech"), ("voice", "speaker_separation")]
    assert [group["id"] for group in report["groups"]] == ["agent", "memory", "voice"]
    # Without semble in the runtime, its packages come with the model.
    assert (rows["code_search"]["state"], rows["code_search"]["size"]) == ("not_installed", "about 85 MB")
    # Without whisper.cpp and none to download, a Whisper model would sit unused, so none is offered;
    # the reason says what to install.
    assert "whisper" in rows["local_speech"]["unavailable"] and "whisper" in rows["local_speech"]["unavailable_zh"]
    assert (rows["speaker_separation"]["state"], rows["speaker_separation"]["size"]) == ("not_installed", "about 34 MB")
    assert all(row["used"] is None for row in rows.values())
    browser = rows["background_browser"]
    # Chrome does the job, so the page offers no download; the terminal still can.
    assert (browser["state"], browser["covered"], browser["size"], browser["detail"], browser["detail_zh"]) == (
        "not_installed", True, "about 150 MB", "Using Google Chrome", "使用 Google Chrome")
    assert rows["memory_embedding"]["size"] == "about 114 MB"

    # A Chromium another tool keeps is used, not counted as installed: only OpenProgram's own copy is,
    # so everything shown as installed can be uninstalled.
    monkeypatch.setattr(background_browser, "downloaded", lambda: True)
    browser = features.report()["features"][0]
    assert (browser["state"], browser["covered"], browser["detail"], browser["detail_zh"]) == (
        "not_installed", True, "Using Playwright's Chromium", "使用 Playwright 的 Chromium")
    monkeypatch.setattr(background_browser, "removable", lambda: True)
    browser = features.report()["features"][0]
    assert (browser["state"], browser["covered"], browser["size"], browser["detail"]) == ("installed", False, "", "")
    # With no browser at all, the download is offered.
    monkeypatch.setattr(background_browser, "removable", lambda: False)
    monkeypatch.setattr(background_browser, "downloaded", lambda: False)
    monkeypatch.setattr(background_browser, "installed_program", lambda: "")
    browser = features.report()["features"][0]
    assert (browser["state"], browser["covered"], browser["detail"]) == ("not_installed", False, "")
    assert all(feature.remove is not None for feature in features.FEATURES)


def test_a_download_is_followed_from_its_start_to_the_feature_being_there(monkeypatch):
    there, started, release = [], threading.Event(), threading.Event()

    def install(progress):
        progress(0.4)
        started.set()
        release.wait(5)
        there.append(True)

    _one(monkeypatch, lambda: {"installed": bool(there), "size": "about 1 MB"}, install)
    assert features.report()["features"][0]["state"] == "not_installed"
    features.install("thing")
    assert started.wait(5)
    row = features.report()["features"][0]
    assert (row["state"], row["progress"]) == ("installing", 0.4)
    # Asking again while it downloads starts nothing more.
    features.install("thing")
    assert sum(thread.name == "feature-thing" for thread in threading.enumerate()) == 1
    release.set()
    _wait_until_done()
    row = features.report()["features"][0]
    assert (row["state"], row["progress"], row["error"]) == ("installed", None, "")


def test_a_failed_download_keeps_its_reason_until_it_is_tried_again(monkeypatch):
    attempts = []

    def install(progress):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("Chromium could not be downloaded. ENOTFOUND")

    _one(monkeypatch, lambda: {"installed": len(attempts) > 1, "size": "about 1 MB"}, install)
    features.install("thing")
    _wait_until_done()
    row = features.report()["features"][0]
    assert (row["state"], row["error"]) == ("failed", "Chromium could not be downloaded. ENOTFOUND")
    features.install("thing")
    _wait_until_done()
    assert features.report()["features"][0]["state"] == "installed"


def test_what_is_installed_is_uninstalled_and_only_openprograms_own_files_go(monkeypatch):
    removed = []
    _one(monkeypatch, lambda: {"installed": not removed}, remove=lambda: removed.append(1))
    features.uninstall("thing")
    assert removed and features.report()["features"][0]["state"] == "not_installed"

    def locked():
        raise PermissionError(13, "Permission denied")

    _one(monkeypatch, lambda: {"installed": True}, remove=locked)
    with pytest.raises(features.NotRemovable, match="Thing could not be removed: Permission denied"):
        features.uninstall("thing")
    monkeypatch.setattr(background_browser, "removable", lambda: False)
    with pytest.raises(features.NotRemovable):
        features._browser_remove()


def test_a_download_in_progress_is_not_uninstalled(monkeypatch):
    started, release, removed = threading.Event(), threading.Event(), []

    def install(progress):
        started.set()
        release.wait(5)

    _one(monkeypatch, lambda: {"installed": False}, install, remove=lambda: removed.append(1))
    features.install("thing")
    assert started.wait(5)
    with pytest.raises(features.NotRemovable, match="still downloading"):
        features.uninstall("thing")
    release.set()
    _wait_until_done()
    assert not removed


def test_the_office_editor_brings_its_own_row_and_takes_it_away_when_turned_off(monkeypatch, tmp_path):
    from openprogram.programs._host import services
    from openprogram.programs.applications.office_editor import assets
    from openprogram.programs.applications.office_editor.feature import OfficeFeature
    from openprogram.programs.applications.office_editor.service import OfficeEditorService
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(services, "load_programs", lambda: None)
    monkeypatch.setattr(features, "_provided_features", PROVIDED_FEATURES)
    monkeypatch.setattr(features, "_browsers", lambda: [])
    root = assets.prepared_office_cache()
    (root / "versions" / "abc").mkdir(parents=True)
    (root.parent / "an-older-build" / "versions").mkdir(parents=True)
    service = OfficeEditorService(SimpleNamespace(available=True))
    withdraw = services.provide("application:office_editor", "feature.office", OfficeFeature(service))
    try:
        # Shown with the applications, the last group.
        report = features.report()
        assert (report["features"][-1]["id"], report["features"][-1]["group"]) == ("office", "apps")
        assert report["groups"][-1]["id"] == "apps"
        office = features._feature("office")
        assert office.probe() == {"installed": True}
        features.uninstall("office")
        assert not root.parent.exists()
        assert office.probe()["installed"] is False
    finally:
        withdraw()
    # Turning the application off withdraws its service, and the row with it.
    assert "office" not in [row["id"] for row in features.report()["features"]]


def test_office_downloads_once_whichever_button_started_it(monkeypatch):
    from openprogram.programs.applications.office_editor import install
    from openprogram.programs.applications.office_editor.feature import OfficeFeature
    from openprogram.programs.applications.office_editor.service import OfficeEditorService

    service = OfficeEditorService(SimpleNamespace(available=False))
    feature = OfficeFeature(service)
    downloads = []

    def download(progress=None):
        # While the document's Install runs, the Features row shows it running.
        assert service.downloading()
        assert feature.probe() == {"installed": False, "downloading": True}
        downloads.append(1)
        return SimpleNamespace(available=True)

    monkeypatch.setattr(install, "download_office_pack", download)
    service.install()
    # The second request finds the pack the first one brought.
    feature.install(lambda fraction: None)
    assert downloads == [1] and not service.downloading()
    assert feature.probe() == {"installed": True}


def test_an_earlier_versions_office_pack_is_replaced_by_this_versions_and_deleted(monkeypatch, tmp_path):
    from openprogram.programs._host import services
    from openprogram.programs.applications.office_editor import assets, install
    from openprogram.programs.applications.office_editor.feature import OfficeFeature
    from openprogram.programs.applications.office_editor.service import OfficeEditorService
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(services, "load_programs", lambda: None)
    monkeypatch.setattr(features, "_provided_features", PROVIDED_FEATURES)
    monkeypatch.setattr(features, "_browsers", lambda: [])
    earlier = assets.prepared_office_cache().parent / "an-older-build"
    (earlier / "versions" / "abc").mkdir(parents=True)
    service = OfficeEditorService(SimpleNamespace(available=False))

    def download(progress=None):
        (assets.prepared_office_cache() / "versions" / "def").mkdir(parents=True)
        return SimpleNamespace(available=True)

    monkeypatch.setattr(install, "download_office_pack", download)
    withdraw = services.provide("application:office_editor", "feature.office", OfficeFeature(service))
    try:
        assert features._feature("office").outdated()
        assert features.update_outdated() == ["office"]
        _wait_until_done("office")
        assert not earlier.exists() and assets.prepared_office_cache().is_dir()
        assert not features._feature("office").outdated()
        assert features.update_outdated() == []
    finally:
        withdraw()


def test_no_office_pack_at_all_is_not_outdated(monkeypatch, tmp_path):
    from openprogram.programs.applications.office_editor.service import OfficeEditorService
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path)
    assert not OfficeEditorService(SimpleNamespace(available=False)).outdated()


def test_a_provided_feature_names_its_group_and_an_unknown_one_joins_the_applications(monkeypatch):
    from openprogram.programs._host import services

    monkeypatch.setattr(services, "load_programs", lambda: None)
    monkeypatch.setattr(features, "_provided_features", PROVIDED_FEATURES)
    monkeypatch.setattr(features, "FEATURES", ())
    monkeypatch.setattr(features, "_browsers", lambda: [])

    def offered(group, order):
        return SimpleNamespace(label="L", label_zh="L", description="D", description_zh="D",
                               probe=lambda: {"installed": False}, install=lambda progress: None,
                               remove=lambda: None, folders=lambda: (), group=group, order=order)

    withdraw = [services.provide("plugin:test", "feature.later", offered("voice", 20)),
                services.provide("plugin:test", "feature.sooner", offered("voice", 10)),
                services.provide("plugin:test", "feature.odd", offered("somewhere", 1))]
    try:
        report = features.report()
        ours = {"sooner", "later", "odd"}
        # Applications loaded elsewhere may provide rows too; these three are the test's.
        assert [(row["group"], row["id"]) for row in report["features"] if row["id"] in ours] == [
            ("voice", "sooner"), ("voice", "later"), ("apps", "odd")]
        assert [group["id"] for group in report["groups"]][:1] == ["voice"]
        assert report["groups"][-1]["id"] == "apps"
    finally:
        for undo in withdraw:
            undo()


def test_uninstalling_semantic_search_deletes_its_packages_and_model(monkeypatch, tmp_path):
    from openprogram.state import paths as state_paths
    from openprogram.state.memory.retrieval import embedding, embedding_model

    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf"))
    monkeypatch.delenv("HF_HUB_CACHE", raising=False)
    monkeypatch.delenv("HUGGINGFACE_HUB_CACHE", raising=False)
    assert embedding_model.model_cache_folder() == (
        tmp_path / "hf" / "hub" / "models--sentence-transformers--all-MiniLM-L6-v2")

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "profile")
    packages = embedding_model.packages_dir()
    (packages / "onnxruntime").mkdir(parents=True)
    staging = packages.with_name(f"{packages.name}.installing")
    staging.mkdir()
    model = tmp_path / "hub" / "models--sentence-transformers--all-MiniLM-L6-v2"
    (model / "snapshots").mkdir(parents=True)
    other = tmp_path / "hub" / "models--someone--else"
    other.mkdir()
    monkeypatch.setattr(embedding_model, "model_cache_folder", lambda: model)
    monkeypatch.setattr(sys, "path", [*sys.path, str(packages)])
    monkeypatch.setattr(embedding, "_default_encoder", object())
    features._embedding_remove()
    assert not packages.exists() and not staging.exists() and not model.exists() and other.is_dir()
    assert str(packages) not in sys.path
    assert embedding._default_encoder is None
    # Nothing there: uninstalling again is not an error.
    features._embedding_remove()


def test_a_feature_this_computer_cannot_run_is_not_downloaded(monkeypatch):
    _one(monkeypatch, lambda: {"installed": False, "unavailable": "Not on Intel Macs."})
    assert features.report()["features"][0]["unavailable"] == "Not on Intel Macs."
    with pytest.raises(RuntimeError, match="Intel"):
        features.install("thing")
    with pytest.raises(features.UnknownFeature):
        features.install("nothing")


def test_the_users_browsers_come_from_the_browser_application(monkeypatch):
    from openprogram.programs._host import services
    rows = [{"name": "chrome", "label": "Google Chrome", "engine": "chromium", "ready": True, "store_url": ""}]
    monkeypatch.setattr(services, "lookup", lambda name: SimpleNamespace(
        extension=SimpleNamespace(status=lambda: rows)) if name == "browser" else None)
    assert features._browsers() == rows
    # With the browser application turned off there is nothing to list.
    monkeypatch.setattr(services, "lookup", lambda name: None)
    assert features._browsers() == []


def test_anyone_signed_in_reads_the_list_and_only_the_owner_changes_it(api, monkeypatch):
    client, owner = api
    removed = []
    _one(monkeypatch, lambda: {"installed": not removed}, remove=lambda: removed.append(1))
    assert client.get("/api/features").status_code == 401
    listed = client.get("/api/features", headers=owner)
    assert listed.status_code == 200 and listed.headers["cache-control"] == "no-store"
    assert [row["id"] for row in listed.json()["features"]] == ["thing"] and listed.json()["browsers"] == []
    assert client.post("/api/features/thing/uninstall").status_code == 401
    answer = client.post("/api/features/thing/uninstall", headers=owner)
    assert answer.status_code == 200 and answer.json()["features"][0]["state"] == "not_installed"
    assert client.post("/api/features/nothing/install", headers=owner).status_code == 404

    def locked():
        raise PermissionError(13, "Permission denied")

    _one(monkeypatch, lambda: {"installed": True}, remove=locked)
    refused = client.post("/api/features/thing/uninstall", headers=owner)
    assert refused.status_code == 409 and "could not be removed" in refused.json()["error"]


def test_the_local_whisper_model_is_downloaded_with_progress_and_uninstalled(monkeypatch, tmp_path):
    from openprogram.interfaces.speech import speech_to_text
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr(speech_to_text, "read_settings", lambda: speech_to_text.VoiceSettings())
    monkeypatch.setattr(speech_to_text, "local_cli", lambda: "/opt/homebrew/bin/whisper-cli")
    row = features._whisper_probe()
    assert (row["installed"], row["size"]) == (False, "about 547 MB")

    fetched = []

    def fetch(model, target, progress=None):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"ggml")
        progress(1.0)
        fetched.append(model)

    monkeypatch.setattr(speech_to_text, "_fetch_model", fetch)
    seen = []
    features._whisper_install(seen.append)
    assert fetched == ["large-v3-turbo-q5_0"] and seen == [1.0]
    assert features._whisper_probe() == {"installed": True}
    # A model picked for another engine does not count: the local engine has its own.
    (speech_to_text.local_models_dir() / "ggml-tiny.bin").write_bytes(b"older")
    features._whisper_remove()
    assert not speech_to_text.local_models_dir().exists()
    assert features._whisper_probe()["installed"] is False


def test_without_whisper_cli_the_row_downloads_whisper_cpp_with_the_model_and_uninstalls_both(monkeypatch, tmp_path):
    from openprogram.interfaces.speech import speech_to_text
    from openprogram.state import extra_packages
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr(speech_to_text, "read_settings", lambda: speech_to_text.VoiceSettings())
    monkeypatch.setattr(speech_to_text, "local_cli", lambda: None)
    monkeypatch.setattr(speech_to_text, "local_package_offered", lambda: True)
    monkeypatch.setattr(speech_to_text, "_announce_download", lambda: None)
    monkeypatch.setattr(features, "_shared_megabytes", lambda huggingface=False: 0)  # as where numpy is here
    assert features._whisper_probe() == {"installed": False, "size": "about 552 MB", "size_zh": "约 552 MB"}

    def pip(argv, **_):
        target = Path(argv[argv.index("--target") + 1])
        for package in ("pywhispercpp", "numpy"):  # what pip brings where they are not here
            (target / package).mkdir(parents=True)
            (target / package / "__init__.py").write_text("")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def fetch(model, target, progress=None):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"ggml")

    monkeypatch.setattr(extra_packages.subprocess, "run", pip)
    monkeypatch.setattr(speech_to_text, "_fetch_model", fetch)
    try:
        features._whisper_install(lambda fraction: None)
        assert features._whisper_probe() == {"installed": True}
        packages = speech_to_text.LOCAL_PACKAGES.folder()
        assert packages in features._whisper_folders()
        features._whisper_remove()
        assert not packages.exists() and not speech_to_text.local_models_dir().exists()
        assert features._whisper_probe()["installed"] is False
    finally:
        speech_to_text.LOCAL_PACKAGES.remove()


def test_speaker_separation_brings_sherpa_onnx_and_its_models_and_uninstalls_both(monkeypatch, tmp_path):
    from openprogram.interfaces.speech import diarize
    from openprogram.state import extra_packages
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr(sys, "path", list(sys.path))
    packages = diarize.PACKAGES.folder()
    assert packages.is_relative_to(tmp_path / "profile" / "extras" / "speakers")
    profile = tmp_path / "profile"
    monkeypatch.setattr(extra_packages.importlib.util, "find_spec", lambda name: SimpleNamespace() if any(
        (Path(p) / name).is_dir() for p in sys.path if Path(p).is_relative_to(profile)) else None)
    # A runtime without sherpa-onnx downloads it too, and the numpy it shares first.
    monkeypatch.setattr(features, "_shared_megabytes", lambda huggingface=False: 7)
    assert features._speakers_probe() == {"installed": False, "size": "about 53 MB", "size_zh": "约 53 MB"}

    installed = []

    def pip(command, **_kwargs):
        staging = Path(command[command.index("--target") + 1])
        installed.append(command[-1])
        (staging / ("numpy" if command[-1].startswith("numpy") else "sherpa_onnx")).mkdir(parents=True)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def models(directory=None, progress=None):
        folder = diarize.models_dir()
        folder.mkdir(parents=True)
        for name in (diarize.SEGMENTATION_FILE, diarize.EMBEDDING_FILE):
            (folder / name).write_bytes(b"onnx")
        progress(1.0)

    monkeypatch.setattr(extra_packages.subprocess, "run", pip)
    monkeypatch.setattr(extra_packages, "runtime_constraints", lambda: [])
    monkeypatch.setattr(diarize, "download", models)
    seen = []
    features._speakers_install(seen.append)
    assert seen == [1.0] and str(packages) in sys.path
    assert installed == [*extra_packages.NUMPY.requirements, *diarize.PACKAGES.requirements]
    assert features._speakers_probe() == {"installed": True}
    features._speakers_remove()
    assert not diarize.models_dir().exists() and not packages.exists() and str(packages) not in sys.path
    # Nothing else needed the numpy it brought.
    assert not extra_packages.NUMPY.folder().exists()
    assert features._speakers_probe()["size"] == "about 53 MB"


def test_a_cancelled_download_leaves_the_feature_as_it_was(monkeypatch):
    started, cancelled = threading.Event(), threading.Event()

    def install(progress):
        progress(0.1)
        started.set()
        cancelled.wait(5)
        progress(0.2)
        raise AssertionError("the download should have stopped at the report after the cancel")

    _one(monkeypatch, lambda: {"installed": False}, install, cancellable=True)
    features.install("thing")
    assert started.wait(5)
    features.cancel("thing")
    cancelled.set()
    _wait_until_done()
    row = features.report()["features"][0]
    assert (row["state"], row["error"], row["cancellable"]) == ("not_installed", "", True)
    # A download that reports nothing it could stop at is not offered a Cancel.
    _one(monkeypatch, lambda: {"installed": False})
    with pytest.raises(features.NotRemovable):
        features.cancel("thing")


def test_a_stopped_chromium_download_does_not_leave_playwright_running(monkeypatch, tmp_path):
    killed = []

    class Process:
        stdout = iter(["Downloading Chromium 140", "|■■■■      |  40% of 150 MiB"])

        def kill(self):
            killed.append(True)

        def wait(self):
            return -9

    monkeypatch.setattr(background_browser, "_has_playwright", lambda: True)
    monkeypatch.setattr(background_browser, "folder", lambda: tmp_path / "playwright")
    monkeypatch.setattr(background_browser.subprocess, "Popen", lambda *a, **k: Process())

    def progress(fraction):
        raise features.Cancelled()

    with pytest.raises(features.Cancelled):
        background_browser.download(progress)
    assert killed == [True]


def test_an_installed_feature_shows_its_disk_use_measured_once(monkeypatch, tmp_path):
    folder = tmp_path / "thing"
    folder.mkdir()
    (folder / "model.bin").write_bytes(b"x" * 10_000)
    walks = []
    measure = features._usage

    def counted(path):
        walks.append(path)
        return measure(path)

    monkeypatch.setattr(features, "_usage", counted)
    _one(monkeypatch, lambda: {"installed": folder.exists()}, folders=lambda: (folder,))
    # The first read measures on a thread rather than make the page wait for a walk.
    assert features.report()["features"][0]["used"] is None
    _wait_until_done()
    used = features.report()["features"][0]["used"]
    assert used >= 10_000 and len(walks) == 1
    # Kept on disk: a worker that starts again does not walk the folder again.
    monkeypatch.setattr(features, "_sizes", None)
    assert features.report()["features"][0]["used"] == used and len(walks) == 1
    # A changed folder is measured again.
    (folder / "second.bin").write_bytes(b"y" * 10_000)
    assert features.report()["features"][0]["used"] is None
    _wait_until_done()
    assert features.report()["features"][0]["used"] >= used + 10_000
    features.uninstall("thing")


def test_a_download_from_a_terminal_runs_here_and_is_measured(monkeypatch, tmp_path):
    folder = tmp_path / "thing"

    def install(progress):
        folder.mkdir()
        (folder / "data").write_bytes(b"z" * 5000)
        progress(1.0)

    seen = []
    _one(monkeypatch, lambda: {"installed": folder.exists()}, install, folders=lambda: (folder,))
    assert features.download_now("thing", seen.append) is True
    assert seen == [1.0] and features.report()["features"][0]["used"] >= 5000
    assert features.download_now("thing") is False


def test_a_download_voice_input_or_a_meeting_started_shows_as_running_without_a_cancel(monkeypatch, tmp_path):
    from openprogram.interfaces.speech import diarize, speech_to_text
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr(speech_to_text, "read_settings", lambda: speech_to_text.VoiceSettings())
    monkeypatch.setattr(speech_to_text, "local_cli", lambda: "/opt/homebrew/bin/whisper-cli")
    monkeypatch.setattr(diarize, "installed", lambda: True)
    monkeypatch.setattr(features, "_browsers", lambda: [])
    monkeypatch.setattr(features, "FEATURES", tuple(
        feature for feature in features.FEATURES if feature.id in ("local_speech", "speaker_separation")))
    rows = lambda: {row["id"]: row for row in features.report()["features"]}  # noqa: E731
    assert {row["state"] for row in rows().values()} == {"not_installed"}
    # Voice input's first phrase holds the model's download lock while it fetches.
    with speech_to_text._download_lock("large-v3-turbo-q5_0"), diarize._download_lock:
        busy = rows()
    assert [(row["state"], row["cancellable"], row["progress"]) for row in busy.values()] == [
        ("installing", False, None), ("installing", False, None)]
    assert {row["state"] for row in rows().values()} == {"not_installed"}


def test_the_shared_numpy_is_counted_only_while_it_is_missing(monkeypatch):
    import platform

    from openprogram.state import extra_packages

    here = {"numpy": True}
    monkeypatch.setattr(extra_packages, "NUMPY", SimpleNamespace(available=lambda: here["numpy"]))
    assert features._shared_megabytes() == 0
    monkeypatch.setattr(extra_packages, "HUGGINGFACE", SimpleNamespace(available=lambda: False))
    assert features._shared_megabytes(huggingface=True) == 6
    here["numpy"] = False
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "mac_ver", lambda: ("15.2", ("", "", ""), "arm64"))
    assert features._shared_megabytes() == 6
    monkeypatch.setattr(platform, "mac_ver", lambda: ("13.6", ("", "", ""), "arm64"))
    assert features._shared_megabytes() == 16
    monkeypatch.setattr(sys, "platform", "win32")
    assert features._shared_megabytes() == 12
    assert features._about(1100) == {"size": "about 1.1 GB", "size_zh": "约 1.1 GB"}


def test_a_feature_an_earlier_version_installed_is_downloaded_again_by_itself(monkeypatch):
    there = []
    fresh = features.Feature("fresh", "Fresh", "新", "", "", lambda: {"installed": True},
                             lambda progress: None, lambda: None, lambda: (), outdated=lambda: False)
    stale = features.Feature("stale", "Stale", "旧", "", "", lambda: {"installed": bool(there)},
                              lambda progress: there.append(True), lambda: None, lambda: (),
                              outdated=lambda: not there)
    monkeypatch.setattr(features, "FEATURES", (fresh, stale))
    monkeypatch.setattr(features, "_browsers", lambda: [])

    assert features.update_outdated() == ["stale"]
    _wait_until_done("stale")
    rows = {row["id"]: row["state"] for row in features.report()["features"]}
    assert rows == {"fresh": "installed", "stale": "installed"}
    assert features.update_outdated() == []


def test_the_real_features_say_whether_their_packages_are_an_earlier_versions(monkeypatch, tmp_path):
    from openprogram.interfaces.speech import speech_to_text
    from openprogram.state import extra_packages, paths as state_paths
    from openprogram.state.memory.retrieval.embedding_model import EMBEDDING_PACKAGES

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr(speech_to_text, "local_cli", lambda: None)
    assert not features._feature("memory_embedding").outdated()
    # Packages with no receipt, as an earlier version left them.
    (EMBEDDING_PACKAGES.folder() / "onnxruntime").mkdir(parents=True)
    assert features._feature("memory_embedding").outdated()
    for identifier in ("code_search", "speaker_separation", "local_speech"):
        assert not features._feature(identifier).outdated()
    # whisper-cli is used before the package, which then needs no update.
    (speech_to_text.LOCAL_PACKAGES.folder() / "pywhispercpp").mkdir(parents=True)
    assert features._feature("local_speech").outdated()
    monkeypatch.setattr(speech_to_text, "local_cli", lambda: "/opt/homebrew/bin/whisper-cli")
    assert not features._feature("local_speech").outdated()
    assert extra_packages.RECEIPT_FILE.startswith(".")


class _Response:
    def __init__(self, body: bytes):
        self.body, self.status_code, self.headers = body, 200, {"content-length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_bytes(self, size):
        yield self.body


def test_speaker_models_must_be_the_checked_files_and_an_earlier_model_goes(monkeypatch, tmp_path):
    import hashlib
    import io
    import tarfile

    import httpx

    from openprogram.interfaces.speech import diarize
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr(diarize, "_announce_download", lambda: None)
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:bz2") as tar:
        info = tarfile.TarInfo("sherpa-onnx-pyannote-segmentation-3-0/model.onnx")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"segm"))
    bodies = {diarize.SEGMENTATION_URL: archive.getvalue(), diarize.EMBEDDING_URL: b"embedding"}
    monkeypatch.setattr(httpx, "stream", lambda method, url, **_: _Response(bodies[url]))
    folder = diarize.models_dir()
    folder.mkdir(parents=True)
    # The model an earlier version picked.
    (folder / "3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx").write_bytes(b"old")
    assert diarize.earlier_models() and features._feature("speaker_separation").outdated()

    # Release files are replaced in place: one that is not the checked file is refused.
    with pytest.raises(diarize.Unavailable, match="not the file this version was checked with"):
        diarize.download()
    assert not (folder / diarize.SEGMENTATION_FILE).exists()

    monkeypatch.setattr(diarize, "SEGMENTATION_SHA256", hashlib.sha256(bodies[diarize.SEGMENTATION_URL]).hexdigest())
    monkeypatch.setattr(diarize, "EMBEDDING_SHA256", hashlib.sha256(b"embedding").hexdigest())
    diarize.download()
    assert diarize.models_ready() and diarize.earlier_models() == []
    assert (folder / diarize.SEGMENTATION_FILE).read_bytes() == b"segm"


def test_an_installed_feature_with_an_earlier_versions_files_beside_is_tidied_by_itself(monkeypatch):
    tidied = []
    feature = features.Feature("thing", "Thing", "东西", "", "", lambda: {"installed": True},
                               lambda progress: tidied.append(True), lambda: None, lambda: (),
                               outdated=lambda: not tidied)
    monkeypatch.setattr(features, "FEATURES", (feature,))
    monkeypatch.setattr(features, "_browsers", lambda: [])
    # Asked by a person, a feature that is there is left alone...
    features.install("thing")
    assert tidied == []
    # ...but an update runs its install again, which deletes what is left over.
    assert features.update_outdated() == ["thing"]
    _wait_until_done()
    assert tidied == [True] and features.update_outdated() == []


def test_an_update_shows_as_one_and_a_download_someone_asked_for_does_not(monkeypatch):
    release = threading.Event()
    there = []

    def install(progress):
        release.wait(5)
        there.append(True)

    _one(monkeypatch, lambda: {"installed": bool(there)}, install)
    features.install("thing", update=True)
    row = features.report()["features"][0]
    assert (row["state"], row["updating"]) == ("installing", True)
    release.set()
    _wait_until_done()
    there.clear()
    release.clear()
    features.install("thing")
    assert features.report()["features"][0]["updating"] is False
    release.set()
    _wait_until_done()


def test_a_download_voice_input_or_a_meeting_started_shows_how_far_it_is(monkeypatch, tmp_path):
    from openprogram.interfaces.speech import diarize, speech_to_text
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "profile")
    monkeypatch.setattr(speech_to_text, "read_settings", lambda: speech_to_text.VoiceSettings())
    monkeypatch.setattr(speech_to_text, "local_cli", lambda: "/opt/homebrew/bin/whisper-cli")
    monkeypatch.setattr(speech_to_text, "_announce_download", lambda: None)
    monkeypatch.setattr(diarize, "_announce_download", lambda: None)
    monkeypatch.setattr(diarize, "installed", lambda: True)
    monkeypatch.setattr(features, "_browsers", lambda: [])
    halfway, finish = threading.Event(), threading.Event()

    def fetch(model, target, progress=None):
        progress(0.4)
        halfway.set()
        finish.wait(5)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"ggml")

    def fetch_speakers(url, target, progress=None, sha256=None):
        progress(0.5)
        halfway.set()
        finish.wait(5)
        target.write_bytes(b"onnx")

    monkeypatch.setattr(speech_to_text, "_fetch_model", fetch)
    monkeypatch.setattr(diarize, "_fetch", fetch_speakers)
    monkeypatch.setattr(diarize, "_fetch_segmentation", lambda target, progress=None: target.write_bytes(b"onnx"))
    (tmp_path / "speakers").mkdir()
    for start, identifier, shown in (
            (lambda: speech_to_text.download_local_model(features._whisper_model()), "local_speech", 0.4),
            (lambda: diarize.download(tmp_path / "speakers"), "speaker_separation", 0.6)):
        halfway.clear()
        finish.clear()
        # Voice input's first use, or a meeting's: not a download the page started.
        thread = threading.Thread(target=start)
        thread.start()
        try:
            assert halfway.wait(5)
            row = features.row(identifier)
            assert (row["state"], row["progress"], row["cancellable"]) == ("installing", pytest.approx(shown), False)
        finally:
            finish.set()
            thread.join(5)
    assert speech_to_text.download_fraction(features._whisper_model()) is None and diarize.download_fraction() is None


@pytest.mark.parametrize("feature", ["speakers", "whisper"])
def test_packages_that_cannot_be_removed_keep_the_models(monkeypatch, tmp_path, feature):
    from openprogram.interfaces.speech import diarize, speech_to_text
    from openprogram.host._platform import filesystem
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "profile")
    models, group, remove = {
        "speakers": (diarize.models_dir(), diarize.PACKAGES, features._speakers_remove),
        "whisper": (speech_to_text.local_models_dir(), speech_to_text.LOCAL_PACKAGES, features._whisper_remove),
    }[feature]
    models.mkdir(parents=True)
    (models / "model").touch()
    (group.folder() / "package").mkdir(parents=True)

    def refused(folder, removed):
        raise PermissionError(13, "a file of it is open")

    with monkeypatch.context() as held, pytest.raises(PermissionError):
        held.setattr(filesystem, "discard_folder", refused)
        remove()
    assert (models / "model").is_file() and (group.folder() / "package").is_dir()
    remove()
    assert not models.exists() and not group.folder().exists()


def test_the_server_deletes_what_an_uninstall_had_to_leave(tmp_path, monkeypatch):
    from openprogram.state import paths as state_paths

    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "state")
    left = tmp_path / "state" / "extras" / ".removed" / "group" / "loaded.pyd"
    left.parent.mkdir(parents=True)
    left.touch()
    monkeypatch.setattr(features, "UPDATE_DELAY_S", 0)
    looked = threading.Event()
    monkeypatch.setattr(features, "update_outdated", looked.set)
    features.update_outdated_later()
    assert looked.wait(10)
    assert list((tmp_path / "state" / "extras").iterdir()) == []
