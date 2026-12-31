"""A capture of the trial's page crosses the approved tool and Job; saved main-window captures stay readable."""
import base64
from copy import deepcopy
import hashlib
import json
import os
import time
import struct
import zlib
from types import SimpleNamespace

import pytest

from tests.component.programs.tools import test_self_update_tools as _test_self_update_tools
from tests.component.self_update.verification.test_verification_plan import _plan, _public_prepare
from tests.component.self_update.verification import test_system_probe as _test_system_probe
from tests.component.self_update.verification.test_verification_channel import consume
from tests.component.self_update.verification import test_verification_channel as _test_verification_channel

# Shared pytest fixtures, bound at module level so pytest collects them here.
_isolated_owner = _test_self_update_tools._isolated_owner
http_live = _test_system_probe.live
store_fixture = _test_verification_channel.store_fixture
verifier = _test_verification_channel.verifier


def _png():
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress((b"\0" + b"\xff" * 48) * 16)) + chunk(b"IEND", b""))


@pytest.fixture
def page(monkeypatch):
    """The headless browser of the trial's page capture, answering without one."""
    from openprogram.operations.self_update.verification import ui_checks
    control = {"captured": {"png": base64.b64encode(_png()).decode(), "nodes": [{"role": "textarea", "name": ""}]}}

    def run(_argv, *, input, **_kwargs):
        control["url"] = input
        if control.get("during"):
            control["during"]()
        return SimpleNamespace(returncode=control.get("returncode", 0), stdout=json.dumps(control["captured"]))
    monkeypatch.setattr(ui_checks, "subprocess", SimpleNamespace(run=run))
    return control


@pytest.fixture
def live(http_live, monkeypatch):
    from openprogram.runtime.permissions.authority import owner_principal_id
    # The HTTP fixture fixes owner identity; align the tool's imported alias.
    monkeypatch.setattr("openprogram.operations.self_update.candidate_source.owner_principal_id", owner_principal_id)
    return http_live


def _ui_plan():
    plan = _plan()
    plan["checks"][0].update(entry="ui:main", max_output_bytes=1048576)
    return plan


def _view_plan():
    plan = _ui_plan()
    plan["checks"][0]["interaction"] = {"kind": "view", "target": "dag"}
    return plan


@pytest.mark.parametrize("interaction", [
    {"kind": "view", "target": "/s/other"}, {"kind": "view", "target": "https://example.com"},
    {"kind": "view", "target": "dag", "selector": "button"},
])
def test_perspective_cannot_expand_target_or_action(tmp_path, monkeypatch, interaction):
    plan = _view_plan()
    plan["checks"][0]["interaction"] = interaction
    result, store = _public_prepare(tmp_path, monkeypatch, plan)
    assert result.is_error
    assert not store.root.exists()


def test_public_prepare_accepts_a_page_capture_plan(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.runtime.conversation.model_tools.resolve_model",
                        lambda *a: SimpleNamespace(provider="fake", id="fixed", input=["text", "image"]))
    result, _ = _public_prepare(tmp_path, monkeypatch, _ui_plan())
    assert not result.is_error, result.content


def test_public_prepare_rejects_text_only_ui_verifier(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.runtime.conversation.model_tools.resolve_model",
                        lambda *a: SimpleNamespace(provider="fake", id="fixed", input=["text"]))
    result, store = _public_prepare(tmp_path, monkeypatch, _ui_plan())
    assert result.is_error
    assert "image" in result.content[0].text
    assert not store.root.exists()


@pytest.mark.parametrize("verifier", [_ui_plan()], indirect=True)
def test_a_lost_image_capability_is_rejected_before_job_admission(verifier, monkeypatch):
    from openprogram.operations.self_update.control.recovery import dispatch_hot_update
    from openprogram.runtime.jobs.store import load_job
    monkeypatch.setattr("openprogram.runtime.conversation.model_tools.resolve_model",
                        lambda *a: SimpleNamespace(provider="fake", id="fixed", input=["text"]))
    with pytest.raises(ValueError, match="image"):
        dispatch_hot_update(verifier.request.update_id)
    assert load_job(verifier.request.session_id, verifier.grant["job_id"]) is None


@pytest.mark.parametrize("verifier", [_ui_plan()], indirect=True)
def test_restored_queue_checks_image_capability_before_model_execution(verifier, monkeypatch):
    from openprogram.runtime.jobs.runner import JobRunner
    from openprogram.runtime.jobs.types import JobStatus
    from openprogram.operations.self_update.verification.verifier_config import load_verifier_config
    from openprogram.operations.self_update.verification.verifier_config import verifier_prompt
    record = verifier.store.load(verifier.request.update_id)
    config = load_verifier_config(verifier.store, record)
    claim = verifier.store.claim_verifier(record.request.update_id, owner=f"worker:{os.getpid()}", lease_seconds=15)
    verifier.runner.spawn_job(job_id=claim.job_id, session_id=record.request.session_id,
        prompt=verifier_prompt(record, config), agent_id=config["agent_id"], source="self_update_verify",
        context_mode="clean", parent_msg_id=None, caller_msg_id=record.request.origin_assistant_id,
        spawn_caller=record.request.origin_assistant_id, advance_head=False, wait=True,
        creates_agent=False, defer_dispatch=True, **{key: config[key] for key in (
            "profile_snapshot", "model_override", "tools_override", "response_format", "authority")})
    verifier.runner.shutdown()
    with verifier.runner._governor.ledger.run_tables().transaction() as conn:
        conn.update("job_admissions", {"dispatch_ready": 1}, job_id=claim.job_id)
    monkeypatch.setattr("openprogram.runtime.conversation.model_tools.resolve_model",
                        lambda *a: SimpleNamespace(provider="fake", id="fixed", input=["text"]))
    recovered = JobRunner(max_workers=1, governor=verifier.runner._governor)
    monkeypatch.setattr("openprogram.runtime.jobs.get_runner", lambda: recovered)
    try:
        job = recovered.await_job(claim.job_id, timeout=5)
        assert job is not None and job.status is JobStatus.ERRORED
        assert "image" in job.error
        assert "tool_result" not in verifier.control
    finally:
        recovered.shutdown()


