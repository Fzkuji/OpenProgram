"""``openprogram providers available|list|discover|adopt`` — the provider catalogue and credential adoption."""
from __future__ import annotations
import json
import sys
from typing import Any, Optional
from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.terminal import cells, fit
from openprogram.models.auth.store import get_store
from openprogram.models.auth.adoption import _sources, run_adopt_all, source_by_id as _source_by_id


def _cmd_available(
    query: Optional[str], as_json: bool, configured_only: bool = False,
) -> int:
    """List every provider OpenProgram can configure (built-in + the
    models.dev community catalogue), optionally filtered by a search term.
    The ``PROVIDER`` id column is exactly what you pass to
    ``openprogram providers login <id>``."""
    try:
        from openprogram.models.listing import list_providers
        rows = list(list_providers() or [])
    except Exception as e:  # noqa: BLE001
        print(tr(f"Could not load the provider catalogue: {e}", f"无法加载服务商列表：{said(e)}"), file=sys.stderr)
        return 1

    q = (query or "").strip().lower()
    if q:
        rows = [
            r for r in rows
            if q in (r.get("id") or "").lower()
            or q in (r.get("label") or "").lower()
        ]
    if configured_only:
        rows = [r for r in rows if r.get("configured")]
    # Configured providers first, then alphabetical by id.
    rows.sort(key=lambda r: (not r.get("configured"), (r.get("id") or "")))

    if as_json:
        slim = [{
            "id": r.get("id"),
            "label": r.get("label"),
            "configured": bool(r.get("configured")),
            "enabled": bool(r.get("enabled")),
            "api_key_env": r.get("api_key_env"),
            "model_count": r.get("model_count"),
            "supports_fetch": bool(r.get("supports_fetch")),
        } for r in rows]
        print(json.dumps(slim, indent=2, ensure_ascii=False))
        return 0

    if not rows:
        print(tr("No providers match that search.", "没有匹配的服务商。") if q else tr("No providers found.", "没有找到服务商。"))
        return 0

    def _col(key: str, cap: int, header: str) -> int:
        return max(
            min(cap, max((cells(str(r.get(key) or "")) for r in rows), default=0)),
            cells(header),
        )
    names = tr("PROVIDER", "服务商"), tr("LABEL", "名称"), tr("KEY ENV", "密钥环境变量")
    id_w, lbl_w, env_w = _col("id", 30, names[0]), _col("label", 28, names[1]), _col("api_key_env", 26, names[2])

    print(f"{fit(names[0], id_w)}  {fit(names[1], lbl_w)}  "
          f"{fit(names[2], env_w)}  {tr('MODELS  CFG', '模型数  已配置')}")
    for r in rows:
        mc = r.get("model_count")
        # Over-wide values are cut so that columns stay aligned.
        print(
            f"{fit(r.get('id') or '', id_w)}  "
            f"{fit(r.get('label') or '', lbl_w)}  "
            f"{fit(r.get('api_key_env') or '—', env_w)}  "
            f"{(str(mc) if mc is not None else '—'):>6}  "
            f"{'✓' if r.get('configured') else '·'}"
        )
    print(tr(
        f"\n{len(rows)} provider(s)" + (f" matching {query!r}" if q else "")
        + ".  Add a key with:  openprogram providers keys <PROVIDER> add",
        "\n" + (f"有 {len(rows)} 个服务商匹配 {query!r}" if q else f"共 {len(rows)} 个服务商")
        + "。添加密钥：openprogram providers keys <服务商> add",
    ))
    return 0



