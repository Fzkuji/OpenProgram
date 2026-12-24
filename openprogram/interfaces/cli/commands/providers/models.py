"""``openprogram models <verb>`` CLI commands."""
from __future__ import annotations

from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table


def _parse_model_spec(spec: str) -> tuple[str, str] | None:
    text = (spec or "").strip()
    if "/" in text:
        prov, mid = text.split("/", 1)
        if prov and mid:
            return prov.strip(), mid.strip()
    if ":" in text:
        prov, mid = text.split(":", 1)
        if prov and mid:
            return prov.strip(), mid.strip()
    return None


def _cmd_list(
    *,
    provider: str | None = None,
    include_all: bool = False,
    refresh: bool = False,
    as_json: bool = False,
) -> int:
    from openprogram.models import listing

    if include_all:
        if not provider:
            return emit_error("--all requires --provider PROVIDER", as_json=as_json, code=2)
        rows = listing.list_models_for_provider(provider, force_refresh=refresh)
    else:
        rows = listing.list_enabled_models()
        if provider:
            rows = [m for m in rows if m.get("provider") == provider]
    if as_json:
        emit_json({"models": rows})
        return 0
    if not rows:
        print("No models found.")
        return 0
    table_rows = [
        [
            str(m.get("provider") or provider or "-"),
            str(m.get("id") or ""),
            str(m.get("name") or m.get("id") or ""),
            "yes" if m.get("enabled", True) else "no",
            str(m.get("context_window") or "-"),
        ]
        for m in rows
    ]
    print(format_table(["provider", "id", "name", "enabled", "context"], table_rows))
    return 0


def _cmd_toggle(provider: str, model_id: str, *, enabled: bool, as_json: bool = False) -> int:
    from openprogram.models import listing

    result = listing.toggle_model(provider, model_id, enabled)
    if as_json:
        emit_json(result)
    else:
        verb = "Enabled" if enabled else "Disabled"
        print(f"{verb} {provider}/{model_id}")
    return 0


def _cmd_add(
    provider: str,
    model_id: str,
    *,
    name: str | None = None,
    context_window: int | None = None,
    max_tokens: int | None = None,
    as_json: bool = False,
) -> int:
    from openprogram.models.providers.settings.storage import add_manual_model

    try:
        row = add_manual_model(
            provider,
            model_id,
            name=name,
            context_window=context_window,
            max_tokens=max_tokens,
        )
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(row)
    else:
        print(f"Added manual model {provider}/{model_id}")
    return 0


def _cmd_remove(provider: str, model_id: str, *, as_json: bool = False) -> int:
    from openprogram.models.providers.settings.storage import remove_custom_model

    try:
        result = remove_custom_model(provider, model_id)
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)
    if as_json:
        emit_json(result)
    else:
        print(f"Removed custom model {provider}/{model_id}")
    return 0


def _cmd_fetch(provider: str, *, as_json: bool = False) -> int:
    from openprogram.models import listing

    result = listing.fetch_models_remote(provider)
    if as_json:
        emit_json(result)
        return 0 if not result.get("error") else 1
    if result.get("error"):
        return emit_error(str(result["error"]), as_json=False)
    models = result.get("models") or []
    print(f"Fetched {len(models)} model(s) from {provider}.")
    return 0


def _cmd_test(provider: str, *, model: str | None = None, as_json: bool = False) -> int:
    from openprogram.models import listing

    result = listing.test_provider(provider, model=model)
    ok = bool(result.get("ok"))
    if as_json:
        emit_json(result)
        return 0 if ok else 1
    if not ok:
        return emit_error(str(result.get("error") or result.get("message") or "Model test failed"), as_json=False)
    print(f"Model test passed for {provider}" + (f" ({model})" if model else "") + ".")
    return 0


