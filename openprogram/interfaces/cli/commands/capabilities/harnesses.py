"""``openprogram harnesses <verb>`` CLI commands."""
from __future__ import annotations

from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table


def _cmd_list(*, refresh: bool = False, as_json: bool = False) -> int:
    from openprogram.runtime.harnesses import models as hm

    entries = hm.list_harnesses(refresh=refresh)
    if as_json:
        emit_json({"harnesses": entries})
        return 0
    if not entries:
        print("No external harnesses registered.")
        return 0
    rows = []
    for h in entries:
        status = "yes" if h.get("installed") else "no"
        signed = "yes" if h.get("signedIn") else ("-" if not h.get("installed") else "no")
        version = str(h.get("version") or "-")
        models_count = str(len(h.get("models") or []))
        extra = ""
        if h.get("permissionPreset"):
            extra = f"preset={h['permissionPreset']}"
        elif h.get("error"):
            extra = f"error={h['error']}"
        rows.append([str(h.get("id", "")), str(h.get("label", "")), status, signed, version, models_count, extra])
    print(format_table(["id", "label", "installed", "signed_in", "version", "models", "info"], rows))
    return 0


def _cmd_show(harness_id: str, *, refresh: bool = False, as_json: bool = False) -> int:
    from openprogram.runtime.harnesses import HARNESS_IDS
    from openprogram.runtime.harnesses import models as hm

    known = set(HARNESS_IDS.values()) | set(getattr(hm, "_READERS", {}).keys())
    if harness_id not in known:
        return emit_error(f"Unknown harness {harness_id!r}", as_json=as_json)
    entry = hm.read_harness(harness_id, refresh=refresh)
    if as_json:
        emit_json(entry)
        return 0
    print(f"ID:         {entry.get('id')}")
    print(f"Label:      {entry.get('label')}")
    print(f"Provider:   {entry.get('provider')}")
    print(f"Installed:  {entry.get('installed')}")
    print(f"Version:    {entry.get('version') or '-'}")
    print(f"Signed in:  {entry.get('signedIn')}")
    if entry.get("plan"):
        print(f"Plan:       {entry.get('plan')}")
    if entry.get("permissionPreset"):
        print(f"Preset:     {entry.get('permissionPreset')}")
    if entry.get("error"):
        print(f"Error:      {entry.get('error')}")
    print(f"Models:     {len(entry.get('models') or [])}")
    print(f"Agents:     {len(entry.get('agents') or [])}")
    return 0


def _cmd_models(harness_id: str, *, refresh: bool = False, as_json: bool = False) -> int:
    from openprogram.runtime.harnesses import HARNESS_IDS
    from openprogram.runtime.harnesses import models as hm

    known = set(HARNESS_IDS.values()) | set(getattr(hm, "_READERS", {}).keys())
    if harness_id not in known:
        return emit_error(f"Unknown harness {harness_id!r}", as_json=as_json)
    entry = hm.read_harness(harness_id, refresh=refresh)
    models = entry.get("models") or []
    if as_json:
        emit_json({"harness": harness_id, "models": models})
        return 0
    if not models:
        print(f"No models listed for {harness_id!r}.")
        return 0
    rows = [
        [
            str(m.get("id", "")),
            str(m.get("label", "")),
            "yes" if m.get("default") else "",
            ",".join(m.get("efforts") or []),
        ]
        for m in models
    ]
    print(format_table(["id", "label", "default", "efforts"], rows))
    return 0


def _cmd_update(harness_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.harnesses import models as hm

    result = hm.update_harness(harness_id)
    if as_json:
        emit_json(result)
        return 0 if result.get("ok") else 1
    if not result.get("ok"):
        return emit_error(str(result.get("error") or "Harness update failed"), as_json=False)
    print(f"Updated harness {harness_id!r}.")
    return 0


def _cmd_sign_in(harness_id: str, *, as_json: bool = False) -> int:
    if harness_id != "claude-code":
        return emit_error(
            f"Sign-in via CLI is only supported for 'claude-code' (got {harness_id!r})",
            as_json=as_json,
        )
    from openprogram.runtime.harnesses.claude_code.sign_in import sign_in

    err = sign_in()
    ok = err is None
    if as_json:
        emit_json({"harness": harness_id, "ok": ok, **({"error": err} if err else {})})
        return 0 if ok else 1
    if not ok:
        return emit_error(str(err), as_json=False)
    print("Signed in to Claude Code.")
    return 0


def dispatch_harnesses(args, parser) -> int:
    """Run ``openprogram harnesses <verb>`` and return process exit code."""
    verb = getattr(args, "harnesses_verb", None)
    as_json = bool(getattr(args, "json", False))
    refresh = bool(getattr(args, "refresh", False))
    if verb == "list":
        return _cmd_list(refresh=refresh, as_json=as_json)
    if verb == "show":
        return _cmd_show(args.harness_id, refresh=refresh, as_json=as_json)
    if verb == "models":
        return _cmd_models(args.harness_id, refresh=refresh, as_json=as_json)
    if verb == "update":
        return _cmd_update(args.harness_id, as_json=as_json)
    if verb == "sign-in":
        return _cmd_sign_in(args.harness_id, as_json=as_json)
    parser.print_commands()
    return 2
