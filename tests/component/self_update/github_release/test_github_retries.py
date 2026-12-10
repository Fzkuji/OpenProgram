"""Transient timeout and retry checks for GitHub release fetches."""
from openprogram.operations.self_update.github_release import github


def test_release_file_retries_transient_curl_failures(monkeypatch):
    calls = []
    answers = iter([None, None, (200, None, b"ok")])
    monkeypatch.setattr(github.time, "sleep", lambda _secs: None)
    monkeypatch.setattr(github, "_curl_once", lambda url, probe=False: calls.append((url, probe)) or next(answers))
    assert github.release_file("https://github.com/Fzkuji/OpenProgram/releases/download/updates/latest.json") == b"ok"
    assert len(calls) == 3


def test_final_download_url_retries_transient_curl_failures(monkeypatch):
    calls = []
    answers = iter([
        None,
        (302, "https://release-assets.githubusercontent.com/pkg", b""),
        (200, None, b""),
    ])
    monkeypatch.setattr(github.time, "sleep", lambda _secs: None)
    monkeypatch.setattr(github, "_curl_once", lambda url, probe=False: calls.append((url, probe)) or next(answers))
    final = github._final_download_url(
        "https://github.com/Fzkuji/OpenProgram/releases/download/updates/pack.pack",
        "pack.pack",
    )
    assert final == "https://release-assets.githubusercontent.com/pkg"
    assert calls == [
        ("https://github.com/Fzkuji/OpenProgram/releases/download/updates/pack.pack", True),
        ("https://github.com/Fzkuji/OpenProgram/releases/download/updates/pack.pack", True),
        ("https://release-assets.githubusercontent.com/pkg", True),
    ]


def test_release_file_does_not_retry_on_404(monkeypatch):
    calls = []
    monkeypatch.setattr(github.time, "sleep", lambda _secs: None)
    monkeypatch.setattr(github, "_curl_once", lambda url, probe=False: calls.append(url) or (404, None, b""))
    assert github.release_file("https://github.com/Fzkuji/OpenProgram/releases/download/updates/missing.json") is None
    assert len(calls) == 1


def test_release_file_retries_up_to_five_attempts_with_shorter_connect_timeout(monkeypatch):
    calls = []
    sleeps = []
    answers = iter([None, None, None, None, (200, None, b"ok")])
    monkeypatch.setattr(github.time, "sleep", lambda secs: sleeps.append(secs))
    monkeypatch.setattr(github, "_curl_once", lambda url, probe=False: calls.append((url, probe)) or next(answers))
    assert github._CURL_CONNECT_TIMEOUT == "8"
    assert github._CURL_ATTEMPTS == 5
    assert github.release_file("https://github.com/Fzkuji/OpenProgram/releases/download/updates/channel.json") == b"ok"
    assert len(calls) == 5
    assert sleeps == [1, 2, 2, 2]
