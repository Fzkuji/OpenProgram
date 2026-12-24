from __future__ import annotations

import importlib
import json
import shutil
import sys
import threading

from openprogram.operations.diagnostics import checks as doctor
from openprogram.host.security import runtime_http_audit


def _inventory(**overrides):
    values = {
        "unregistered": (),
        "active_unmanaged_transports": (),
        "registry_without_consumer": (),
        "stale_exclusions": (),
    }
    values.update(overrides)
    return runtime_http_audit.RuntimeHTTPInventory(**values)


def test_doctor_reports_owner_policy_and_recent_sanitized_denials():
    runtime_http_audit.clear_runtime_http_audit()
    runtime_http_audit.record_runtime_http_denial(
        consumer="tool.web_fetch",
        reason="PRIVATE_ADDRESS",
        url="https://user:BEARER-TOKEN@example.com/path?token=QUERY-SECRET",
        delegated_to_policy_proxy=True,
    )
    config = {
        "security": {
            "outbound_url": {
                "exceptions": [
                    {
                        "consumer": "skills.configured.catalog",
                        "origin": "https://catalog.corp.example:8443",
                    },
                    {
                        "consumer": "provider.configured_api",
                        "cidr": "10.20.0.0/16",
                    },
                ],
                "policy_proxy": {
                    "url": "http://127.0.0.1:3128",
                    "enforces_target_policy": True,
                },
            }
        }
    }

    rows = doctor.runtime_http_checks(config=config, inventory=_inventory())
    by_label = {label: (ok, detail) for ok, label, detail in rows}

    assert set(by_label) == {
        "runtime-http-registry",
        "runtime-http-owner-exceptions",
        "runtime-http-policy-proxy",
        "runtime-http-recent-denials",
        "runtime-http-unmanaged-transport",
    }
    assert by_label["runtime-http-registry"][0]
    assert (
        "skills.configured.catalog=https://catalog.corp.example:8443"
        in by_label["runtime-http-owner-exceptions"][1]
    )
    assert (
        "provider.configured_api=10.20.0.0/16"
        in by_label["runtime-http-owner-exceptions"][1]
    )
    assert by_label["runtime-http-policy-proxy"] == (
        True,
        "delegated to http://127.0.0.1:3128; target-policy enforcement asserted",
    )
    assert "PRIVATE_ADDRESS" in by_label["runtime-http-recent-denials"][1]
    output = repr(rows)
    assert "BEARER-TOKEN" not in output
    assert "QUERY-SECRET" not in output


def test_doctor_fails_closed_for_invalid_config_and_inventory_gaps():
    invalid = {
        "security": {
            "outbound_url": {
                "exceptions": [
                    {
                        "consumer": "skills.configured.catalog",
                        "origin": "https://user:BEARER-TOKEN@example.com/path?token=QUERY-SECRET",
                    }
                ]
            }
        }
    }
    issue = runtime_http_audit.RuntimeHTTPCall(
        path="runtime/raw.py",
        line=9,
        kind="requests.get",
    )
    rows = doctor.runtime_http_checks(
        config=invalid,
        inventory=_inventory(
            unregistered=(issue,),
            active_unmanaged_transports=("channel.slack.gateway_sdk",),
        ),
    )
    by_label = {label: (ok, detail) for ok, label, detail in rows}

    assert not by_label["runtime-http-registry"][0]
    assert not by_label["runtime-http-owner-exceptions"][0]
    assert not by_label["runtime-http-policy-proxy"][0]
    assert not by_label["runtime-http-unmanaged-transport"][0]
    output = repr(rows)
    assert "BEARER-TOKEN" not in output
    assert "QUERY-SECRET" not in output


def test_doctor_scans_all_installed_application_packages():
    rows = doctor.runtime_http_checks(config={})
    by_label = {label: (ok, detail) for ok, label, detail in rows}

    assert by_label["runtime-http-registry"] == (
        True,
        "all Runtime HTTP calls and registry consumers classified",
    )


def test_run_checks_reuses_one_runtime_http_inventory(monkeypatch):
    calls = 0

    def fake_runtime_checks():
        nonlocal calls
        calls += 1
        return [
            (True, "runtime-http-registry", "classified"),
            (True, "runtime-http-owner-exceptions", "none"),
            (True, "runtime-http-policy-proxy", "disabled"),
            (True, "runtime-http-recent-denials", "none"),
            (True, "runtime-http-unmanaged-transport", "none active"),
        ]

    monkeypatch.setattr(doctor, "CHECKS", ())
    monkeypatch.setattr("openprogram.host.system_access.doctor_rows", lambda: [])
    monkeypatch.setattr(doctor, "runtime_http_checks", fake_runtime_checks)
    monkeypatch.setattr(doctor, "_check_command_shell", lambda: (True, "command shell", "bash"))
    monkeypatch.setattr(doctor, "_check_background_commands", lambda: (True, "background commands", "listed"))
    monkeypatch.setattr(
        "openprogram.host._platform.environment.platform_environment_advisories", lambda _path: []
    )

    rows = doctor.run_checks()

    assert calls == 1
    assert [row["label"] for row in rows] == [
        "runtime-http-registry",
        "runtime-http-owner-exceptions",
        "runtime-http-policy-proxy",
        "runtime-http-recent-denials",
        "runtime-http-unmanaged-transport",
        "command shell",
        "background commands",
    ]


