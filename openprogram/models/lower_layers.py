"""What the models layer hands down to the state layer and between its parts.

``openprogram.state`` sits below the models layer and never imports it.
What it needs from it arrives through ports it owns, filled in here:

* ``state.model_facts`` — each provider's status (the settings list's
  Providers rows), how a model call's failure classifies and the usage
  scope a memory write's model calls are counted under;
* ``state.setting_rules`` — the checks of the settings the models layer
  owns: a replay recording must load, and changing the prompt-cache
  lifetime tells the prompt-cache check the next requests change on
  purpose.

Inside the layer the parts are ordered: credentials (``auth``), then the
provider adapters and their catalogue (``providers``), then usage metering
(``usage``), then what the interfaces show and change (``listing``), with
the gateway beside listing. A lower part never imports a higher one; what
it needs from one arrives through a port it owns, filled in here too (left
in ``models.part_ports``, so filling them loads none of the parts):

* ``auth.provider_port`` — the adapters' refresh hooks and sign-in steps,
  what the catalogue says about a provider, whether an error says a
  balance ran out, a ChatGPT sign-in handed to Codex (the gateway's
  ``codex_logins.add``) and a provider's settings (the credential each
  agent is set to use);
* ``auth.context`` — the conversation the running call's usage context
  names;
* ``providers.usage_port`` — what the provider call path tells usage
  metering (quota headers, finished and failed requests, a fallback
  switch) and asks of it (who is calling, a Goal's receipt, the
  prompt-cache check);
* ``providers.catalog.listed_models`` — a model the provider lists but no
  one enabled;
* ``providers.catalog.remote_port`` — another computer's OpenProgram added
  as a provider: whether it is one, its list and the address each model is
  asked on, the addresses a turn is tried at in turn, whether it is this
  computer itself, and what adding it keeps (the gateway's
  ``remote_openprogram``);
* ``usage.harnesses.common`` — what starts Codex on the
  settings the gateway gave it.

``providers.catalog.enabled_models`` (the enabled models changed) is filled
by the Worker alone as it starts (``interfaces/server/server.py``): only the
Worker keeps connected outside agents' files in step, never a CLI command.

The root package installs these before any other module runs. Each
provider imports its models module when it is called, never here, so
loading this stays cheap and a test that replaces a models function is
what the state layer and the lower parts see.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import importlib

from openprogram.host._platform.language import tr
from openprogram.models import part_ports
from openprogram.models.catalogue_read import local_catalogue
from openprogram.state.facts import model as model_facts, setting_rules


def _provider_status() -> dict[str, dict[str, Any]]:
    from openprogram.models.providers.catalog import registry

    return registry.check_providers()


def _classify_failure(exc: BaseException) -> tuple[str, bool]:
    from openprogram.models.providers.failures import errors

    reason, retryable = errors.classify_error(exc)
    return reason.value, retryable


def _usage_scope(*, call_kind: str, session_id: str | None = None,
                 call_label: str | None = None):
    from openprogram.models import usage

    return usage.usage_scope(
        call_kind=call_kind, session_id=session_id, call_label=call_label,
    )


def _check_replay_recording(_value: Any, config: dict) -> str | None:
    """A replay recording must load before ``record_replay`` points at it."""
    section = config.get("record_replay")
    section = section if isinstance(section, dict) else {}
    if section.get("mode") != "replay":
        return None
    try:
        from openprogram.models.providers.recording.recording import resolve_recording_selector
        from openprogram.models.providers.recording.replay import ReplayProvider

        ReplayProvider(resolve_recording_selector(str(section.get("file", ""))))
    except (OSError, ValueError, RuntimeError) as exc:
        return tr(f"invalid replay recording: {exc}", f"用于回放的录制无效：{exc}")
    return None


def _prompt_cache_ttl_written(_value: Any) -> None:
    # Every conversation's next request changes its cache lifetime on
    # purpose: the prompt-cache check records it as expected.
    from openprogram.models.usage.prefix_fingerprint import expect_break_everywhere

    expect_break_everywhere("ttl_switch")



# --- auth.provider_port -----------------------------------------------------

_SIGN_IN_STEPS = {
    "openai-codex": "openprogram.models.providers.adapters.openai_codex.auth_adapter",
    "gemini-subscription": "openprogram.models.providers.adapters.google_gemini_cli.auth_adapter",
    "xai-subscription": "openprogram.models.providers.adapters.xai_subscription.auth_adapter",
    "github-copilot": "openprogram.models.providers.adapters.github_copilot.auth_adapter",
}


def _register_auth_adapters() -> None:
    from openprogram.models.providers.catalog import register

    register.register_auth_adapters()


def _sign_in_steps(provider_id: str) -> Any:
    module = _SIGN_IN_STEPS.get(provider_id)
    return importlib.import_module(module) if module else None


def _is_local_provider(provider_id: str) -> bool:
    from openprogram.models.providers.catalog import local

    return local.is_local_provider(provider_id)


def _local_provider_ids() -> list[str]:
    from openprogram.models.providers.catalog.local import LOCAL_PROVIDERS, is_local_provider
    from openprogram.models.providers.settings.config_read import read_providers_config

    return sorted(LOCAL_PROVIDERS.keys() | {p for p in read_providers_config() if is_local_provider(p)})


def _label_for(provider_id: str) -> str | None:
    from openprogram.models.providers.catalog import metadata

    return metadata.label_for(provider_id)


def _catalogue_env_var(provider_id: str) -> str | None:
    from openprogram.models.providers.catalog import metadata

    return metadata.catalogue_env_var(provider_id)


def _default_api_for(provider_id: str) -> str | None:
    from openprogram.models.providers.catalog import metadata

    return metadata.default_api_for(provider_id)


def _catalogue_providers() -> list[dict]:
    from openprogram.models.providers.catalog.sources import models_dev

    return models_dev.list_providers()


def _is_billing_exhausted(text: str) -> bool:
    from openprogram.models.providers.failures import errors

    return errors.is_billing_exhausted(text)


def _provider_settings(provider_id: str) -> dict:
    from openprogram.models.providers.settings.config_read import read_providers_config

    return read_providers_config().get(provider_id) or {}


def _signed_in(credential: Any) -> None:
    if getattr(credential, "provider_id", "") != "openai-codex":
        return
    from openprogram.models.gateway.codex import logins as codex_logins
    from openprogram.models.providers.adapters.openai_codex import auth_adapter

    auth = auth_adapter.codex_auth_of(credential)
    if auth is not None:
        codex_logins.add(auth)


# --- auth.context -----------------------------------------------------------

def _call_conversation() -> str:
    from openprogram.models.usage import context

    ctx = context.current_usage_context()
    return ctx.parent_session_id or ctx.goal_session_id or ctx.session_id or ""


# --- providers.usage_port ---------------------------------------------------

def _observe_headers(provider: str, token, headers, *, account=None):
    from openprogram.models.usage import quota

    return quota.observe_headers(provider, token, headers, account=account)


def _observe_codex_frame(provider: str, token, frame, *, account=None):
    from openprogram.models.usage import quota

    return quota.observe_codex_frame(provider, token, frame, account=account)


def _exhausted_report(provider: str, account=None):
    from openprogram.models.usage import quota

    return quota.exhausted_report(provider, account)


def _exhausted_limit(provider: str, account=None):
    from openprogram.models.usage import quota

    return quota.exhausted_limit(provider, account)


def _after_failure(provider: str, exc: BaseException) -> None:
    from openprogram.models.usage import quota_fetchers

    quota_fetchers.after_failure(provider, exc)


def _call_context():
    from openprogram.models.usage import context

    return context.call_context()


def _request_context(session_id=None):
    from openprogram.models.usage import context

    return context.request_context(session_id)


def _usage_scope_of(**fields):
    from openprogram.models import usage

    return usage.usage_scope(**fields)


def _build_message_event(model, message, **kwargs):
    from openprogram.models.usage import recorder

    return recorder.build_message_event(model, message, **kwargs)


def _run_usage_hooks(event) -> None:
    from openprogram.models.usage import recorder

    recorder.run_usage_hooks(event)


def _record_message(model, message, **kwargs):
    from openprogram.models import usage

    return usage.record_message(model, message, **kwargs)


def _record_failed_request(model, partial, **kwargs):
    from openprogram.models import usage

    return usage.record_failed_request(model, partial, **kwargs)


def _record_route_switch(**fields) -> None:
    from openprogram.models.usage import recorder

    recorder.record_route_switch(**fields)


def _rolling_spend_events(since_ts: float) -> list[dict[str, Any]]:
    from openprogram.models.providers.charges import charged_usd
    from openprogram.models.usage import recorder
    from openprogram.state.paths import get_state_dir

    ledger = recorder.default_ledger
    owns_ledger = False
    if ledger is None:
        db_path = get_state_dir() / "usage.db"
        if not db_path.is_file():
            return []
        from openprogram.models.usage.ledger import UsageLedger

        ledger = UsageLedger(db_path)
        owns_ledger = True
    try:
        conn = ledger.connection()
        rows = conn.execute(
            "SELECT event_id, ts, cost_total, workspace_id, tenant_id, principal_id, session_id, billing_mode, provider "
            "FROM usage_events WHERE ts >= ? AND cost_total > 0 ORDER BY ts ASC",
            (float(since_ts),),
        ).fetchall()
    finally:
        if owns_ledger:
            ledger.close()
    return [
        {
            "event_id": r[0],
            "ts": float(r[1]),
            "cost_usd": charged_usd(r[8], r[2]),
            "tenant_id": r[3] or r[4] or r[5],
            "session_id": r[6],
            "billing_mode": r[7] or "platform",
        }
        for r in rows
    ]


def _begin_request(model, options, **kwargs):
    from openprogram.models.usage import request

    return request.RequestReceipt.begin(model, options, **kwargs)


def _check_request(captured):
    from openprogram.models.usage import prefix_fingerprint

    return prefix_fingerprint.check_request(captured)


def _settle_check(check, usage):
    from openprogram.models.usage import prefix_fingerprint

    return prefix_fingerprint.settle_check(check, usage)


def _expect_break(session_id, cause: str) -> None:
    from openprogram.models.usage import prefix_fingerprint

    prefix_fingerprint.expect_break(session_id, cause)


# --- providers.catalog.remote_port ------------------------------------------

def _remote_is_remote_id(provider_id: str) -> bool:
    from openprogram.models.gateway import remote_openprogram

    return remote_openprogram.is_remote_id(provider_id)


def _remote_left_out(provider_id: str, pcfg: dict) -> bool:
    from openprogram.models.gateway import remote_openprogram

    return remote_openprogram.left_out(provider_id, pcfg)


def _remote_row_base(pcfg: dict, row: dict):
    from openprogram.models.gateway import remote_openprogram

    return remote_openprogram.row_base(pcfg, row)


def _remote_fetch_models(provider_id: str, timeout: float = 15.0):
    from openprogram.models.gateway import remote_openprogram

    return remote_openprogram.fetch_models(provider_id, timeout)


def _remote_describe(base_url: str) -> dict:
    from openprogram.models.gateway import remote_openprogram

    return remote_openprogram.describe(base_url)


def _remote_bases(provider_id: str, api: str) -> list:
    from openprogram.models.gateway import remote_openprogram

    return remote_openprogram.bases(provider_id, api)


def _remote_paired_computers() -> list:
    from openprogram.models.gateway import remote_openprogram

    return remote_openprogram.paired_computers()


def _remote_pinned_credential(model, opts=None) -> str:
    from openprogram.models.gateway import remote_openprogram

    return remote_openprogram.pinned_credential(model, opts)


def _remote_transport_kind(pcfg: dict) -> str:
    from openprogram.models.gateway import remote_openprogram

    at = remote_openprogram.reached(pcfg)
    if not at:
        return ""
    return "lan" if remote_openprogram._is_lan_route(at) else "remote"


def _remote_answered(provider_id: str, base_url: str) -> None:
    from openprogram.models.gateway import remote_openprogram

    remote_openprogram.answered(provider_id, base_url)


def _remote_added(provider_id: str, found: dict) -> None:
    from openprogram.models.gateway import remote_openprogram

    remote_openprogram.added(provider_id, found)


# --- providers.catalog.listed_models ----------------------------------------

def _spec_row_for(provider_id: str, model_id: str):
    from openprogram.models.listing import listing

    return listing.spec_row_for(provider_id, model_id)


# --- usage.harnesses.common -------------------------------------------------

def _agent_started_by(agent: str) -> list[str]:
    from openprogram.models.gateway.agents import codex_cli

    return codex_cli.started_by() if agent == "codex" else []


def _claude_app_dirs() -> list[Path]:
    from openprogram.models.gateway.agents import desktop_dirs

    found: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path | None) -> None:
        if path is not None and path not in seen:
            seen.add(path)
            found.append(path)

    for dirs in desktop_dirs.sets():
        add(dirs.data)
        add(dirs.three_p)
    add(desktop_dirs.isolated())
    return found


def register() -> None:
    model_facts.register(
        provider_status=_provider_status,
        classify_failure=_classify_failure,
        usage_scope=_usage_scope,
        claude_app_dirs=_claude_app_dirs,
    )
    setting_rules.register("record_replay.mode", check=_check_replay_recording)
    setting_rules.register("record_replay.file", check=_check_replay_recording)
    setting_rules.register("models.prompt_cache_ttl", after_write=_prompt_cache_ttl_written)
    part_ports.fill(
        "openprogram.models.auth.provider_port",
        register_auth_adapters=_register_auth_adapters,
        sign_in_steps=_sign_in_steps,
        is_local_provider=_is_local_provider,
        local_provider_ids=_local_provider_ids,
        label_for=_label_for,
        catalogue_env_var=_catalogue_env_var,
        default_api_for=_default_api_for,
        catalogue_providers=_catalogue_providers,
        local_catalogue=local_catalogue,
        is_billing_exhausted=_is_billing_exhausted,
        signed_in=_signed_in,
        provider_settings=_provider_settings,
    )
    part_ports.fill("openprogram.models.auth.context", call_conversation=_call_conversation)
    part_ports.fill(
        "openprogram.models.providers.usage_port",
        observe_headers=_observe_headers,
        observe_codex_frame=_observe_codex_frame,
        exhausted_report=_exhausted_report,
        exhausted_limit=_exhausted_limit,
        after_failure=_after_failure,
        call_context=_call_context,
        request_context=_request_context,
        usage_scope=_usage_scope_of,
        build_message_event=_build_message_event,
        run_usage_hooks=_run_usage_hooks,
        record_message=_record_message,
        record_failed_request=_record_failed_request,
        record_route_switch=_record_route_switch,
        rolling_spend_events=_rolling_spend_events,
        begin_request=_begin_request,
        check_request=_check_request,
        settle_check=_settle_check,
        expect_break=_expect_break,
    )
    part_ports.fill("openprogram.models.providers.catalog.listed_models", spec_row_for=_spec_row_for)
    part_ports.fill(
        "openprogram.models.providers.catalog.remote_port",
        is_remote_id=_remote_is_remote_id,
        left_out=_remote_left_out,
        row_base=_remote_row_base,
        fetch_models=_remote_fetch_models,
        describe=_remote_describe,
        added=_remote_added,
        bases=_remote_bases,
        answered=_remote_answered,
        paired_computers=_remote_paired_computers,
        pinned_credential=_remote_pinned_credential,
        transport_kind=_remote_transport_kind,
    )
    part_ports.fill("openprogram.models.usage.harnesses.common", started_by=_agent_started_by)

__all__ = ["register"]
