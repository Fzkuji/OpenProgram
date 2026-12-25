"""The researches of a conversation: one document of its record.

``research.json`` holds every research of the conversation, oldest first;
``research/<id>/source-<n>.txt`` holds the text of a source as the agent read
it and ``research/<id>/report-<version>.json`` a report with what the check
found. They are documents of the conversation's record, so they go with it:
into a backup, to the trash and back, and away when a private chat ends.

Statuses::

    planning     the agent prepares the plan, or waits for an answer
    planned      the plan waits for the person
    researching  the agent searches and reads
    writing      a limit was reached or the person asked for the report
    done         the report is written
    stopped      the turn ended without a report (``reason`` says why)
    cancelled    the person ended it; what was read stays
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
import uuid
from collections.abc import Callable
from typing import Any

_log = logging.getLogger(__name__)

DOCUMENT = "research.json"
SCHEMA_VERSION = 1

WORKING = ("researching", "writing")
OPEN = ("planning", "planned", "researching", "writing", "stopped")

#: Researches kept per conversation; the oldest closed one gives way.
MAX_ITEMS = 50
#: Searches listed; ``search_count`` counts on.
MAX_SEARCHES = 200
#: How long the turn of a stage may take to begin before the stage counts as stopped.
START_SECONDS = 120.0
#: Versions of one report kept.
MAX_VERSIONS = 20

LIMIT_KEYS = ("minutes", "cost_usd", "sources")
#: The most a limit can be set to: a mistyped number is refused, not obeyed.
LIMIT_MAX = {"minutes": 24 * 60.0, "cost_usd": 10_000.0, "sources": 500}
LIMIT_NAMES = {"minutes": ("minutes", "时间"), "cost_usd": ("cost in US dollars", "费用"), "sources": ("sources", "来源数量")}

#: Told after every change: ``listener(session_id, item)``.
_listeners: list[Callable[[str, dict], None]] = []
_ID = re.compile(r"[0-9a-f]{12}\Z")


class ResearchError(ValueError):
    """An action that cannot be done; the message is shown to the person, in Chinese where ``zh`` gives it."""

    def __init__(self, message: str, zh: str = "") -> None:
        super().__init__(message)
        self.zh = zh or message


def _db():
    from openprogram.runtime.context.session_database import default_db

    return default_db()


def _document(session_id: str, name: str):
    return _db().state_file(session_id, name)


def _parse(content: str | None) -> list[dict]:
    if not content:
        return []
    try:
        blob = json.loads(content)
    except ValueError:
        _log.warning("research document not readable", exc_info=True)
        return []
    items = blob.get("items") if isinstance(blob, dict) else None
    return [item for item in items or [] if isinstance(item, dict) and item.get("id")]


def load(session_id: str) -> list[dict]:
    """The researches of a conversation, oldest first."""
    if not session_id:
        return []
    document = _document(session_id, DOCUMENT)
    try:
        return _parse(document.read_text(encoding="utf-8")) if document.exists() else []
    except FileNotFoundError:
        return []


def find(session_id: str, research_id: str | None = None) -> dict | None:
    """One research by its id, or the newest of the conversation."""
    items = load(session_id)
    if research_id:
        return next((item for item in items if item["id"] == research_id), None)
    return items[-1] if items else None


def require(session_id: str, research_id: str | None = None) -> dict:
    item = find(session_id, research_id)
    if item is None:
        raise ResearchError("This conversation has no research.",
                            "本对话没有研究。")
    return item


def on_branch(item: dict, branch_id: str | None) -> bool:
    """Whether a turn on ``branch_id`` works on this research."""
    own = item.get("branch_id")
    return not own or not branch_id or own == branch_id


def current(session_id: str, branch_id: str | None = None) -> dict | None:
    """The newest research a turn on ``branch_id`` can work on."""
    return next((item for item in reversed(load(session_id)) if on_branch(item, branch_id)), None)


def _write(session_id: str, change: Callable[[list[dict]], Any], *, quiet: bool = False) -> Any:
    """Change the researches in one transaction; what ``change`` returned."""
    answer: list[Any] = [None]

    def rewrite(content: str | None) -> str:
        items = _parse(content)
        answer[0] = change(items)
        return json.dumps({"version": SCHEMA_VERSION, "items": items}, ensure_ascii=False)

    _document(session_id, DOCUMENT).change(rewrite)
    if not quiet and isinstance(answer[0], dict):
        tell(session_id, answer[0])
    return answer[0]


def update(session_id: str, research_id: str, change: Callable[[dict], Any], *, quiet: bool = False) -> dict | None:
    """Change one research in one transaction and tell the clients; the research, or None when it is gone.

    ``change`` may return False to leave everything as it is."""
    def apply(items: list[dict]) -> dict | None:
        for item in items:
            if item["id"] == research_id:
                if change(item) is not False:
                    item["updated_at"] = time.time()
                    item["revision"] = int(item.get("revision") or 0) + 1
                return item
        return None

    return _write(session_id, apply, quiet=quiet)


def create(session_id: str, question: str, *, branch_id: str | None = None, limits: dict | None = None,
           review: bool = True, ask: bool = True, notes: list[str] | None = None) -> dict:
    question = str(question or "").strip()
    if not question:
        raise ResearchError("Write what to find out: /research <question>",
                            "请写出要研究的问题：/research <问题>")
    now = time.time()
    item = {
        "id": uuid.uuid4().hex[:12], "question": question, "title": title_of(question),
        "status": "planning", "reason": "", "language": language_of(question),
        "branch_id": branch_id, "execution_id": None, "executions": [],
        # The message that started the present stage, and that stage: a turn that
        # sends it again (a retry, a continuation after a limit) works on it again.
        "message": "", "stage": "planning",
        "created_at": now, "updated_at": now, "revision": 1,
        "review": bool(review), "ask": bool(ask), "plan": None,
        "limits": {key: (limits or {}).get(key) for key in LIMIT_KEYS},
        "spent": {"seconds": 0.0, "cost_usd": 0.0, "cost_known": True, "tokens": 0},
        "active_since": None, "finish": "",
        "searches": [], "search_count": 0, "sources": [], "failed_reads": 0, "activity": None,
        "report": None, "versions": [], "notes": list(notes or []),
    }

    def add(items: list[dict]) -> dict:
        for other in items:
            if _never_began(other) and on_branch(other, branch_id):
                # Nothing was planned or read, because its message was not sent or its turn failed at once.
                other.update(stage=other["status"], status="cancelled", reason="not_started", updated_at=now)
            if other.get("status") in OPEN and on_branch(other, branch_id):
                raise ResearchError(
                    "A research is not finished in this conversation. Finish or end it first: "
                    "/research finish, /research cancel",
                    "本对话中有一项研究尚未完成。请先完成或结束它：/research finish、/research cancel")
        items.append(item)
        while len(items) > MAX_ITEMS:
            closed = next((one for one in items if one.get("status") not in OPEN), None)
            if closed is None:
                break
            items.remove(closed)
        return item

    return _write(session_id, add)


def _never_began(item: dict) -> bool:
    """A stopped research without a plan, a source or a question back: a new one takes its place."""
    return (item.get("status") == "stopped" and item.get("reason") in ("not_started", "failed", "restart", "person")
            and not item.get("plan") and not item.get("sources"))


def delete(session_id: str, research_id: str) -> dict:
    """Remove a research with its sources and reports. It cannot be undone."""
    gone: list[dict] = []

    def drop(items: list[dict]) -> None:
        for item in list(items):
            if item["id"] == research_id:
                items.remove(item)
                gone.append(item)

    _write(session_id, drop)
    if not gone:
        raise ResearchError("This conversation has no such research.",
                            "本对话没有这项研究。")
    item = gone[0]
    names = [f"source-{source['n']}.txt" for source in item.get("sources") or []]
    names += [f"report-{one['version']}.json" for one in item.get("versions") or []]
    for name in names:
        remove_part(session_id, research_id, name)
    tell(session_id, {**item, "deleted": True})
    return item


def _path(research_id: str, name: str) -> str:
    if not _ID.match(str(research_id)):
        raise ResearchError("Unknown research.",
                            "未知的研究。")
    return f"research/{research_id}/{name}"


def write_part(session_id: str, research_id: str, name: str, content: str) -> None:
    _document(session_id, _path(research_id, name)).write_text(content, encoding="utf-8")


def read_part(session_id: str, research_id: str, name: str) -> str | None:
    try:
        return _document(session_id, _path(research_id, name)).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def remove_part(session_id: str, research_id: str, name: str) -> None:
    _db().write_state_line(_document(session_id, DOCUMENT).directory, _path(research_id, name), None)


def change_part(session_id: str, research_id: str, name: str, change: Callable[[str | None], str]) -> None:
    _document(session_id, _path(research_id, name)).change(change)


# ── words ─────────────────────────────────────────────────────────────────

_CJK = re.compile(r"[㐀-鿿]")
_KANA = re.compile(r"[\u3040-\u30ff]")
_LATIN_WORD = re.compile(r"[^\W\d_\u0370-\uffff]{2,}")


def language_of(text: str) -> str:
    """``zh`` for a question written in Chinese, else ``en``: the language of what the research says itself.

    A Chinese name in an English question does not make it Chinese, and Japanese is not Chinese."""
    text = text or ""
    chinese = len(_CJK.findall(text))
    if chinese < 2 or _KANA.search(text):
        return "en"
    letter = next((char for char in text if char.isalpha()), "")
    return "zh" if _CJK.match(letter) or chinese >= len(_LATIN_WORD.findall(text)) else "en"


def say(item: dict | None, en: str, zh: str) -> str:
    return zh if (item or {}).get("language") == "zh" else en


def without_files(text: str) -> str:
    """``text`` without the lines that attach a file; one named inside a sentence keeps its name."""
    from openprogram.state.messages.attachment_markers import markers_as_names

    return markers_as_names("\n".join(line for line in text.splitlines() if not line.lstrip().startswith("[attachment: "))).strip()


def title_of(question: str) -> str:
    line = " ".join((without_files(question) or question).split())
    return line if len(line) <= 80 else line[:79].rstrip() + "…"


# ── limits ────────────────────────────────────────────────────────────────

def checked_limits(values: dict[str, Any]) -> dict[str, float | None]:
    """The limits in ``values`` as numbers; zero, empty and None mean no limit."""
    checked: dict[str, float | None] = {}
    for key, value in values.items():
        if key not in LIMIT_KEYS:
            raise ResearchError(f"Unknown limit: {key}", f"未知的上限：{key}")
        name, zh = LIMIT_NAMES[key]
        if value in (None, "", 0):
            checked[key] = None
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ResearchError(f"The limit of {name} must be a number.", f"{zh}上限必须是数字。") from None
        if isinstance(value, bool) or not 0 <= number <= LIMIT_MAX[key]:
            raise ResearchError(f"The limit of {name} must be between 0 (none) and {LIMIT_MAX[key]:g}.",
                                f"{zh}上限必须在 0（不限）到 {LIMIT_MAX[key]:g} 之间。")
        checked[key] = (math.ceil(number) if key == "sources" else number) or None
    return checked


# ── time, and what the clients see ────────────────────────────────────────

def seconds(item: dict, now: float | None = None) -> float:
    """How long turns worked on a research; waiting for the person does not count."""
    since = item.get("active_since")
    return float((item.get("spent") or {}).get("seconds") or 0) + (
        max(0.0, (time.time() if now is None else now) - float(since)) if since else 0.0)


def settled(session_id: str, item: dict | None) -> dict | None:
    """``item`` as it stands: a stage whose turn died with an earlier process is stopped here."""
    if item is None or item.get("status") not in ("planning", *WORKING):
        return item
    if not item.get("execution_id"):
        # The message that begins the turn is on its way, or it was never sent.
        waits = time.time() - float(item.get("updated_at") or 0) < START_SECONDS
        return item if waits else stop(session_id, item["id"], "not_started", None)
    from openprogram.runtime.execution import default_store

    execution = default_store().get_execution(item["execution_id"])
    if execution is not None and runs(execution):
        return item
    status = getattr(execution.status, "value", str(execution.status)) if execution is not None else ""
    return stop(session_id, item["id"], reason_of(status, item), item["execution_id"])


def runs(execution: Any) -> bool:
    """Whether a turn is running, or waits to go on. One whose process was ended from outside stays
    unfinished in the store until a Worker starts: it does not run."""
    from openprogram.runtime.execution.model import TERMINAL_EXECUTION_STATUSES, ExecutionStatus
    from openprogram.runtime.execution.process_owner import process_owner_may_be_alive

    if execution.status in TERMINAL_EXECUTION_STATUSES:
        return False
    owned = isinstance(execution.owner_lease.get("process_owner"), dict)
    return execution.status is ExecutionStatus.PAUSED or not owned or process_owner_may_be_alive(execution.owner_lease)


def reason_of(status: str, item: dict) -> str:
    """Why a research stopped, by how its turn ended."""
    if status == "completed":
        return "no_plan" if item.get("status") == "planning" else "no_report"
    if status == "cancelled":
        return "limit" if item.get("finish") not in ("", None, "person") else "person"
    return "failed" if status == "failed" else "restart"


def stop(session_id: str, research_id: str, reason: str, execution_id: str | None) -> dict | None:
    """The turn ``execution_id`` ended without what its stage was for."""
    def change(item: dict) -> bool | None:
        if item.get("status") not in ("planning", *WORKING) or item.get("execution_id") != execution_id:
            return False
        if item.get("active_since"):
            # Nothing says when the turn died: the last change of the record is the latest known moment.
            item["spent"]["seconds"] = seconds(item, max(float(item["active_since"]), float(item.get("updated_at") or 0)))
        item.update(stage=item["status"], status="stopped", reason=reason, active_since=None, activity=None)
        return None

    return update(session_id, research_id, change)


def summary(item: dict) -> dict:
    """What a strip or a list shows: everything but the sources and the searches, of which the last are named."""
    left_out = ("sources", "searches", "executions", "message")
    sources = item.get("sources") or []
    return {**{key: value for key, value in item.items() if key not in left_out},
            "source_count": len(sources), "seconds": seconds(item),
            "last_sources": [{key: source.get(key) for key in ("n", "title", "address", "kind")} for source in sources[-5:]],
            "last_searches": [search.get("query") for search in (item.get("searches") or [])[-5:]]}


# ── telling the clients ───────────────────────────────────────────────────

def on_change(listener: Callable[[str, dict], None]) -> None:
    """Call ``listener(session_id, item)`` after every change."""
    if listener not in _listeners:
        _listeners.append(listener)


def tell(session_id: str, item: dict) -> None:
    for listener in list(_listeners):
        try:
            listener(session_id, item)
        except Exception:  # the change itself is stored
            _log.warning("research change of %s not announced", session_id, exc_info=True)

