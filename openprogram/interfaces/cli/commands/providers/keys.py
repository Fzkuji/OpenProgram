"""``openprogram providers keys <provider> ...`` — a provider's keys and sign-ins.

The same list the Providers page shows: an ordered list per provider, used
in order, in turn, or least used first. Every verb changes it through
:mod:`openprogram.models.listing.manage`, which the web routes use too, and
names a credential by its id, its name, or its 1-based place in ``list``.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from typing import Optional

from openprogram.host._platform.language import chinese_of, read, said, tr
from openprogram.interfaces.cli.terminal import cells, fit, is_tty, read_all, read_secret
from openprogram.models.listing import manage
from openprogram.models.auth.account.aliases import resolve as _canonical
from openprogram.models.auth.store import get_store
from openprogram.models.auth.types import AuthError, Credential

_log = logging.getLogger(__name__)

_STATUS = {
    "ready": ("ready", "可用"),
    "cooling": ("cooling down", "冷却中"),
    "quota": ("out of quota", "额度用完"),
    "invalid_key": ("key refused", "密钥被拒绝"),
    "needs_login": ("sign in again", "需要重新登录"),
    "not_set_up": ("provider not set up", "服务商未配置"),
    "no_file": ("sign-in file not found", "找不到登录文件"),
}
#: The orders in which a provider's keys are used, in Chinese; in English their names say it.
_ORDERS = {"in_order": "按顺序使用密钥", "evenly": "轮流使用各个密钥", "least_used": "优先使用用得最少的密钥"}


def _words(table: dict[str, tuple[str, str]], code: str) -> str:
    return tr(*table.get(code, (code, code)))


def _err(message: str) -> int:
    print(message, file=sys.stderr)
    return 1


def _credentials(provider: str) -> list[Credential]:
    return list(get_store().get(provider).credentials)


def resolve_name(provider: str, name: str) -> Optional[Credential]:
    """The credential ``name`` refers to: its id, its name (case-insensitive),
    or its 1-based place in the list."""
    creds = _credentials(provider)
    for cred in creds:
        if cred.id == name:
            return cred
    folded = name.strip().casefold()
    for cred in creds:
        if folded and folded in (cred.label.casefold(), cred.display_label().casefold()):
            return cred
    if name.strip().isdigit() and 1 <= int(name) <= len(creds):
        return creds[int(name) - 1]
    return None


def _one(provider: str, name: str) -> Optional[Credential]:
    cred = resolve_name(provider, name)
    if cred is None:
        print(tr(f"{provider} has no key or sign-in named {name!r}. "
                 f"See: openprogram providers keys {provider} list",
                 f"{provider} 没有名为 {name!r} 的密钥或登录。查看：openprogram providers keys {provider} list"), file=sys.stderr)
    return cred


def _used(at: Optional[float]) -> str:
    if not at:
        return tr("used never", "从未使用")
    from openprogram.models.auth.summary import format_duration
    age = format_duration(int(max(0.0, time.time() - at) * 1000))
    return tr(f"used {age} ago", f"{age}前使用过")


def _order(strategy: str) -> str:
    name = strategy.replace("_", "-")
    return tr(name, _ORDERS.get(strategy, name))


def _column(text: str, width: int) -> str:
    """``text`` filled up to ``width`` cells; a longer one stays whole."""
    return fit(text, max(width, cells(text)))


def _print_list(provider: str) -> None:
    listing = manage.provider_credentials(provider)
    rows = listing["credentials"]
    print(tr(f"{provider} — {_order(listing['strategy'])}", f"{provider}：{_order(listing['strategy'])}"))
    if not rows:
        print(tr("  No keys or sign-ins yet. Add one with:", "  还没有密钥或登录。添加："))
        print(f"  openprogram providers keys {provider} add")
        return
    names = [_name(r) for r in rows]
    width = max(cells(n) for n in names)
    for i, (row, name) in enumerate(zip(rows, names), 1):
        mark = "*" if row["id"] == listing["active"] else " "
        state = _words(_STATUS, row["status"]) if row["enabled"] else tr("off", "已停用")
        # Where it came from, unless the kind already says it ("import").
        origin = tr(f"env {row['env_var']}", f"环境变量 {row['env_var']}") if row["env_var"] else \
            "" if row["source"] == row["kind"] else row["source"]
        print(f" {mark}{i:>2}. {_column(name, width)}  {row['kind']:<18}  "
              f"{_column(origin, 10)}  {_column(state, 19)}  {_used(row['last_used_at'])}")
        if row["last_error"] and row["status"] != "ready":
            print(f"       {read(row['last_error'], 'message') or ''}")
        for model, until in row["blocked_models"].items():
            at = time.strftime("%Y-%m-%d %H:%M", time.localtime(until))
            print("       " + tr(f"{model} paused until {at}", f"{model} 暂停使用，{at} 恢复"))
    print(tr("\n * is the one a new conversation uses now.", "\n带 * 的是新对话现在使用的。"))


def _name(row: dict) -> str:
    """The row's name with its plan after it ("a@example.com (Plus)")."""
    plan = (row.get("identity") or {}).get("plan")
    return f"{row['display_label']} ({_plan(plan)})" if plan else row["display_label"]


