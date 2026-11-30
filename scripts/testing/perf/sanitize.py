"""Turn a raw recording (``record.py``) into the replay fixture in the repository.

    .venv/bin/python -m scripts.testing.perf.sanitize RAW.json

What is kept is the shape of each reply: keys, types, list lengths up to a
cap, identifiers and enum-like words. Every sentence, title, path, name with
a space or non-ASCII letter, email and anything key-like is replaced with
synthetic text of the same length, so render cost stays close to the real
reply while no personal content reaches the fixture. Conversations,
projects, transcripts, tabs and the file tree are not taken from the
recording at all: ``world.py`` generates them at each scale.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

FIXTURE = Path(__file__).resolve().parents[3] / "apps/web/tests/perf/fixtures/traffic.json"
LOREM = ("lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor "
         "incididunt ut labore et dolore magna aliqua ut enim ad minim veniam quis nostrud ")
SECRET_KEY = re.compile(r"(token|secret|password|passwd|cookie|api_?key|credential_value|authorization|bearer|key_tail|fingerprint)", re.I)
SESSION_ID = re.compile(r"local_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
IDENT = re.compile(r"^[A-Za-z0-9_.:+@#=-]{0,48}$")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PERSONAL_KEY = re.compile(r"^(host|hostname|computer_name|user|username|owner|email|display_name|full_name|account|account_name|login)$", re.I)
LIST_CAP = 40
# Replies whose content the walk does not depend on and that are mostly
# personal (imported histories, memory pages): an empty shape is enough.
EMPTY_LISTS = {"/api/sessions/import/candidates", "/api/memory/refs", "/api/memory/recent"}
# Answered by world.py, so the recording's copy is not stored.
GENERATED_ACTIONS = {"list_sessions", "list_projects", "load_session", "project_file_tree",
                     "list_branches", "get_running_sessions", "mark_session_read"}
# Socket pushes a fresh connection receives without asking.
CONNECT_TYPES = ("functions_list", "provider_info", "frontend_build", "worker_capabilities")
# Uncorrelated replies: the action each answers.
REPLY_TYPES = {"list_machines": "machines", "list_harnesses": "harnesses_list",
               "session_worktrees": "session_worktrees", "git_folder_status": "git_folder_status"}


def lorem(length: int) -> str:
    text = LOREM * (length // len(LOREM) + 1)
    return text[:length]


def word(length: int) -> str:
    """Synthetic identifier-like text: no spaces, same length."""
    return lorem(length).replace(" ", "-")


# Values under these keys are a closed set the code branches on.
ENUM_KEYS = {"status", "state", "kind", "scope", "role", "action", "mode", "unit", "bucket", "sort",
             "type", "widget", "level", "phase", "tone", "protocol", "api", "auth", "billing",
             "agent_id", "machine_id", "location_state", "source", "category", "error_code"}
# In a strict reply the user names types and kinds too (memory topic types).
STRICT_ENUM_KEYS = ENUM_KEYS - {"type", "kind", "category", "source", "agent_id"}
DATE = re.compile(r"^\d{4}-\d{2}(-\d{2})?([T ][\d:.+-]+)?$")
VERSION = re.compile(r"^v?\d+(\.\d+)*([-.+][A-Za-z0-9.]+)?$")


def scrub_string(value: str, key: str | None, strict: bool = False) -> str:
    if key and SECRET_KEY.search(key):
        return "" if not value else "x" * min(len(value), 16)
    if key and PERSONAL_KEY.match(key) and value:
        return "user-" + "x" * max(0, min(len(value), 24) - 5)
    if SESSION_ID.fullmatch(value) or UUID.match(value) or DATE.match(value) or VERSION.match(value):
        return value
    if value.startswith(("/", "~", "\\\\")) or re.match(r"^[A-Za-z]:\\", value):
        return "/workspace/" + word(max(1, min(len(value), 40) - 11))
    if EMAIL.search(value):
        return EMAIL.sub("user@example.test", value) if IDENT.match(EMAIL.sub("u", value)) else lorem(len(value))
    if value.startswith(("http://", "https://")):
        return value if re.match(r"^https?://(127\.0\.0\.1|localhost)", value) else "https://example.test/"
    if IDENT.match(value) and not re.search(r"[A-Za-z0-9]{28,}", value):
        if not strict or (key in STRICT_ENUM_KEYS) or not value:
            return value
        return word(len(value))
    return lorem(len(value))


def scrub(value, key: str | None = None, strict: bool = False):
    """``strict`` (replies about the user's own data) also replaces identifiers."""
    if isinstance(value, dict):
        return {(k if IDENT.match(k) and not strict else scrub_string(k, None, strict) if not IDENT.match(k) else k):
                scrub(v, k, strict) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(item, key, strict) for item in value[:LIST_CAP]]
    if isinstance(value, str):
        return scrub_string(value, key, strict)
    return value


# Replies that describe the user's own content (memory, schedule, usage
# labels, conversations, files, programs): identifiers are replaced too.
STRICT_PATHS = ("/api/memory/", "/api/scheduler/", "/api/usage/", "/api/sessions/", "/api/session/",
                "/api/context/", "/api/questions", "/api/file-paths", "/api/programs", "/api/applications",
                "/api/skills", "/api/agents", "/api/plugins", "/api/mcp/", "/api/commands", "/api/system/access")


def http_key(path: str, query: str) -> str:
    """The fixture key for a request: ids become placeholders, volatile params drop."""
    path = SESSION_ID.sub("{sid}", path)
    keep = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True)
            if k not in ("session_id", "head_id", "since", "revision", "branch_id", "path", "_")]
    return path + ("?" + urlencode(sorted(keep)) if keep else "")


