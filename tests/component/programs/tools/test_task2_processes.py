"""Component tests for Task 2 that spawn real child processes: the Seatbelt GUI runner and Node-evaluated browser scripts."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time

import pytest

from openprogram.programs.applications.browser import page_actions as pa, safari
from openprogram.programs.tools.computer_use.computer_use import errors
from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox.broker import GuiBroker
from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox.runner import (
    GuiPythonRunner,
    GuiRunnerError,
)
from openprogram.runtime.execution.attempts import AttemptStore
from openprogram.runtime.execution.model import CapabilitySet
from openprogram.runtime.execution.recovery.effects import EffectStatus, EffectStore
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.permissions import refusal


@pytest.mark.skipif(sys.platform != "darwin", reason="strict macOS sandbox")
def test_runner_and_broker_respect_check_cancelled_and_pre_dispatch_refusals(tmp_path):
    executions = ExecutionStore(tmp_path / "effects.db")
    revision = executions.create_revision(manifest={"entrypoint": "task2-gui"})
    execution = executions.create_execution(
        execution_id="exec", run_id="run", session_id="session",
        revision_id=revision.revision_id, capabilities=CapabilitySet(),
    )
    attempts = AttemptStore(executions)
    leased, reserved = attempts.lease("exec", expected_version=execution.status_version, owner_id="w", attempt_id="att")
    active, _ = attempts.activate("att", generation=leased.generation, expected_execution_version=reserved.status_version)
    effects = EffectStore(executions)
    broker = GuiBroker(
        effects=effects, execution_id="exec", attempt_id="att",
        generation=active.generation, invocation_id="inv-1",
    )

    class CustomNotDispatched(RuntimeError):
        action_dispatched = False

    handle = broker.register(
        target="window",
        methods={
            "refuse_policy": lambda *a: (_ for _ in ()).throw(refusal.computer_use_refused_app("Keychain Access")),
            "refuse_call_err": lambda *a: (_ for _ in ()).throw(errors.BadArgument("bad arg")),
            "refuse_flag": lambda *a: (_ for _ in ()).throw(CustomNotDispatched("not sent")),
        },
        validate=lambda *a: None,
    )
    try:
        with GuiPythonRunner(broker=broker) as runner:
            for method_name in ("refuse_policy", "refuse_call_err", "refuse_flag"):
                res = runner.execute(f"await ui.call({handle!r}, {method_name!r})")
                assert res.error is not None
                assert effects.list_unresolved("exec") == []

            rows = effects.executions._connect().rows("effects", execution_id="exec")
            assert len(rows) == 3
            assert all(effects.get(r["effect_id"]).status is EffectStatus.NOT_COMMITTED for r in rows)

            # Now verify check_cancelled immediately aborts a long-running script without waiting 20s:
            polls = [0]

            def check_cancelled():
                polls[0] += 1
                if polls[0] >= 3:
                    raise RuntimeError("run stopped by user")

            t0 = time.monotonic()
            with pytest.raises(GuiRunnerError, match="execution cancelled"):
                runner.execute("import time\ntime.sleep(20)", timeout=20, check_cancelled=check_cancelled)
            assert time.monotonic() - t0 < 3.0
    finally:
        broker.revoke()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_safari_create_script_and_evaluate_source_js_execution():
    vis_script = safari.create_script("https://example.com", visible=True)
    assert "document is not missing value" in vis_script
    # When 0 document windows exist, it must make new document with properties {URL:...} and return "... 1" without opening a 2nd tab:
    assert 'if (count of (windows whose document is not missing value)) is 0 then' in vis_script
    assert 'return ((id of docWindow as text) & " 1")' in vis_script

    bg_script = safari.create_script("https://example.com", visible=False)
    assert "document is not missing value" in bg_script

    # Execute generated evaluate_source JS in node to verify real JS semantics:
    for script_in, expected in (
        ("function helper() { return 1; } helper()", 1),
        ("(el = (document.body)) => el.tagName", "BODY"),
        ("(el) => el.tagName", "DIV"),
    ):
        wrapped = pa.evaluate_source({"script": script_in})
        arg_expr = "{tagName: 'DIV'}" if script_in == "(el) => el.tagName" else "undefined"
        js_harness = (
            "globalThis.document = { body: { tagName: 'BODY' }, title: 'T' };\n"
            f"const fn = {wrapped};\n"
            f"Promise.resolve(fn({arg_expr})).then(v => console.log(JSON.stringify(v)));"
        )
        proc = subprocess.run(["node", "-e", js_harness], capture_output=True, text=True, timeout=10, check=True)
        assert json.loads(proc.stdout.strip()) == expected


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_safari_list_and_tabs_handle_non_document_window_at_index_zero(monkeypatch):
    # Verify _LIST JXA tracks seenDocWindow rather than hardcoding w === 0:
    list_jxa = safari.list_script()
    assert "w === 0" not in list_jxa

    # Execute _LIST JXA semantics in Node with window 0 having 0 tabs (e.g. Settings/Downloads)
    # and window 1 having 2 tabs with currentTab index 2:
    harness = """
globalThis.Application = function(name) {
  const wins = [
    { id: 100, tabs: { url: () => [], name: () => [] } },
    {
      id: 200,
      tabs: { url: () => ["https://one.test/", "https://two.test/"], name: () => ["One", "Two"] },
      currentTab: { index: () => 2 },
      bounds: () => ({ x: 0, y: 0, width: 1200, height: 800 }),
    },
  ];
  const windowsFn = {};
  windowsFn.id = () => wins.map(w => w.id);
  windowsFn.byId = (id) => wins.find(w => w.id === id);
  return { running: () => true, windows: windowsFn };
};
console.log(""" + list_jxa.strip() + """);
"""
    proc = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=10, check=True)
    rows = json.loads(proc.stdout.strip())
    assert len(rows) == 2
    assert rows[0]["front"] is True and rows[1]["front"] is True
    assert rows[1]["visible"] is True

    # Also verify SafariBrowser.tabs() selects the active tab even if osascript rows all had front=False:
    monkeypatch.setattr(safari, "installed", lambda: True)
    monkeypatch.setattr(safari, "_seen", [])
    monkeypatch.setattr(safari, "_selected", {})
    monkeypatch.setattr(safari, "_sessions", set())
    fallback_rows = [
        {"window": 200, "index": 1, "url": "https://one.test/", "title": "One", "visible": False, "front": False},
        {"window": 200, "index": 2, "url": "https://two.test/", "title": "Two", "visible": True, "front": False},
    ]
    monkeypatch.setattr(safari, "osascript", lambda script, **kw: json.dumps(fallback_rows))
    sb = safari.SafariBrowser("sess-saf-0")
    listed = sb.tabs()
    assert [t["current"] for t in listed] == [False, True]
    assert sb._where()["url"] == "https://two.test/"
