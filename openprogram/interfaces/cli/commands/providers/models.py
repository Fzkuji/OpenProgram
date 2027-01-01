"""``openprogram models <verb>`` CLI commands."""
from __future__ import annotations

from openprogram.host._platform.language import read, said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table

_CLASSES = {"fast": "快速", "balanced": "均衡", "frontier": "前沿"}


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
            return emit_error(tr("--all requires --provider PROVIDER", "--all 需要同时给出 --provider 服务商"), as_json=as_json, code=2)
        rows = listing.list_models_for_provider(provider, force_refresh=refresh)
    else:
        rows = listing.list_enabled_models()
        if provider:
            rows = [m for m in rows if m.get("provider") == provider]
    if as_json:
        emit_json({"models": rows})
        return 0
    if not rows:
        print(tr("No models found.", "没有找到模型。"))
        return 0
    table_rows = [
        [
            str(m.get("provider") or provider or "-"),
            str(m.get("id") or ""),
            str(m.get("name") or m.get("id") or ""),
            tr("yes", "是") if m.get("enabled", True) else tr("no", "否"),
            str(m.get("context_window") or "-"),
        ]
        for m in rows
    ]
    print(format_table([tr("provider", "服务商"), "id", tr("name", "名称"), tr("enabled", "已启用"), tr("context", "上下文")], table_rows))
    return 0


def _cmd_toggle(provider: str, model_id: str, *, enabled: bool, as_json: bool = False) -> int:
    from openprogram.models import listing

    result = listing.toggle_model(provider, model_id, enabled)
    if as_json:
        emit_json(result)
    else:
        verb = tr("Enabled", "已启用") if enabled else tr("Disabled", "已停用")
        print(f"{verb} {provider}/{model_id}")
    return 0


def _cmd_add(
    provider: str,
    model_id: str,
    *,
    name: str | None = None,
    context_window: int | None = None,
    max_tokens: int | None = None,
    vision: bool | None = None,
    reasoning: bool | None = None,
    as_json: bool = False,
) -> int:
    from openprogram.models.providers.settings.storage import add_manual_model

    kwargs: dict = {
        "name": name,
        "context_window": context_window,
        "max_tokens": max_tokens,
    }
    if vision is not None:
        kwargs["vision"] = vision
    if reasoning is not None:
        kwargs["reasoning"] = reasoning
    try:
        row = add_manual_model(provider, model_id, **kwargs)
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)
    if not row.get("ok", True):
        return emit_error(str(read(row, "error") or tr("Failed to add model", "添加模型失败")), as_json=as_json)
    if as_json:
        emit_json(row)
    else:
        print(tr(f"Added manual model {provider}/{model_id}", f"已添加自定义模型 {provider}/{model_id}"))
    return 0


def _cmd_remove(provider: str, model_id: str, *, as_json: bool = False) -> int:
    from openprogram.models.providers.settings.storage import remove_custom_model

    try:
        result = remove_custom_model(provider, model_id)
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json(result)
    else:
        print(tr(f"Removed custom model {provider}/{model_id}", f"已移除自定义模型 {provider}/{model_id}"))
    return 0


def _cmd_fetch(provider: str, *, as_json: bool = False) -> int:
    from openprogram.models import listing

    result = listing.fetch_models_remote(provider)
    if as_json:
        emit_json(result)
        return 0 if not result.get("error") else 1
    if result.get("error"):
        return emit_error(str(read(result, "error")), as_json=False)
    fetched = result.get("fetched")
    count = int(fetched) if isinstance(fetched, int) else len(result.get("models") or [])
    print(tr(f"Fetched {count} model(s) from {provider}.", f"已从 {provider} 获取 {count} 个模型。"))
    return 0


def _cmd_test(provider: str, *, model: str | None = None, as_json: bool = False) -> int:
    from openprogram.models import listing

    result = listing.test_provider(provider, model=model)
    ok = bool(result.get("ok"))
    if as_json:
        emit_json(result)
        return 0 if ok else 1
    if not ok:
        return emit_error(str(read(result, "error") or read(result, "message") or tr("Model test failed", "模型测试失败")), as_json=False)
    print(tr(f"Model test passed for {provider}" + (f" ({model})" if model else "") + ".",
             f"{provider}" + (f"（{model}）" if model else " ") + "的模型测试通过。"))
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
            print(tr("Cleared default model.", "已清除默认模型。"))
        return 0
    if model_spec:
        pair = _parse_model_spec(model_spec)
        if pair is None:
            return _not_a_model(model_spec, as_json)
        record_last_used_model(pair[0], pair[1])
        if as_json:
            emit_json({"provider": pair[0], "model": pair[1]})
        else:
            print(tr(f"Default model set to {pair[0]}/{pair[1]}", f"默认模型已设为 {pair[0]}/{pair[1]}"))
        return 0
    pair = read_last_used_model()
    if as_json:
        emit_json({"provider": pair[0], "model": pair[1]} if pair else {"provider": None, "model": None})
    elif pair:
        print(f"{pair[0]}/{pair[1]}")
    else:
        print(tr("(none)", "（无）"))
    return 0


def _not_a_model(spec: str, as_json: bool) -> int:
    return emit_error(tr(f"Expected PROVIDER/MODEL, got {spec!r}", f"应为 服务商/模型 的形式，得到的是 {spec!r}"), as_json=as_json, code=2)


def _cmd_auto(*, allow: list[str] | None = None, exclude: list[str] | None = None, allow_all: bool = False,
              as_json: bool = False) -> int:
    """The models Auto chooses from: list them with their class, or change which it may use."""
    from openprogram.models.listing import auto_model

    asked = allow or exclude or []
    pairs = [_parse_model_spec(spec) for spec in asked]
    if None in pairs:
        return _not_a_model(asked[pairs.index(None)], as_json)
    refs = ["/".join(pair) for pair in pairs if pair]
    if exclude:
        known = {f"{row['provider']}/{row['id']}" for row in auto_model.overview()}
        unknown = [ref for ref in refs if ref not in known]
        if unknown:
            return emit_error(tr(f"Not an enabled model: {', '.join(unknown)}", f"不是已启用的模型：{'、'.join(unknown)}"),
                              as_json=as_json, code=2)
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
        print(tr("No enabled models. Enable one with: openprogram models enable PROVIDER MODEL",
                 "没有已启用的模型。启用一个：openprogram models enable 服务商 模型"))
        return 0
    print(format_table([tr("class", "级别"), tr("provider", "服务商"), "id", tr("$ per 1M tokens", "每百万 token 价格($)"),
                        tr("used by Auto", "Auto 可用")], [
        [tr(row["class"], _CLASSES.get(row["class"], row["class"])), row["provider"], row["id"],
         "-" if row["price_per_million"] is None else f"{row['price_per_million']:.2f}",
         tr("no", "否") if not row["allowed"] else tr("yes", "是") if row["ready"] else tr("yes, not ready now", "是，目前不可用")]
        for row in rows
    ]))
    if not any(row["allowed"] for row in rows):
        print(tr("Auto may use none of them: messages on Auto fail until you allow one.",
                 "Auto 不能使用其中任何一个：允许一个之前，使用 Auto 的消息会失败。"))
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
            vision=getattr(args, "vision", None),
            reasoning=getattr(args, "thinking", None),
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
