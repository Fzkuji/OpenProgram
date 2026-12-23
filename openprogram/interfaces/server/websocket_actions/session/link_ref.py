"""Parse pasted session links/references and resolve external imported source IDs."""
from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.parse import parse_qs, unquote, urlparse

_VALID_ID = re.compile(r"^[A-Za-z0-9_.:@-]{1,256}$")
_BARE_ID = re.compile(r"^[A-Za-z0-9_.:@-]{3,256}$")
_MD_LINK = re.compile(r"^\[[^\]]*\]\(([^)]+)\)$")
_SCHEME_PREFIX = re.compile(r"^(?:https?|openprogram(?:-dev)?|conversation)://", re.IGNORECASE)


@dataclass(frozen=True)
class SessionLinkRef:
    session_id: str
    message_id: str | None = None
    explicit_link: bool = False


def _validate_id(value: str | None) -> str | None:
    if not value:
        return None
    decoded = unquote(value).strip()
    return decoded if _VALID_ID.match(decoded) else None


def _extract_message_id(raw_fragment: str) -> str | None:
    frag = raw_fragment[1:] if raw_fragment.startswith("#") else raw_fragment
    if not frag or frag.lower().startswith("token="):
        return None
    return _validate_id(frag)


def _unwrap_candidate(raw: str) -> str:
    candidate = raw.strip()
    md_match = _MD_LINK.match(candidate)
    if md_match:
        candidate = md_match.group(1).strip()
    if candidate.startswith("<") and candidate.endswith(">") and len(candidate) > 2:
        candidate = candidate[1:-1].strip()
    return candidate


def _parse_url_candidate(candidate: str) -> SessionLinkRef | None:
    if re.search(r"(?:^|[/?#\\])\.\.(?:[/?#\\]|$)", candidate):
        return None
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None

    scheme = parsed.scheme.lower()
    if scheme == "conversation":
        raw_id = (parsed.netloc or "") + parsed.path.lstrip("/").rstrip("/")
        session_id = _validate_id(raw_id)
        return SessionLinkRef(session_id=session_id, explicit_link=True) if session_id else None

    if scheme in ("openprogram", "openprogram-dev"):
        segments = [p for p in [parsed.netloc, *parsed.path.split("/")] if p]
        if len(segments) == 2 and segments[0] in ("s", "session"):
            session_id = _validate_id(segments[1])
            if not session_id:
                return None
            message_id = _extract_message_id(parsed.fragment)
            return SessionLinkRef(session_id=session_id, message_id=message_id, explicit_link=True)
        qs = parse_qs(parsed.query)
        open_session = _validate_id(qs.get("open_session", [None])[0])
        if open_session:
            return SessionLinkRef(session_id=open_session, explicit_link=True)
        return None

    if scheme in ("http", "https"):
        segments = [p for p in parsed.path.split("/") if p]
        if len(segments) == 2 and segments[0] == "s":
            session_id = _validate_id(segments[1])
            if not session_id:
                return None
            message_id = _extract_message_id(parsed.fragment)
            return SessionLinkRef(session_id=session_id, message_id=message_id, explicit_link=True)
        qs = parse_qs(parsed.query)
        open_session = _validate_id(qs.get("open_session", [None])[0])
        if open_session:
            return SessionLinkRef(session_id=open_session, explicit_link=True)
        return None

    return None


def parse_session_reference(raw: str) -> SessionLinkRef | None:
    """Parse a copied session link, relative `/s/<id>`, `openprogram://` URI, or bare ID."""
    candidate = _unwrap_candidate(raw)
    if not candidate:
        return None

    if _SCHEME_PREFIX.match(candidate):
        return _parse_url_candidate(candidate)

    before_frag, sep_frag, raw_frag = candidate.partition("#")
    path_part, sep_query, query_part = before_frag.partition("?")
    segments = [p for p in path_part.strip("/").split("/") if p]

    if len(segments) == 2 and segments[0] == "s":
        session_id = _validate_id(segments[1])
        if not session_id:
            return None
        message_id = _extract_message_id(raw_frag if sep_frag else "")
        return SessionLinkRef(session_id=session_id, message_id=message_id, explicit_link=True)

    if len(segments) == 3 and segments[0] == "openprogram":
        session_id = _validate_id(segments[1])
        message_id = _validate_id(segments[2])
        if not session_id or not message_id:
            return None
        return SessionLinkRef(session_id=session_id, message_id=message_id, explicit_link=True)

    if sep_query and query_part:
        qs = parse_qs(query_part)
        open_session = _validate_id(qs.get("open_session", [None])[0])
        if open_session:
            return SessionLinkRef(session_id=open_session, explicit_link=True)

    if not any(ch.isspace() for ch in candidate) and "/" not in candidate and "://" not in candidate:
        if _BARE_ID.match(candidate):
            return SessionLinkRef(session_id=candidate, explicit_link=False)

    return None


def resolve_external_source_session_ids(candidate_id: str) -> list[str]:
    """Resolve an external imported conversation ID (e.g. Antigravity/Claude/Cursor) to local session IDs."""
    needle = (candidate_id or "").strip().lower()
    if not needle:
        return []
    try:
        from openprogram.state.store.session.external_import.ledger import known

        entries = known()  # read again only once an import changed it
    except Exception:
        return []

    found: list[str] = []
    seen: set[str] = set()
    for key, entry in entries.items():
        if not isinstance(entry, dict) or ":" not in key:
            continue
        _, _, source_id = key.partition(":")
        if source_id.lower() != needle:
            continue
        sid = entry.get("session_id")
        if isinstance(sid, str) and sid and sid not in seen:
            seen.add(sid)
            found.append(sid)
    return found
