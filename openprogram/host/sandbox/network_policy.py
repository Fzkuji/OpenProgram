"""Destination policy for managed sandboxes."""
from __future__ import annotations

import ipaddress
import re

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


__all__ = [
    "canonical_host",
    "parse_domains",
    "permits",
    "public_addresses",
    "validation_error",
]
