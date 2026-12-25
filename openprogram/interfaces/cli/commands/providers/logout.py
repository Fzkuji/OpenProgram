"""``openprogram providers logout|status|aliases`` — removing a provider's
credentials, showing them, and the provider short names."""
from __future__ import annotations

import json
import sys

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli.terminal import fit, is_tty
from openprogram.models.auth.account.aliases import known_aliases
from openprogram.models.auth.store import get_store
from openprogram.models.auth.types import Credential, RemovalStep


def _cmd_logout(provider: str, *, skip_confirm: bool) -> int:
    """Remove every stored key and sign-in of ``provider``."""
    store = get_store()
    stored = store.get(provider).credentials
    if not stored:
        print(tr(f"{provider} has no stored keys or sign-ins; nothing to remove.", f"{provider} 没有保存的密钥或登录，无需移除。"))
        return 0
    if not skip_confirm:
        if not is_tty(sys.stdin):
            print(tr("Pass --yes to remove without a terminal.", "不在终端中运行时，加 --yes 才能移除。"), file=sys.stderr)
            return 1
        print(tr(f"About to remove {len(stored)} key(s) and sign-in(s) of {provider}:",
                 f"即将移除 {provider} 的 {len(stored)} 个密钥和登录："))
        for c in stored:
            print(f"  - {c.display_label()}")
        if input(tr("Proceed? [y/N]: ", "继续？[y/N]：")).strip().lower() not in ("y", "yes"):
            print(tr("Cancelled.", "已取消。"))
            return 0

    steps = _removal_steps(stored)
    store.delete_provider(provider)
    from openprogram.models.usage.quota import forget_accounts
    forget_accounts()
    print(tr(f"Removed {len(stored)} key(s) and sign-in(s) of {provider}.", f"已移除 {provider} 的 {len(stored)} 个密钥和登录。"))
    manual = [s for s in steps if not s.executable]
    if manual:
        print(tr("\nStill to do by hand:", "\n还需要手动完成："))
        for step in manual:
            print(f"  - {tr(step.description, step.description_zh or step.description)}")
    return 0


def _removal_steps(creds: list[Credential]) -> list[RemovalStep]:
    """What the tool an imported login came from still holds."""
    from openprogram.models.auth.adoption import _sources, source_by_id
    steps: list[RemovalStep] = []
    for cred in creds:
        src = source_by_id(str(cred.metadata.get("imported_from") or "")) or next(
            (s for s in _sources() if cred.source == "import"
             and getattr(s, "provider_id", "") == cred.provider_id), None)
        if src is None:
            continue
        try:
            steps.extend(src.removal_steps(cred))
        except Exception:
            continue
    return steps


def _cmd_status(provider: str) -> int:
    """One provider's keys and sign-ins, in order, with their state."""
    from .keys import _print_list
    _print_list(provider)
    return 0


def _cmd_aliases(as_json: bool) -> int:
    table = known_aliases()
    if as_json:
        print(json.dumps(table, indent=2))
        return 0
    print(f"{fit(tr('alias', '别名'), 24)}  {tr('canonical', '正式名称')}")
    for alias in sorted(table):
        print(f"{alias:24s}  {table[alias]}")
    print(tr("\nUse either form: `openprogram providers login codex` and "
             "`openprogram providers login openai-codex` do the same thing.",
             "\n两种写法都可以：`openprogram providers login codex` 与 `openprogram providers login openai-codex` 作用相同。"))
    return 0