_PLAN_NAMES = {"prolite": "Pro Lite"}


def _plan(plan: str) -> str:
    """A plan as its provider writes it, as a name: "pro_lite" / "prolite" → "Pro Lite"."""
    key = str(plan).strip().lower()
    return _PLAN_NAMES.get(key) or " ".join(w.capitalize() for w in key.replace("-", "_").split("_") if w)


def _cmd_list(provider: str, as_json: bool) -> int:
    if as_json:
        print(json.dumps(manage.provider_credentials(provider), indent=2, ensure_ascii=False))
        return 0
    _print_list(provider)
    return 0


def _read_key(api_key: Optional[str], from_stdin: bool, prompt: str) -> Optional[str]:
    if api_key is not None and not from_stdin:
        return api_key.strip()
    if from_stdin or not is_tty(sys.stdin):
        return read_all(sys.stdin).strip()
    return read_secret(tr(f"{prompt} (hidden): ", f"{prompt}（不显示）：")).strip()


def _login_methods(provider: str) -> list[tuple[str, str]]:
    """``(method id, title)`` of each way to connect ``provider``; the first is the default."""
    from openprogram.models.auth.login.login_method_registry import login_method_list

    return [(method.id, tr(method.label, method.label_zh)) for method in login_method_list(provider)]


def _pick_method(provider: str, method: Optional[str], key_given: bool) -> Optional[str]:
    """The way to connect: ``api_key`` when a key is given, else ``method``,
    else the only or the picked one; without a terminal, the API key read from stdin."""
    choices = _login_methods(provider)
    ids = [m for m, _ in choices]
    if not choices:
        print(tr(f"{provider} cannot be added here.", f"不能在这里添加 {provider}。"), file=sys.stderr)
        return None
    wanted = "api_key" if key_given else method
    if wanted is not None:
        if wanted not in ids:
            print(tr(f"{provider} has no way to connect named {wanted!r}. Try: {', '.join(ids)}",
                     f"{provider} 没有名为 {wanted!r} 的连接方式。可以使用：{'、'.join(ids)}"),
                  file=sys.stderr)
            return None
        return wanted
    if not is_tty(sys.stdin):
        if "api_key" in ids:
            return "api_key"
        print(tr(f"{provider}: signing in needs a terminal (ways to connect: {', '.join(ids)}).",
                 f"{provider}：登录需要在终端中进行（连接方式：{'、'.join(ids)}）。"),
              file=sys.stderr)
        return None
    if len(choices) == 1:
        return ids[0]
    from .interactive import pick_login_method_interactive
    picked = pick_login_method_interactive(provider, choices)
    if picked is not None:
        return picked
    print(tr(f"Ways to connect {provider}:", f"{provider} 的连接方式："))
    for i, (_mid, label) in enumerate(choices, 1):
        print(f"  {i}. {label}")
    try:
        pick = input(tr(f"Pick one [1-{len(choices)}] (default 1): ", f"选择一个 [1-{len(choices)}]（默认 1）：")).strip() or "1"
        return choices[int(pick) - 1][0]
    except (EOFError, ValueError, IndexError):
        print(tr("Cancelled.", "已取消。"), file=sys.stderr)
        return None


_CHECK = {
    "works": ("works", "可用"),
    "rejected": ("the provider refused this key", "服务商拒绝了这个密钥"),
    "no_credit": ("no balance left", "余额不足"),
    "not_available": ("this key cannot use the provider's models", "这个密钥不能使用该服务商的模型"),
    "unreachable": ("the provider did not answer; try again later", "服务商没有响应，请稍后重试"),
    "unverified": ("not confirmed", "未能验证"),
    "not_configured": ("the provider is not set up here, so the key was not checked", "这里未配置该服务商，没有检查密钥"),
}
# Results whose line says why: what the provider or the check said.
_SAY_WHY = ("unverified", "unreachable", "not_configured")


def _verdict(check: Optional[dict]) -> str:
    check = check or {}
    result = check.get("result") or ""
    words = _words(_CHECK, result)
    detail = (check.get("detail") or "").strip()
    if detail and (result in _SAY_WHY or (result == "works" and detail.startswith("Key accepted;"))):
        return tr(f"{words} ({detail})", f"{words}（{(read(check, 'detail') or '').strip()}）")
    return words