def _cmd_default(model_spec: str | None, *, clear: bool = False, as_json: bool = False) -> int:
    from openprogram.models.providers.catalog.last_used import (
        forget_last_used_model,
        read_last_used_model,
        record_last_used_model,
    )

    if clear:
        forget_last_used_model()
        if as_json:
            emit_json({"provider": None, "model": None})
        else:
            print("Cleared default model.")
        return 0
    if model_spec:
        pair = _parse_model_spec(model_spec)
        if pair is None:
            return emit_error(f"Expected PROVIDER/MODEL, got {model_spec!r}", as_json=as_json, code=2)
        record_last_used_model(pair[0], pair[1])
        if as_json:
            emit_json({"provider": pair[0], "model": pair[1]})
        else:
            print(f"Default model set to {pair[0]}/{pair[1]}")
        return 0
    pair = read_last_used_model()
    if as_json:
        emit_json({"provider": pair[0], "model": pair[1]} if pair else {"provider": None, "model": None})
    elif pair:
        print(f"{pair[0]}/{pair[1]}")
    else:
        print("(none)")
    return 0


def _cmd_auto(*, allow: list[str] | None = None, exclude: list[str] | None = None, allow_all: bool = False,
              as_json: bool = False) -> int:
    """The models Auto chooses from: list them with their class, or change which it may use."""
    from openprogram.models.listing import auto_model

    asked = allow or exclude or []
    pairs = [_parse_model_spec(spec) for spec in asked]
    if None in pairs:
        return emit_error(f"Expected PROVIDER/MODEL, got {asked[pairs.index(None)]!r}", as_json=as_json, code=2)
    refs = ["/".join(pair) for pair in pairs if pair]
    if exclude:
        known = {f"{row['provider']}/{row['id']}" for row in auto_model.overview()}
        unknown = [ref for ref in refs if ref not in known]
        if unknown:
            return emit_error(f"Not an enabled model: {', '.join(unknown)}", as_json=as_json, code=2)
        auto_model.set_allowed(refs, False)
    elif allow:
        auto_model.set_allowed(refs, True)
    elif allow_all:
        auto_model.set_allowed(sorted(auto_model.excluded()), True)
    rows = auto_model.overview()
    if as_json:
        emit_json({"models": rows})
        return 0
    if not rows:
        print("No enabled models. Enable one with: openprogram models enable PROVIDER MODEL")
        return 0
    print(format_table(["class", "provider", "id", "$ per 1M tokens", "used by Auto"], [
        [row["class"], row["provider"], row["id"],
         "-" if row["price_per_million"] is None else f"{row['price_per_million']:.2f}",
         "no" if not row["allowed"] else "yes" if row["ready"] else "yes, not ready now"]
        for row in rows
    ]))
    if not any(row["allowed"] for row in rows):
        print("Auto may use none of them: messages on Auto fail until you allow one.")
    return 0


def dispatch_models(args, parser) -> int:
    """Run ``openprogram models <verb>`` and return process exit code."""
    verb = getattr(args, "models_verb", None)
    as_json = bool(getattr(args, "json", False))
    if verb == "list":
        return _cmd_list(
            provider=getattr(args, "provider", None),
            include_all=bool(getattr(args, "all", False)),
            refresh=bool(getattr(args, "refresh", False)),
            as_json=as_json,
        )
    if verb == "enable":
        return _cmd_toggle(args.provider, args.model_id, enabled=True, as_json=as_json)
    if verb == "disable":
        return _cmd_toggle(args.provider, args.model_id, enabled=False, as_json=as_json)
    if verb == "add":
        return _cmd_add(
            args.provider,
            args.model_id,
            name=getattr(args, "name", None),
            context_window=getattr(args, "context_window", None),
            max_tokens=getattr(args, "max_tokens", None),
            as_json=as_json,
        )
    if verb == "remove":
        return _cmd_remove(args.provider, args.model_id, as_json=as_json)
    if verb == "fetch":
        return _cmd_fetch(args.provider, as_json=as_json)
    if verb == "test":
        return _cmd_test(args.provider, model=getattr(args, "model", None), as_json=as_json)
    if verb == "default":
        return _cmd_default(
            getattr(args, "model_spec", None),
            clear=bool(getattr(args, "clear", False)),
            as_json=as_json,
        )
    if verb == "auto":
        return _cmd_auto(
            allow=getattr(args, "allow", None),
            exclude=getattr(args, "exclude", None),
            allow_all=bool(getattr(args, "allow_all", False)),
            as_json=as_json,
        )
    parser.print_commands()
    return 2
