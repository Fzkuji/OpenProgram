"""Zero-secret-exposure credential placeholder injection & egress exfiltration guard."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import secrets
import threading
import time
from typing import Any, Callable, Sequence
from urllib.parse import unquote

from .network_policy import canonical_host, parse_domains, permits, validation_error

_log = logging.getLogger(__name__)
_REDACTION_MARKER = b"[CREDENTIAL REDACTED]"


class CredentialExfiltrationError(PermissionError):
    """Raised when a sandbox tries to send a credential placeholder to an unauthorized host or channel."""

    def __init__(
        self,
        message: str,
        *,
        secret_name: str,
        host: str,
        workspace_id: str = "default",
        reason: str = "",
    ) -> None:
        super().__init__(message)
        self.secret_name = secret_name
        self.host = host
        self.workspace_id = workspace_id
        self.reason = reason or message


@dataclass(frozen=True)
class CredentialBinding:
    """Host-side binding between an opaque placeholder token and a plaintext secret."""

    name: str
    placeholder: str
    secret_value: str
    allowed_hosts: tuple[str, ...]
    allowed_headers: tuple[str, ...] = ()
    workspace_id: str = "default"
    upgrade_https: bool = False


class CredentialInjectionTable:
    """Replaces opaque placeholders on authorized egress HTTP requests and scrubs leaked secrets in responses."""

    def __init__(
        self,
        *,
        on_exfiltration_blocked: Callable[[CredentialBinding, str], None] | None = None,
        max_audit_events: int = 256,
    ) -> None:
        self._lock = threading.RLock()
        self._bindings: dict[str, CredentialBinding] = {}
        self._on_exfiltration_blocked = on_exfiltration_blocked
        self._audit: deque[dict[str, Any]] = deque(maxlen=max(16, int(max_audit_events)))

    def register(
        self,
        name: str,
        secret_value: str,
        *,
        allowed_hosts: Sequence[str],
        allowed_headers: Sequence[str] = (),
        workspace_id: str = "default",
        placeholder: str | None = None,
        upgrade_https: bool = False,
    ) -> str:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("credential binding name must not be empty")
        raw_secret = str(secret_value or "")
        if not raw_secret:
            raise ValueError(f"credential {clean_name!r} secret_value must not be empty")
        if any(ord(c) < 32 or ord(c) == 127 for c in raw_secret):
            raise ValueError(f"credential {clean_name!r} secret_value must not contain control characters")

        raw_hosts = tuple(str(h).strip() for h in (allowed_hosts or ()) if str(h).strip())
        if not raw_hosts:
            raise ValueError(f"credential {clean_name!r} requires at least one allowed_hosts entry")
        domain_map = {h: "allow" for h in raw_hosts}
        verr = validation_error(domain_map)
        if verr:
            raise ValueError(f"invalid allowed_hosts for {clean_name!r}: {verr}")
        parsed = parse_domains(domain_map)
        if not parsed:
            raise ValueError(f"credential {clean_name!r} has no valid allowed_hosts rules")

        clean_headers = tuple(str(h).strip().lower() for h in (allowed_headers or ()) if str(h).strip())
        clean_ws = str(workspace_id or "default").strip() or "default"
        tok = str(placeholder or f"op_cred_{secrets.token_hex(16)}").strip()
        if not tok:
            raise ValueError("placeholder must not be empty")
        if any(ord(c) < 32 or ord(c) == 127 for c in tok):
            raise ValueError("placeholder must not contain control characters")

        binding = CredentialBinding(
            name=clean_name,
            placeholder=tok,
            secret_value=raw_secret,
            allowed_hosts=raw_hosts,
            allowed_headers=clean_headers,
            workspace_id=clean_ws,
            upgrade_https=bool(upgrade_https),
        )
        with self._lock:
            self._bindings[clean_name] = binding
        return tok

    def should_upgrade_https(self, host: str) -> bool:
        """Return True if any credential binding authorized for ``host`` requests host-side TLS upgrade."""
        try:
            norm_host = canonical_host(host)
        except ValueError:
            return False
        with self._lock:
            bindings = list(self._bindings.values())
        for binding in bindings:
            if not binding.upgrade_https:
                continue
            domains = parse_domains({h: "allow" for h in binding.allowed_hosts}) or ()
            if permits(domains, norm_host):
                return True
        return False

    def placeholder_env(self) -> dict[str, str]:
        """Return ``{ENV_NAME: placeholder}`` map safe to pass into sandbox environments."""
        with self._lock:
            return {name: b.placeholder for name, b in self._bindings.items()}

    def secret_values(self) -> list[str]:
        """Return registered plaintext secret values for host-side stdout/stderr redaction."""
        with self._lock:
            return [b.secret_value for b in self._bindings.values() if b.secret_value]

    def audit_events(self) -> list[dict[str, Any]]:
        """Return bounded metadata audit log (never contains plaintext secrets or placeholders)."""
        with self._lock:
            return [dict(ev) for ev in self._audit]

    def _record_audit(self, kind: str, binding: CredentialBinding, host: str) -> None:
        with self._lock:
            self._audit.append({
                "ts": time.time(),
                "kind": kind,
                "secret_name": binding.name,
                "host": host,
                "workspace_id": binding.workspace_id,
            })

    def _notify_blocked(self, binding: CredentialBinding, host: str) -> None:
        cb = self._on_exfiltration_blocked
        if cb is None:
            return
        try:
            cb(binding, host)
        except Exception:  # noqa: BLE001
            _log.debug(
                "on_exfiltration_blocked callback failed for secret=%s host=%s",
                binding.name,
                host,
                exc_info=True,
            )

    def inject_http_request(
        self,
        host: str,
        *,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[str, dict[str, str], bytes, list[str]]:
        """Validate host/header scope for matched placeholders and inject real secrets on authorized egress."""
        norm_host = canonical_host(host)
        with self._lock:
            bindings = list(self._bindings.values())

        new_path = path
        new_headers = dict(headers)
        new_body = body
        injected: list[str] = []

        for binding in bindings:
            ph = binding.placeholder
            ph_bytes = ph.encode("utf-8")
            in_header_names = any(ph in k for k in new_headers)
            in_encoded_path = (ph not in new_path) and (ph in unquote(new_path))
            in_encoded_hdr = any(
                (ph not in v) and (ph in unquote(v)) for v in new_headers.values()
            )
            in_path = ph in new_path
            matched_hdr_keys = [k for k, v in new_headers.items() if ph in v]
            in_body = ph_bytes in new_body
            if not (in_path or matched_hdr_keys or in_body or in_header_names or in_encoded_path or in_encoded_hdr):
                continue

            if in_header_names or in_encoded_path or in_encoded_hdr:
                reason = (
                    f"credential {binding.name!r} blocked due to obfuscated placeholder channel "
                    f"on host {norm_host!r}"
                )
                self._record_audit("blocked_exfiltration", binding, norm_host)
                self._notify_blocked(binding, norm_host)
                raise CredentialExfiltrationError(
                    reason,
                    secret_name=binding.name,
                    host=norm_host,
                    workspace_id=binding.workspace_id,
                    reason=reason,
                )

            domains = parse_domains({h: "allow" for h in binding.allowed_hosts}) or ()
            if not permits(domains, norm_host):
                reason = f"credential {binding.name!r} blocked for unauthorized host {norm_host!r}"
                self._record_audit("blocked_exfiltration", binding, norm_host)
                self._notify_blocked(binding, norm_host)
                raise CredentialExfiltrationError(
                    reason,
                    secret_name=binding.name,
                    host=norm_host,
                    workspace_id=binding.workspace_id,
                    reason=reason,
                )

            if binding.allowed_headers:
                disallowed_hdrs = [k for k in matched_hdr_keys if k.lower() not in binding.allowed_headers]
                if in_path or in_body or disallowed_hdrs:
                    reason = (
                        f"credential {binding.name!r} blocked outside allowed headers "
                        f"{binding.allowed_headers} on host {norm_host!r}"
                    )
                    self._record_audit("blocked_exfiltration", binding, norm_host)
                    self._notify_blocked(binding, norm_host)
                    raise CredentialExfiltrationError(
                        reason,
                        secret_name=binding.name,
                        host=norm_host,
                        workspace_id=binding.workspace_id,
                        reason=reason,
                    )

            if in_path:
                new_path = new_path.replace(ph, binding.secret_value)
            for hk in matched_hdr_keys:
                new_headers[hk] = new_headers[hk].replace(ph, binding.secret_value)
            if in_body:
                new_body = new_body.replace(ph_bytes, binding.secret_value.encode("utf-8"))

            self._record_audit("injected", binding, norm_host)
            injected.append(binding.name)

        return new_path, new_headers, new_body, injected

    def scrub_response_chunk(
        self,
        chunk: bytes,
        *,
        carry: bytes = b"",
        final: bool = False,
    ) -> tuple[bytes, bytes]:
        """Boundary-safe response scrubber holding back ``max_secret_len - 1`` trailing bytes until EOF."""
        buf = carry + chunk
        with self._lock:
            secret_bytes = sorted(
                {b.secret_value.encode("utf-8") for b in self._bindings.values() if b.secret_value},
                key=len,
                reverse=True,
            )
        if not secret_bytes:
            return buf, b""

        for sb in secret_bytes:
            if sb in buf:
                buf = buf.replace(sb, _REDACTION_MARKER)

        if final:
            return buf, b""

        tail_len = max(len(s) for s in secret_bytes) - 1
        if tail_len <= 0:
            return buf, b""
        if len(buf) <= tail_len:
            return b"", buf
        return buf[:-tail_len], buf[-tail_len:]


__all__ = [
    "CredentialBinding",
    "CredentialExfiltrationError",
    "CredentialInjectionTable",
]