def _after_sign_in(provider: str, saved: str) -> None:
    """A new sign-in turns on the provider's default models and reads its model list."""
    try:
        from openprogram.models.providers.settings.login_seed_models import enable_default_models_on_login
        written = enable_default_models_on_login(provider)
        if written:
            print(tr(f"  turned on models: {', '.join(written)}", f"  已启用模型：{'、'.join(written)}"))
    except Exception:
        _log.debug("default models not turned on for %s", provider, exc_info=True)
    try:
        from openprogram.models.listing import fetch_models_remote
        res = fetch_models_remote(saved)
        if isinstance(res, dict) and res.get("fetched"):
            print(tr(f"  read {res['fetched']} models from {saved}", f"  已从 {saved} 读取 {res['fetched']} 个模型"))
    except Exception:
        _log.debug("model list not read for %s", saved, exc_info=True)


def _cmd_add(provider: str, *, name: str = "", method: Optional[str] = None,
             api_key: Optional[str] = None, api_key_stdin: bool = False, check: bool = True) -> int:
    key_given = api_key is not None or api_key_stdin
    chosen = _pick_method(provider, method, key_given)
    if chosen is None:
        return 1
    if chosen == "api_key":
        key = _read_key(api_key, api_key_stdin, tr(f"Paste the API key for {provider}", f"粘贴 {provider} 的 API 密钥"))
        if not key:
            return _err(tr("No key given; nothing saved.", "没有输入密钥，未保存任何内容。"))
        try:
            result = manage.add_api_key(provider, key, label=name, validate=check, source="cli")
        except manage.CredentialEditError as exc:
            return _err(tr(f"Not saved: {exc}", f"未保存：{said(exc)}"))
        row = result["credential"]
        print(tr(f"Added {row['display_label']} to {provider}.", f"已把 {row['display_label']} 添加到 {provider}。"))
        verdict = _verdict(result.get("check"))
        if verdict:
            print(tr(f"  check: {verdict}", f"  检查结果：{verdict}"))
        return 0
    try:
        cred = _sign_in(provider, chosen, api_key=_read_key(api_key, api_key_stdin, "")
                        if key_given else None)
    except KeyboardInterrupt:
        print(tr("\nCancelled.", "\n已取消。"), file=sys.stderr)
        return 130
    except AuthError as exc:
        return _err(tr(f"Sign-in failed: {exc}", f"登录失败：{said(exc)}"))
    except Exception as exc:
        return _err(tr(f"Sign-in failed: {exc.__class__.__name__}: {exc}", f"登录失败：{chinese_of(exc) or f'{exc.__class__.__name__}: {exc}'}"))
    from openprogram.models.auth.login.login_driver import persist
    kept = persist(cred)
    if name:
        manage.edit(kept.provider_id, kept.id, label=name)
    row = manage.credential_row(get_store().find(kept.provider_id, kept.id) or kept)
    print(tr(f"Signed in: {row['display_label']} ({kept.provider_id}).", f"已登录：{row['display_label']}（{kept.provider_id}）。"))
    _after_sign_in(provider, kept.provider_id)
    return 0


def _sign_in(provider: str, method: str, *, api_key: Optional[str]) -> Credential:
    """Run a sign-in through the shared login driver, in this terminal."""
    from openprogram.models.auth.login.login_driver import run_login
    return asyncio.run(run_login(provider, method, _TerminalLoginUi(), api_key=api_key, source="cli"))


class _TerminalLoginUi:
    """The login driver's prompts in this terminal and the system browser."""

    async def open_url(self, url: str) -> None:
        import webbrowser
        print(tr(f"\nOpen this address to continue signing in:\n  {url}\n", f"\n打开这个地址继续登录：\n  {url}\n"))
        try:
            webbrowser.open(url)
        except Exception:
            _log.debug("no browser opened for the sign-in", exc_info=True)

    async def prompt(self, message: str, *, secret: bool = False) -> str:
        loop = asyncio.get_running_loop()
        ask = read_secret if secret else input
        return (await loop.run_in_executor(None, ask, tr(f"{message}: ", f"{message}："))).strip()

    async def show_progress(self, message: str) -> None:
        print(message, flush=True)

    async def show_code(self, user_code: str, verification_uri: str) -> None:
        print(tr(f"\nGo to {verification_uri} and enter code: {user_code}\n", f"\n打开 {verification_uri} 并输入代码：{user_code}\n"),
              flush=True)


def _cmd_replace(provider: str, name: str, api_key: Optional[str], api_key_stdin: bool) -> int:
    cred = _one(provider, name)
    if cred is None:
        return 1
    key = _read_key(api_key, api_key_stdin,
                    tr(f"Paste the new key for {cred.display_label()}", f"粘贴 {cred.display_label()} 的新密钥"))
    if not key:
        return _err(tr("No key given; nothing changed.", "没有输入密钥，未作更改。"))
    try:
        result = manage.replace(provider, cred.id, key)
    except manage.CredentialEditError as exc:
        return _err(tr(f"Not replaced: {exc}", f"未更换：{said(exc)}"))
    print(tr(f"Replaced the key of {result['credential']['display_label']}.",
             f"已更换 {result['credential']['display_label']} 的密钥。"))
    return 0