def _cmd_list(as_json: bool) -> int:
    """Every provider's keys and sign-ins, in each provider's order."""
    from openprogram.models.listing.manage import provider_credentials
    providers = [p.provider_id for p in get_store().list_pools()]
    if as_json:
        print(json.dumps([provider_credentials(p) for p in providers], indent=2, ensure_ascii=False))
        return 0
    if not providers:
        print(tr("No keys or sign-ins yet. Try:", "还没有密钥或登录。可以运行："))
        print("  openprogram providers discover              " + tr("# sign-ins other tools hold", "# 其他工具已有的登录"))
        print(tr("  openprogram providers keys <provider> add   # add a key or sign in",
                 "  openprogram providers keys <服务商> add     # 添加密钥或登录"))
        return 0
    from .keys import _print_list
    for i, provider in enumerate(providers):
        if i:
            print()
        _print_list(provider)
    return 0



def _cmd_discover(as_json: bool) -> int:
    from .formatting import _payload_summary
    store = get_store()
    found: list[dict[str, Any]] = []
    for src in _sources():
        try:
            creds = src.try_import(store.root)
        except Exception as e:
            found.append({"source_id": src.source_id, "error": str(e)})
            continue
        for cred in creds:
            found.append({
                "source_id": src.source_id,
                "provider": cred.provider_id,
                "name": cred.display_label(),
                "kind": cred.kind,
                "preview": _payload_summary(cred),
                "read_only": cred.read_only,
            })

    if as_json:
        print(json.dumps(found, indent=2))
        return 0

    if not found:
        print(tr("Nothing found: no Qwen or GitHub CLI sign-in on this machine.", "没有找到：这台电脑上没有 Qwen 或 GitHub CLI 的登录。"))
        return 0

    print(tr(f"Found {len(found)} adoptable credential(s):\n", f"找到 {len(found)} 个可以导入的凭据：\n"))
    print(f"{fit(tr('source', '来源'), 28)}  {fit(tr('provider', '服务商'), 24)}  {tr('preview', '预览')}")
    for f in found:
        if "error" in f:
            print(f"{f['source_id']:28s}  {fit(tr('(error)', '出错'), 24)}  {f['error']}")
            continue
        print(f"{f['source_id']:28s}  {f['provider']:24s}  {f['preview']}")
    print(tr("\nAdopt one with:  openprogram providers adopt <source_id>",
             "\n导入其中一个：openprogram providers adopt <来源>"))
    return 0



def _cmd_adopt(source_id: str) -> int:
    from .formatting import _payload_summary
    store = get_store()
    src = _source_by_id(source_id)
    if src is None:
        print(tr(f"Unknown source: {source_id!r}. "
                 f"Run `openprogram providers discover` to see available ids.",
                 f"没有来源 {source_id!r}。运行 `openprogram providers discover` 查看可用的来源。"),
              file=sys.stderr)
        return 1
    try:
        creds = src.try_import(store.root)
    except Exception as e:
        print(tr(f"Source failed: {e}", f"无法读取该来源：{said(e)}"), file=sys.stderr)
        return 1
    if not creds:
        print(tr(f"Source {source_id!r} holds no sign-in to adopt.", f"来源 {source_id!r} 中没有可以导入的登录。"), file=sys.stderr)
        return 1
    for cred in creds:
        kept = store.add_credential(cred)
        print(tr(f"Adopted {kept.provider_id}: {kept.display_label()} ({_payload_summary(kept)})",
                 f"已导入 {kept.provider_id}：{kept.display_label()}（{_payload_summary(kept)}）"))
    return 0



def _cmd_adopt_all() -> int:
    """Adopt every sign-in the sources find (CLI wrapper over
    :func:`run_adopt_all`). Exit 0 on success (even zero adopted), 1 if
    any source errored."""
    result = run_adopt_all()
    for item in result["events"]:
        level = item["level"]
        if level == "adopted":
            print(f"  + {item['provider_id']}: {item['preview']}")
        elif level == "error":
            print(f"  ! {item['source_id']}: {item['error']}", file=sys.stderr)
    print(tr(f"\nAdopted {result['adopted']} · "
             f"skipped {result['skipped']} · errored {result['errored']}",
             f"\n已导入 {result['adopted']} 个 · 跳过 {result['skipped']} 个 · 出错 {result['errored']} 个"))
    return 1 if result["errored"] else 0
