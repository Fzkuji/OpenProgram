"""Component tests for Wave A async event_log batching and Gemini CLI OAuth CSRF state validation."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace


def test_gemini_cli_oauth_rejects_mismatched_state_and_accepts_match(monkeypatch):
    import aiohttp
    from openprogram.models.providers.oauth import google_gemini_cli as gcli

    async def scenario():
        captured = {}

        async def drive():
            for _ in range(50):
                await asyncio.sleep(0.02)
                try:
                    async with aiohttp.ClientSession() as sess:
                        bad = await sess.get(f"http://localhost:{gcli._REDIRECT_PORT}/?code=abc&state=wrong")
                        captured["bad_status"] = bad.status
                        ok = await sess.get(f"http://localhost:{gcli._REDIRECT_PORT}/?code=goodcode&state=expected-state")
                        captured["ok_status"] = ok.status
                        return
                except Exception:
                    continue

        driver = asyncio.create_task(drive())
        code = await gcli._wait_for_callback_code(expected_state="expected-state")  # noqa: SLF001
        await driver
        assert captured["bad_status"] == 400
        assert captured["ok_status"] == 200
        assert code == "goodcode"

    asyncio.run(scenario())


def test_event_log_async_writer_batches_and_flushes(tmp_path, monkeypatch):
    from openprogram.runtime.events import event_log

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: SimpleNamespace(root_path=tmp_path / "elsewhere"))
    event_log.start_async_writer()
    try:
        for idx in range(5):
            ev = SimpleNamespace(
                id=f"ev-{idx}", ts=float(idx), type="tool.after", origin="tool",
                payload={"idx": idx}, metadata={},
            )
            event_log.log_event(ev)
        assert event_log.flush_event_log(timeout=5.0) is True
    finally:
        event_log.stop_async_writer(timeout=5.0)

    log_path = tmp_path / "logs" / "events.jsonl"
    assert log_path.is_file()
    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    # The log is the process's: what the tests before left running may write to it too.
    assert [r["id"] for r in rows if r["id"].startswith("ev-")] == [f"ev-{i}" for i in range(5)]