def _cmd_rename(provider: str, name: str, new: str) -> int:
    cred = _one(provider, name)
    if cred is None:
        return 1
    try:
        row = manage.edit(provider, cred.id, label=new)
    except manage.CredentialEditError as exc:
        return _err(said(exc))
    print(tr(f"Renamed to {row['display_label']}.", f"已改名为 {row['display_label']}。"))
    return 0


def _cmd_enable(provider: str, name: str, enabled: bool) -> int:
    cred = _one(provider, name)
    if cred is None:
        return 1
    row = manage.edit(provider, cred.id, enabled=enabled)
    print(tr(f"{row['display_label']} is {'on' if enabled else 'off'}.", f"已{'启用' if enabled else '停用'} {row['display_label']}。"))
    return 0


def _cmd_move(provider: str, name: str, *, up: bool, down: bool, to: Optional[int]) -> int:
    cred = _one(provider, name)
    if cred is None:
        return 1
    ids = [c.id for c in _credentials(provider)]
    at = ids.index(cred.id)
    target = (to - 1) if to is not None else at - 1 if up else at + 1 if down else at
    target = max(0, min(len(ids) - 1, target))
    ids.insert(target, ids.pop(at))
    manage.reorder(provider, ids)
    _print_list(provider)
    return 0


def _cmd_check(provider: str, name: Optional[str]) -> int:
    creds = [_one(provider, name)] if name else _credentials(provider)
    if not creds or creds[0] is None:
        return 1 if name else _err(tr(f"{provider} has no keys or sign-ins to check.", f"{provider} 没有可以检查的密钥或登录。"))
    worst = 0
    for cred in creds:
        result = manage.check(provider, cred.id)
        row = result["credential"]
        print(f"{row['display_label']}{tr(': ', '：')}{_verdict(result['check']) or _words(_STATUS, row['status'])}")
        if row["status"] in ("invalid_key", "needs_login"):
            worst = 1
    return worst


def _cmd_remove(provider: str, name: str, yes: bool) -> int:
    cred = _one(provider, name)
    if cred is None:
        return 1
    if not yes:
        if not is_tty(sys.stdin):
            return _err(tr("Pass --yes to remove without a terminal.", "不在终端中运行时，加 --yes 才能移除。"))
        if input(tr(f"Remove {cred.display_label()} from {provider}? [y/N]: ",
                    f"从 {provider} 移除 {cred.display_label()}？[y/N]：")).strip().lower() not in ("y", "yes"):
            print(tr("Cancelled.", "已取消。"))
            return 0
    try:
        manage.remove(provider, cred.id)
    except manage.CredentialEditError as exc:
        return _err(said(exc))
    print(tr(f"Removed {cred.display_label()}.", f"已移除 {cred.display_label()}。"))
    return 0


def _cmd_strategy(provider: str, strategy: str) -> int:
    try:
        listing = manage.set_strategy(provider, strategy.replace("-", "_"))
    except manage.CredentialEditError as exc:
        return _err(said(exc))
    order = _order(listing["strategy"])
    print(tr(f"{provider} now uses its keys {order}.", f"{provider} 现在{order}。"))
    return 0


def dispatch_keys(args: argparse.Namespace) -> int:
    provider = _canonical(args.provider)
    cmd = getattr(args, "keys_cmd", None) or "list"
    if cmd == "list":
        return _cmd_list(provider, getattr(args, "json", False))
    if cmd == "add":
        return _cmd_add(provider, name=args.name or "", method=args.method, api_key=args.api_key,
                        api_key_stdin=args.api_key_stdin, check=not args.no_check)
    if cmd == "replace":
        return _cmd_replace(provider, args.name, args.api_key, args.api_key_stdin)
    if cmd == "rename":
        return _cmd_rename(provider, args.name, args.new_name)
    if cmd in ("enable", "disable"):
        return _cmd_enable(provider, args.name, cmd == "enable")
    if cmd == "move":
        return _cmd_move(provider, args.name, up=args.up, down=args.down, to=args.to)
    if cmd == "check":
        return _cmd_check(provider, args.name)
    if cmd == "remove":
        return _cmd_remove(provider, args.name, args.yes)
    if cmd == "strategy":
        return _cmd_strategy(provider, args.strategy)
    return _err(tr("Usage: openprogram providers keys <provider> ", "用法：openprogram providers keys <服务商> ")
                + "list|add|replace|rename|move|enable|disable|check|remove|strategy")


__all__ = ["dispatch_keys", "resolve_name"]