@pytest.mark.parametrize("verifier", [_ui_plan()], indirect=True)
def test_registered_ui_observer_returns_actual_image_block(verifier, page):
    from openprogram.models.providers.types import ImageContent
    verifier.run()
    result = verifier.control["tool_result"]
    assert not result.is_error, result
    assert len(result.content) == 2 and isinstance(result.content[1], ImageContent)
    assert result.content[1].mime_type == "image/png"
    assert "\"data\":" not in result.content[0].text
    assert consume(verifier)["verdict"] == "pass"
    port = verifier.store.load(verifier.request.update_id).state.detail["trial"]["port"]
    assert f"127.0.0.1:{port}" in page["url"]


@pytest.mark.parametrize("verifier", [_ui_plan()], indirect=True)
@pytest.mark.parametrize("damage", [{"returncode": 3},
    {"captured": {"png": base64.b64encode(_png()[:-20]).decode(), "nodes": [{"role": "textarea", "name": ""}]}},
    {"captured": {"png": base64.b64encode(_png()).decode(), "nodes": []}}])
def test_invalid_capture_cannot_pass(verifier, page, damage):
    page.update(damage)
    verifier.run()
    assert consume(verifier)["verdict"] == "inconclusive"


@pytest.mark.parametrize("verifier", [_ui_plan()], indirect=True)
def test_cancelled_verifier_cannot_publish_a_capture(verifier, page):
    page["during"] = lambda: verifier.runner.cancel_execution(verifier.grant["job_id"], reason="owner stop")
    verifier.run()
    assert consume(verifier)["verdict"] == "inconclusive"
    assert not (verifier.store.root / verifier.request.update_id / "observations").exists()


_SCROLL = {"top": 500, "left": 0, "height": 2000, "viewport": 600}


def _saved(**interaction):
    """A main-window capture as earlier updates saved it, and the contract it was made under."""
    now, raw = time.time(), _png()
    contract = dict(nonce="n" * 64, update_id="su_old", attempt=1, session_id="p1", candidate_sha="2" * 40,
                    worker_pid=9, check_id="c", issued_at=now - 5, deadline=now + 60, max_output_bytes=1_000_000)
    body = dict(schema=1, **{key: contract[key] for key in ("nonce", "update_id", "attempt", "check_id", "worker_pid")},
                observed_at=now, cleanup_complete=True, accessibility={"nodes": [{"nodeId": "1"}]},
                identity=dict(app_path="/Applications/OpenProgram.app", app_pid=55, renderer_pid=66, candidate_sha="2" * 40,
                              window_id=1, web_contents_id=2, target_id="main-target", route="/s/p1",
                              bounds=dict(x=0, y=0, width=16, height=16)),
                screenshot=dict(mime_type="image/png", width=16, height=16, sha256=hashlib.sha256(raw).hexdigest(),
                                data=base64.b64encode(raw).decode()))
    if interaction:
        contract["interaction"] = {key: interaction[key] for key in ("kind", "delta_y", "target") if key in interaction}
        body["interaction"] = interaction
    return body, contract


_VIEW_STEP = {"kind": "view", "target": "dag", "before": "session", "after": "dag", "restored": "session"}
_SCROLL_STEP = {"kind": "scroll", "delta_y": -400, "before": _SCROLL, "after": {**_SCROLL, "top": 100}, "restored": _SCROLL}


@pytest.mark.parametrize("step", [{}, _VIEW_STEP, _SCROLL_STEP])
def test_a_saved_main_window_capture_still_validates(step):
    from openprogram.operations.self_update.verification.ui_checks import validate_capture
    validate_capture(*_saved(**step))


@pytest.mark.parametrize("step,mutation", [
    ({}, lambda b: b.update(cleanup_complete=False)), ({}, lambda b: b["identity"].update(route="/s/other")),
    ({}, lambda b: b["screenshot"].update(sha256="0" * 64)), ({}, lambda b: b.update(observed_at=0)),
    *((_VIEW_STEP, lambda b, key=key: b["interaction"].update({key: "wrong"})) for key in ("target", "after", "restored")),
    (_SCROLL_STEP, lambda b: b["interaction"].update(delta_y=-399)),
    *((_SCROLL_STEP, lambda b, key=key: b["interaction"][key].update(top=101)) for key in ("after", "restored")),
])
def test_a_changed_main_window_capture_does_not_validate(step, mutation):
    from openprogram.operations.self_update.verification.ui_checks import validate_capture
    body, contract = deepcopy(_saved(**step))
    mutation(body)
    with pytest.raises(ValueError):
        validate_capture(body, contract)