def test_checks_that_wait_run_side_by_side(monkeypatch):
    """The answer takes about as long as the slowest check, and the rows keep their order."""
    together = threading.Barrier(6)

    def waits(answer):
        def check(*_args):
            together.wait(10)
            return answer
        return check

    def quick():
        return True, "quick", "here"

    def port():
        together.wait(10)
        raise OSError("no answer")

    monkeypatch.setattr(doctor, "CHECKS", (port, quick))
    monkeypatch.setattr(doctor, "_WAITING", (port,))
    monkeypatch.setattr("openprogram.host.system_access.doctor_rows", waits([{"id": "access"}]))
    monkeypatch.setattr(doctor, "runtime_http_checks", waits([(True, "http", "")]))
    monkeypatch.setattr(doctor, "_check_command_shell", waits((True, "shell", "")))
    monkeypatch.setattr(doctor, "_check_background_commands", waits((True, "background", "")))
    monkeypatch.setattr("openprogram.host._platform.environment.platform_environment_advisories",
                        waits([(True, "platform", "")]))

    rows = doctor.run_checks()

    assert [row["id"] for row in rows] == ["port", "quick", "runtime_http:http", "platform:platform", "access",
                                           "command_shell", "background_commands"]
    assert rows[0] == {"id": "port", "ok": False, "label": "port", "detail": "OSError: no answer"}


def test_a_module_that_cannot_be_imported_is_one_row(monkeypatch):
    """The doctor answers for a damaged installation: the check that needs the module says so."""
    damaged = "openprogram.host.processes.unlisted"

    def needs_it():
        importlib.import_module(damaged)
        return True, "background commands", "listed"

    monkeypatch.setitem(sys.modules, damaged, None)
    monkeypatch.setattr(doctor, "CHECKS", ())
    monkeypatch.setattr("openprogram.host.system_access.doctor_rows", lambda: [])
    monkeypatch.setattr(doctor, "runtime_http_checks", lambda: [])
    monkeypatch.setattr(doctor, "_check_command_shell", lambda: (True, "shell", ""))
    monkeypatch.setattr(doctor, "_check_background_commands", needs_it)
    monkeypatch.setattr("openprogram.host._platform.environment.platform_environment_advisories", lambda _path: [])
    rows = {row["id"]: row for row in doctor.run_checks()}
    assert rows["command_shell"]["status"] == "granted"
    assert rows["background_commands"]["status"] == "failed" and damaged in rows["background_commands"]["detail"]


def test_an_unchanged_tree_is_not_scanned_again(tmp_path, monkeypatch):
    """Parsing every source takes seconds: only one whose text changed is parsed again."""
    tree = tmp_path / "package"
    tree.mkdir()
    source = tree / "module.py"
    source.write_text("import httpx\nhttpx.get('https://example.com')\n")
    (tree / "other.py").write_text("import requests\nrequests.get('https://example.com')\n")
    stored = tmp_path / "cache"
    parsed = []
    real = runtime_http_audit.read_source
    monkeypatch.setattr(runtime_http_audit, "read_source", lambda path, text: parsed.append(path) or real(path, text))

    first = runtime_http_audit.stored_scan_runtime_http(tree, stored)
    assert first == runtime_http_audit.scan_runtime_http(tree)
    parsed.clear()
    assert runtime_http_audit.stored_scan_runtime_http(tree, stored) == first and not parsed
    assert first.unregistered, "the raw call is reported, from the scan and from the stored copy"

    source.write_text("VALUE = 1\n")
    changed = runtime_http_audit.stored_scan_runtime_http(tree, stored)
    assert parsed == ["module.py"] and [call.path for call in changed.unregistered] == ["other.py"]

    # An update puts the same sources in another folder, with other times.
    moved = tmp_path / "next" / "package"
    shutil.copytree(tree, moved, copy_function=shutil.copyfile)
    parsed.clear()
    assert runtime_http_audit.stored_scan_runtime_http(moved, stored) == changed and not parsed

    # A file no version of this function wrote is no answer.
    (stored / "sources.json").write_text(json.dumps({**json.loads((stored / "sources.json").read_text()),
                                                     "sources": {"module.py": [1], "other.py": "x"}}))
    assert runtime_http_audit.stored_scan_runtime_http(moved, stored) == changed
