"""Destination policy and declarative egress evaluator for managed sandboxes."""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
import ipaddress
import re
import threading
import time
from typing import Any, Callable

from openprogram.host.security.url_policy import ascii_hostname


def canonical_host(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError('network host must be a nonempty hostname')
    value = value.removesuffix('.').lower()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    value = ascii_hostname(value)
    labels = value.split('.')
    if len(value) > 253 or any(not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels):
        raise ValueError('invalid network hostname')
    return value


def parse_domains(value) -> tuple[tuple[str, str], ...] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError('network_domains must be null or a hostname-to-allow/deny object')
    result = {}
    for raw, decision in value.items():
        if not isinstance(raw, str) or decision not in ('allow', 'deny'):
            raise ValueError('network domains require allow or deny decisions')
        wildcard = raw.startswith('*.')
        host = canonical_host(raw[2:] if wildcard else raw)
        if wildcard and (len(host.split('.')) < 2 or ':' in host or host.replace('.', '').isdigit()):
            raise ValueError('wildcards must name a scoped domain such as *.example.com')
        key = '*.' + host if wildcard else host
        if key in result and result[key] != decision:
            raise ValueError('conflicting canonical domain entries')
        result[key] = decision
    return tuple(sorted(result.items()))


def validation_error(value) -> str | None:
    try:
        parse_domains(value)
    except (ValueError, UnicodeError) as exc:
        return str(exc)
    return None


def permits(domains: tuple[tuple[str, str], ...], host: str) -> bool:
    host = canonical_host(host)
    decisions = [decision for pattern, decision in domains
                 if host == pattern or (pattern.startswith('*.') and host.endswith(pattern[1:]))]
    return 'allow' in decisions and 'deny' not in decisions


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_disallowed_ip(raw_ip: str) -> bool:
    ip = ipaddress.ip_address(str(raw_ip).split("%", 1)[0])
    unwrapped = getattr(ip, "ipv4_mapped", None) or ip
    if (
        not unwrapped.is_global
        or unwrapped.is_multicast
        or unwrapped.is_private
        or unwrapped.is_loopback
        or unwrapped.is_link_local
        or unwrapped.is_reserved
    ):
        return True
    if isinstance(unwrapped, ipaddress.IPv4Address):
        return unwrapped in _CGNAT_NET or unwrapped in _BENCHMARK_NET
    return False


def public_addresses(records) -> list[tuple]:
    """Reject mixed public/private/CGNAT/mapped DNS answers, then connect to these exact IPs."""
    if not records or any(_is_disallowed_ip(item[4][0]) for item in records):
        raise PermissionError('nonpublic network address')
    return list(records)


_METADATA_HOSTS = frozenset({
    "169.254.169.254",
    "100.100.100.200",
    "169.254.170.2",
    "fd00:ec2::254",
    "metadata.google.internal",
    "metadata.azure.internal",
    "instance-data.ec2.internal",
})
_METADATA_LINK_LOCAL = ipaddress.ip_network("169.254.0.0/16")
_METADATA_V6 = ipaddress.ip_network("fd00:ec2::/32")


def _is_disallowed_ip_safe(value: str) -> bool:
    try:
        return _is_disallowed_ip(value)
    except ValueError:
        return False


def _is_metadata_address(host_or_ip: str) -> bool:
    clean = str(host_or_ip).strip().strip("[]").lower().rstrip(".")
    if clean in _METADATA_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(clean.split("%", 1)[0])
        unwrapped = getattr(ip, "ipv4_mapped", None) or ip
        if isinstance(unwrapped, ipaddress.IPv4Address):
            return unwrapped in _METADATA_LINK_LOCAL
        return unwrapped in _METADATA_V6
    except ValueError:
        return False


@dataclass(frozen=True)
class EgressPolicyDecision:
    """Outcome + rule attribution for one sandbox egress check."""

    allowed: bool
    host: str
    port: int | None
    reason: str
    matched_rule: str | None
    timestamp: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class EgressPolicyEvaluator:
    """Thread-safe declarative egress policy evaluator with bounded decision audit ring."""

    def __init__(
        self,
        allowed_domains: dict[str, str] | None = None,
        *,
        allowed_ports: tuple[int, ...] = (80, 443),
        block_private_ips: bool = True,
        default_deny: bool = True,
        max_audit_entries: int = 500,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._domains = parse_domains(allowed_domains)
        self._allowed_ports = frozenset(int(p) for p in allowed_ports if 1 <= int(p) <= 65535)
        self._block_private_ips = bool(block_private_ips)
        self._default_deny = bool(default_deny)
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._audit: deque[EgressPolicyDecision] = deque(maxlen=max(10, int(max_audit_entries)))
        self._allowed_count = 0
        self._denied_count = 0

    def _record(self, dec: EgressPolicyDecision, *, record: bool = True) -> EgressPolicyDecision:
        if not record:
            return dec
        with self._lock:
            self._audit.append(dec)
            if dec.allowed:
                self._allowed_count += 1
            else:
                self._denied_count += 1
        return dec

    def evaluate(
        self,
        host: str,
        *,
        port: int | None = 443,
        resolved_ips: list[str] | tuple[str, ...] | None = None,
        record: bool = True,
    ) -> EgressPolicyDecision:
        now = float(self._clock())
        raw_host = str(host or "").strip()
        if raw_host.startswith("[") and raw_host.endswith("]"):
            raw_host = raw_host[1:-1]
        try:
            canon = canonical_host(raw_host)
        except ValueError as exc:
            return self._record(
                EgressPolicyDecision(
                    allowed=False,
                    host=raw_host,
                    port=port,
                    reason=f"invalid_host: {exc}",
                    matched_rule=None,
                    timestamp=now,
                ),
                record=record,
            )

        if _is_metadata_address(canon):
            return self._record(
                EgressPolicyDecision(
                    allowed=False,
                    host=canon,
                    port=port,
                    reason="metadata_host_blocked",
                    matched_rule="builtin:metadata",
                    timestamp=now,
                ),
                record=record,
            )

        for ip_item in resolved_ips or ():
            if _is_metadata_address(ip_item):
                return self._record(
                    EgressPolicyDecision(
                        allowed=False,
                        host=canon,
                        port=port,
                        reason="metadata_resolved_ip_blocked",
                        matched_rule="builtin:metadata",
                        timestamp=now,
                    ),
                    record=record,
                )

        if self._block_private_ips:
            if _is_disallowed_ip_safe(canon):
                return self._record(
                    EgressPolicyDecision(
                        allowed=False,
                        host=canon,
                        port=port,
                        reason="private_ip_blocked",
                        matched_rule="builtin:private_ip",
                        timestamp=now,
                    ),
                    record=record,
                )
            for ip_item in resolved_ips or ():
                try:
                    if _is_disallowed_ip(ip_item):
                        return self._record(
                            EgressPolicyDecision(
                                allowed=False,
                                host=canon,
                                port=port,
                                reason="private_resolved_ip_blocked",
                                matched_rule="builtin:private_ip",
                                timestamp=now,
                            ),
                            record=record,
                        )
                except ValueError:
                    return self._record(
                        EgressPolicyDecision(
                            allowed=False,
                            host=canon,
                            port=port,
                            reason="invalid_resolved_ip",
                            matched_rule=None,
                            timestamp=now,
                        ),
                        record=record,
                    )

        if port is not None and int(port) not in self._allowed_ports:
            return self._record(
                EgressPolicyDecision(
                    allowed=False,
                    host=canon,
                    port=int(port),
                    reason="port_not_allowed",
                    matched_rule=f"ports:{sorted(self._allowed_ports)}",
                    timestamp=now,
                ),
                record=record,
            )

        if self._domains is not None:
            matched_rules = [
                (pattern, decision)
                for pattern, decision in self._domains
                if canon == pattern or (pattern.startswith("*.") and canon.endswith(pattern[1:]))
            ]
            for pattern, decision in matched_rules:
                if decision == "deny":
                    return self._record(
                        EgressPolicyDecision(
                            allowed=False,
                            host=canon,
                            port=port,
                            reason="explicit_deny",
                            matched_rule=pattern,
                            timestamp=now,
                        ),
                        record=record,
                    )
            for pattern, decision in matched_rules:
                if decision == "allow":
                    return self._record(
                        EgressPolicyDecision(
                            allowed=True,
                            host=canon,
                            port=port,
                            reason="explicit_allow",
                            matched_rule=pattern,
                            timestamp=now,
                        ),
                        record=record,
                    )
            if self._default_deny:
                return self._record(
                    EgressPolicyDecision(
                        allowed=False,
                        host=canon,
                        port=port,
                        reason="domain_not_allowed",
                        matched_rule="default:deny",
                        timestamp=now,
                    ),
                    record=record,
                )
            return self._record(
                EgressPolicyDecision(
                    allowed=True,
                    host=canon,
                    port=port,
                    reason="default_allow",
                    matched_rule="default:allow",
                    timestamp=now,
                ),
                record=record,
            )

        if self._default_deny:
            return self._record(
                EgressPolicyDecision(
                    allowed=False,
                    host=canon,
                    port=port,
                    reason="default_deny",
                    matched_rule="default:deny",
                    timestamp=now,
                ),
                record=record,
            )
        return self._record(
            EgressPolicyDecision(
                allowed=True,
                host=canon,
                port=port,
                reason="default_allow",
                matched_rule="default:allow",
                timestamp=now,
            ),
            record=record,
        )

    def audit_log(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._audit)
        return [d.to_dict() for d in items[-max(1, int(limit)) :]]

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "total": self._allowed_count + self._denied_count,
                "allowed": self._allowed_count,
                "denied": self._denied_count,
            }


__all__ = [
    "EgressPolicyDecision",
    "EgressPolicyEvaluator",
    "canonical_host",
    "parse_domains",
    "permits",
    "public_addresses",
    "validation_error",
]
