"""Short, secret-free descriptions of credentials for listings and reports.

The CLI, the server's credential routes and :mod:`.doctor` / :mod:`.adoption`
show a credential through these helpers, so a secret is only ever shown as a
masked prefix and suffix.
"""
from __future__ import annotations
import time
from openprogram.host._platform.language import tr

from .types import Credential


def mask_secret(secret: str, keep_prefix: int = 6, keep_suffix: int = 4) -> str:
    """Return a shortened preview: ``sk-abc…z123``. Keeps enough of the
    prefix that the user can identify which key this is, enough of the
    suffix to copy-check, never enough to reconstruct."""
    if not secret:
        return ""
    if len(secret) <= keep_prefix + keep_suffix + 1:
        return "*" * len(secret)
    return f"{secret[:keep_prefix]}…{secret[-keep_suffix:]}"


def payload_summary(cred: Credential) -> str:
    p = cred.payload
    if p.kind == "api_key":
        return f"api_key {mask_secret(p.auth_value)}"
    if p.kind == "oauth":
        extra = tr(" (+refresh)", "（可续期）") if p.data.get("refresh_token") else ""
        expiry = format_expiry(p.data.get("expires_at_ms", 0))
        return f"oauth {mask_secret(p.auth_value)}{extra} {tr('exp=', '到期：')}{expiry}"
    if p.kind == "device_code":
        return f"device_code {mask_secret(p.auth_value)} {tr('exp=', '到期：')}{format_expiry(p.data.get('expires_at_ms', 0))}"
    if p.kind == "import":
        return f"import → {p.data.get('store_path')}"
    if p.kind == "credential_process":
        return f"credential_process {' '.join(p.data.get('command', []))}"
    return cred.kind


def format_expiry(ms: int) -> str:
    if not ms:
        return tr("unknown", "未知")
    delta = ms - int(time.time() * 1000)
    if delta < 0:
        return tr(f"{format_duration(-delta)} ago (expired)", f"{format_duration(-delta)}前（已过期）")
    return tr(f"in {format_duration(delta)}", f"{format_duration(delta)}后")


def format_duration(ms: int) -> str:
    seconds = ms // 1000
    if seconds < 60:
        return tr(f"{seconds}s", f"{seconds} 秒")
    if seconds < 3600:
        return tr(f"{seconds // 60}m", f"{seconds // 60} 分钟")
    if seconds < 86_400:
        return tr(f"{seconds // 3600}h", f"{seconds // 3600} 小时")
    return tr(f"{seconds // 86_400}d", f"{seconds // 86_400} 天")


__all__ = ["format_duration", "format_expiry", "mask_secret", "payload_summary"]