def shapes(raw: dict) -> dict:
    """One scrubbed item of each generated list: world.py fills in the rest."""
    found: dict[str, dict] = {}
    for frame in raw["frames"]:
        data = frame["data"]
        if frame["dir"] != "recv" or not isinstance(data, dict):
            continue
        kind, payload = data.get("type"), data.get("data")
        if kind == "sessions_list" and payload and "session" not in found:
            found["session"] = scrub(dict(payload[0], project=""))
        elif kind == "projects_list" and isinstance(payload, dict) and "projects_list" not in found:
            project = dict(payload["projects"][0], session_ids=[], name="workspace", id="default")
            found["project"] = scrub(project)
            found["projects_list"] = scrub(dict(payload, projects=[]))
        elif kind == "session_loaded" and "session_loaded" not in found:
            found["session_loaded"] = scrub(dict(payload, turns=[], request_id=None))
        elif kind == "branches_list" and "branches_list" not in found:
            found["branches_list"] = scrub(payload)
        elif kind == "project_file_tree_result" and "file_tree" not in found:
            found["file_tree"] = scrub(dict(payload, entries=[]))
    return found


def build(raw: dict) -> dict:
    http: dict[str, dict] = {}
    for entry in raw["http"]:
        if "mark" in entry or entry.get("dropped") or "json" not in entry:
            continue
        if entry["path"].startswith("/api/auth/bootstrap"):
            continue
        body = entry["json"]
        if entry["path"] in EMPTY_LISTS:
            body = {k: ([] if isinstance(v, list) else v) for k, v in body.items()} if isinstance(body, dict) else []
        http.setdefault(http_key(entry["path"], entry.get("query", "")),
                        {"status": entry["status"], "json": scrub(body, strict=entry["path"].startswith(STRICT_PATHS))})

    connect: dict[str, dict] = {}
    replies: dict[str, list[dict]] = {}
    pending: dict[str, str] = {}
    unsolicited: dict[str, dict] = {}
    for frame in raw["frames"]:
        data = frame["data"]
        if not isinstance(data, dict):
            continue
        if frame["dir"] == "send":
            action = data.get("action")
            if action and data.get("request_id"):
                pending[data["request_id"]] = action
            continue
        if frame["dir"] != "recv":
            continue
        kind = data.get("type")
        if kind in CONNECT_TYPES:
            connect.setdefault(kind, scrub(data))
            continue
        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        action = pending.get(payload.get("request_id")) if payload else None
        if action is None:
            action = next((a for a, t in REPLY_TYPES.items() if t == kind), None)
        if action and action not in GENERATED_ACTIONS:
            replies.setdefault(action, [scrub(data, strict=action in ("git_folder_status", "session_worktrees", "review_scope", "turn_history_state"))])
        elif kind == "chat_response" and payload.get("type") == "context_stats":
            unsolicited.setdefault("context_stats", scrub(data, strict=True))
    return {
        "shapes": shapes(raw),
        "note": "Generated by scripts/testing/perf/sanitize.py from a recording of the development "
                "instance; shapes only, every text is synthetic.",
        "http": dict(sorted(http.items())),
        "ws": {"connect": [connect[k] for k in CONNECT_TYPES if k in connect],
               "replies": dict(sorted(replies.items())),
               "unsolicited": unsolicited},
    }


def leaks(text: str) -> list[str]:
    """Words of this computer and account that must not appear in the fixture."""
    import getpass
    import socket
    words = {getpass.getuser(), str(Path.home())}
    words.update(part for part in re.split(r"[.-]", socket.gethostname()) if len(part) >= 5)
    lowered = text.lower()
    return sorted(word for word in words if word and word.lower() in lowered)


def main(argv: list[str]) -> int:
    raw = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    fixture = build(raw)
    found = leaks(json.dumps(fixture, ensure_ascii=False))
    if found:
        print(f"refusing to write the fixture: it still names {found}", file=sys.stderr)
        return 1
    FIXTURE.parent.mkdir(parents=True, exist_ok=True)
    FIXTURE.write_text(json.dumps(fixture, ensure_ascii=False, indent=1, sort_keys=False) + "\n", encoding="utf-8")
    print(f"wrote {FIXTURE} ({FIXTURE.stat().st_size} bytes, {len(fixture['http'])} replies)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
