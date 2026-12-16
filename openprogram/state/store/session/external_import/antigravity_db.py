"""What Antigravity's conversation databases say: each step's model and each model call's tokens.

After yetone/magpie ``internal/sessions/antigravity_app.go``, ``calls_agy.go``
and ``agy.go`` (MIT License, Copyright (c) yetone). The Antigravity app and
its ``agy`` command keep each conversation as an SQLite database beside its
transcript, ``conversations/<conversation id>.db`` in their data folder,
written in WAL mode while they run. Its messages are encrypted at rest; the
figures read here are not::

    steps         idx, metadata BLOB, …: one row a step
    gen_metadata  idx, data BLOB, …: one row a generator (a model's call)

``steps.metadata`` is a protobuf message (``exa.cortex_pb.CortexStepMetadata``):

    1   the step's start (google.protobuf.Timestamp: 1 seconds, 2 nanos)
    9   the model call's usage, on a model's step: 2 input tokens less what was
        read from the cache, 3 output tokens, 4 written to the cache, 5 read
        from it, 11 the vendor's response id
    20  where the step sits: 3 the gen_metadata idx of its generator (absent
        for generator 0)

``gen_metadata.data``'s field 1 is the message asked of the model: its field
19 is the model's id (else 21, else 22), and its field 20 a list of ``{1 key,
2 value}`` whose ``last_step_index`` n says the generator answered step n+1.
A Google deployment's name (``gemini-3.8-flash-n``) counts as the model it
serves. Nothing else is read, and nothing is written.

What a conversation is called and where it was started are its row of
``conversation_summaries.db`` in the same data folder (``title``,
``preview``, ``workspace_uris``, ``last_modified_time``,
``parent_conversation_id``, ``agent_name``).
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, replace
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import unquote, urlparse


class Unreadable(ValueError):
    """A protobuf message that cannot be read."""


def _varint(b: bytes | memoryview, i: int) -> tuple[int, int]:
    if i < len(b):
        first = b[i]
        if first < 0x80:
            return first, i + 1
    value = shift = 0
    while True:
        if i >= len(b) or shift > 63:
            raise Unreadable("a varint runs past the message")
        byte = b[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, i
        shift += 7


def _iter_wanted(
    b: bytes | memoryview, wanted: frozenset[int],
) -> Iterator[tuple[int, int, Optional[memoryview]]]:
    """Yield only fields whose field number is in ``wanted``, skipping all other payloads without copying."""
    mv = b if isinstance(b, memoryview) else memoryview(b)
    n = len(mv)
    i = 0
    while i < n:
        tag, i = _varint(mv, i)
        num, kind = tag >> 3, tag & 7
        if num == 0:
            raise Unreadable("field number 0")
        if kind == 0:
            value, i = _varint(mv, i)
            if num in wanted:
                yield num, value, None
        elif kind == 1:
            if i + 8 > n:
                raise Unreadable("a fixed64 runs past the message")
            i += 8
        elif kind == 2:
            size, i = _varint(mv, i)
            if size > n - i:
                raise Unreadable("a field runs past the message")
            if num in wanted:
                yield num, 0, mv[i:i + size]
            i += size
        elif kind == 5:
            if i + 4 > n:
                raise Unreadable("a fixed32 runs past the message")
            i += 4
        else:
            raise Unreadable(f"wire type {kind}")


def fields(b: bytes) -> Iterator[tuple[int, int, Optional[bytes]]]:
    """A protobuf message's fields as ``(number, varint, bytes)``: a varint's value with
    bytes None, or a length-delimited field's bytes. Fixed-width fields are skipped; a
    message cut short raises :class:`Unreadable` where it breaks (magpie ``pbWalk``)."""
    i = 0
    while i < len(b):
        tag, i = _varint(b, i)
        num, kind = tag >> 3, tag & 7
        if num == 0:
            raise Unreadable("field number 0")
        if kind == 0:
            value, i = _varint(b, i)
            yield num, value, None
        elif kind == 1:
            if i + 8 > len(b):
                raise Unreadable("a fixed64 runs past the message")
            i += 8
        elif kind == 2:
            size, i = _varint(b, i)
            if size > len(b) - i:
                raise Unreadable("a field runs past the message")
            yield num, 0, b[i:i + size]
            i += size
        elif kind == 5:
            if i + 4 > len(b):
                raise Unreadable("a fixed32 runs past the message")
            i += 4
        else:
            raise Unreadable(f"wire type {kind}")


def _all(b: bytes) -> list[tuple[int, int, Optional[bytes]]]:
    """Every field read up to where the message breaks."""
    out = []
    try:
        for f in fields(b):
            out.append(f)
    except Unreadable:
        pass
    return out


_TIMESTAMP_FIELDS = frozenset({1, 2})
_GEN_OUTER_FIELDS = frozenset({1})
_GEN_INNER_ALL = frozenset({19, 20, 21, 22})
_GEN_INNER_MODEL = frozenset({19, 21, 22})
_GEN_INNER_STEP = frozenset({20})
_KV_FIELDS = frozenset({1, 2})
_STEP_GEN_OUTER = frozenset({20})
_STEP_GEN_INNER = frozenset({3})
_STEP_CALL_OUTER = frozenset({1, 9, 20})
_USAGE_FIELDS = frozenset({2, 3, 4, 5, 11})
_GIL_YIELD_INTERVAL = 16


def timestamp(b: bytes | memoryview) -> Optional[float]:
    """A google.protobuf.Timestamp in seconds, None when it has no seconds."""
    sec = nanos = 0
    try:
        for num, value, data in _iter_wanted(b, _TIMESTAMP_FIELDS):
            if data is None and num == 1:
                sec = value
            elif data is None and num == 2:
                nanos = value
    except Unreadable:
        pass
    if sec == 0 or sec > 1 << 40 or nanos >= 1_000_000_000:
        return None
    return sec + nanos / 1e9


def gemini_deployment(model: str) -> str:
    """The Gemini model a Google deployment's name stands for (magpie ``GeminiDeployment``):
    a ``gemini-*`` id with one letter after its last hyphen (``gemini-3.8-flash-n``,
    ``gemini-4-argon-d``) is that model; any other name is kept as written."""
    head, sep, tail = model.rpartition("-")
    if sep and len(tail) == 1 and "a" <= tail <= "z" and head.startswith("gemini-") and len(head) > len("gemini-"):
        return head
    return model


def _decode_last_step_index(entry: memoryview) -> Optional[int]:
    key = value = ""
    try:
        for k, _, d in _iter_wanted(entry, _KV_FIELDS):
            if d is not None and k == 1:
                key = bytes(d).decode("utf-8", "replace")
            elif d is not None and k == 2:
                value = bytes(d).decode("utf-8", "replace")
    except Unreadable:
        pass
    if key == "last_step_index":
        try:
            index = int(value.strip())
        except ValueError:
            return None
        if index >= 0:
            return index + 1
    return None


def _generator_info(b: bytes | memoryview) -> tuple[str, Optional[int]]:
    """Extract both generator model and ``last_step_index + 1`` in one zero-copy pass."""
    named: dict[int, str] = {}
    step: Optional[int] = None
    try:
        for num, _, data in _iter_wanted(b, _GEN_OUTER_FIELDS):
            if num != 1 or data is None:
                continue
            try:
                for n, _, d in _iter_wanted(data, _GEN_INNER_ALL):
                    if d is None:
                        continue
                    if n in _GEN_INNER_MODEL:
                        named[n] = bytes(d).decode("utf-8", "replace").strip()
                    elif n == 20:
                        parsed = _decode_last_step_index(d)
                        if parsed is not None:
                            step = parsed
            except Unreadable:
                pass
    except Unreadable:
        pass
    model = ""
    for n in (19, 21, 22):
        candidate = named.get(n) or ""
        if candidate and len(candidate) <= 200:
            model = gemini_deployment(candidate)
            break
    return model, step


def generator_model(b: bytes | memoryview) -> str:
    """The model a generator's message names: its field 1.19, else 21, else 22."""
    named: dict[int, str] = {}
    try:
        for num, _, data in _iter_wanted(b, _GEN_OUTER_FIELDS):
            if num != 1 or data is None:
                continue
            try:
                for n, _, d in _iter_wanted(data, _GEN_INNER_MODEL):
                    if d is not None:
                        named[n] = bytes(d).decode("utf-8", "replace").strip()
            except Unreadable:
                pass
    except Unreadable:
        pass
    for n in (19, 21, 22):
        model = named.get(n) or ""
        if model and len(model) <= 200:
            return gemini_deployment(model)
    return ""


def generator_step(b: bytes | memoryview) -> Optional[int]:
    """The step a generator answered: its ``last_step_index`` n, in field 1.20, is step n+1."""
    step = None
    try:
        for num, _, data in _iter_wanted(b, _GEN_OUTER_FIELDS):
            if num != 1 or data is None:
                continue
            try:
                for n, _, entry in _iter_wanted(data, _GEN_INNER_STEP):
                    if n == 20 and entry is not None:
                        parsed = _decode_last_step_index(entry)
                        if parsed is not None:
                            step = parsed
            except Unreadable:
                pass
    except Unreadable:
        pass
    return step


def _generator_of(b: bytes | memoryview) -> Optional[int]:
    """The generator a step's metadata places it at (field 20.3, 0 when left out); None
    when the metadata cannot be read."""
    gen = 0
    try:
        for num, _, data in _iter_wanted(b, _STEP_GEN_OUTER):
            if num == 20 and data is not None:
                try:
                    for n, value, d in _iter_wanted(data, _STEP_GEN_INNER):
                        if n == 3 and d is None:
                            gen = value
                except Unreadable:
                    pass
    except Unreadable:
        return None
    return gen


def _connect(path: Path) -> Optional[sqlite3.Connection]:
    if not Path(path).is_file():
        return None
    try:
        return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
    except (sqlite3.Error, ValueError):
        return None


_STEP_MODELS_CACHE_MAX = 256
_APP_CALLS_CACHE_MAX = 256
_SUMMARIES_CACHE_MAX = 32
_cache_lock = threading.Lock()
_step_models_cache: OrderedDict[tuple[str, int, int, int, int, int, int], dict[int, str]] = OrderedDict()
_app_calls_cache: OrderedDict[tuple[str, int, int, int, int, int, int], tuple[Call, ...]] = OrderedDict()
_summaries_cache: OrderedDict[tuple[str, int, int, int, int, int, int], dict[str, dict[str, Any]]] = OrderedDict()
_archived_cache: OrderedDict[tuple[str, int, int, int, int, int, int], set[str]] = OrderedDict()


def clear_caches() -> None:
    """Drop cached SQLite snapshots (used for test isolation)."""
    with _cache_lock:
        _step_models_cache.clear()
        _app_calls_cache.clear()
        _summaries_cache.clear()
        _archived_cache.clear()


def _db_stat_key(path: Path) -> Optional[tuple[str, int, int, int, int, int, int]]:
    try:
        resolved = path.resolve()
        st = resolved.stat()
    except OSError:
        return None
    wal = resolved.with_name(resolved.name + "-wal")
    try:
        wst = wal.stat()
        wal_mtime, wal_size = wst.st_mtime_ns, wst.st_size
    except OSError:
        wal_mtime, wal_size = 0, 0
    return (str(resolved), st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size, wal_mtime, wal_size)


def _lru_get(cache: OrderedDict, key: Optional[tuple]):
    if key is None:
        return None
    with _cache_lock:
        hit = cache.get(key)
        if hit is not None:
            cache.move_to_end(key)
        return hit


def _lru_put(cache: OrderedDict, key: Optional[tuple], value: Any, max_entries: int) -> None:
    if key is None:
        return
    with _cache_lock:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_entries:
            cache.popitem(last=False)


def step_models(path: Path) -> dict[int, str]:
    """The model of each step of a conversation's database, by the step's index; {} when
    it cannot be read (magpie ``agyStepModels``). A step's row names its generator; a
    generator's ``last_step_index`` names the step it answered, for a step with no row."""
    key = _db_stat_key(path)
    hit = _lru_get(_step_models_cache, key)
    if hit is not None:
        return dict(hit)
    con = _connect(path)
    if con is None:
        return {}
    out: dict[int, str] = {}
    ok = False
    try:
        gens: dict[int, str] = {}
        for row_idx, (idx, data) in enumerate(con.execute("SELECT idx, data FROM gen_metadata WHERE data IS NOT NULL"), 1):
            model, step = _generator_info(memoryview(data))
            if model:
                gens[int(idx)] = model
                if step is not None:
                    out[step] = model
            if row_idx % _GIL_YIELD_INTERVAL == 0:
                time.sleep(0)
        for row_idx, (idx, meta) in enumerate(con.execute("SELECT idx, metadata FROM steps WHERE metadata IS NOT NULL"), 1):
            gen = _generator_of(memoryview(meta))
            if gen is not None and gen in gens:
                out[int(idx)] = gens[gen]
            if row_idx % _GIL_YIELD_INTERVAL == 0:
                time.sleep(0)
        ok = True
    except sqlite3.Error:
        return out
    finally:
        con.close()
    if ok:
        _lru_put(_step_models_cache, key, dict(out), _STEP_MODELS_CACHE_MAX)
    return out


@dataclass
class Call:
    """One model call of the app's conversation."""
    step: int
    at: float
    model: str
    input: int = 0
    output: int = 0
    cache_write: int = 0
    cache_read: int = 0
    response: str = ""


def step_call(b: bytes | memoryview) -> Optional[tuple[Call, int]]:
    """A step's model call and its generator, when the step is a model's call with tokens
    and a time (magpie ``agAppStep``)."""
    at = None
    usage = None
    gen = 0
    try:
        for num, _, data in _iter_wanted(b, _STEP_CALL_OUTER):
            if num == 1 and data is not None:
                at = timestamp(data)
            elif num == 9:
                usage = data
            elif num == 20 and data is not None:
                try:
                    for n, value, d in _iter_wanted(data, _STEP_GEN_INNER):
                        if n == 3 and d is None:
                            gen = value
                except Unreadable:
                    pass
        if usage is None or at is None:
            return None
        call = Call(step=0, at=at, model="")
        for num, value, data in _iter_wanted(usage, _USAGE_FIELDS):
            if data is None:
                if num == 2:
                    call.input = value
                elif num == 3:
                    call.output = value
                elif num == 4:
                    call.cache_write = value
                elif num == 5:
                    call.cache_read = value
            elif num == 11:
                call.response = bytes(data).decode("utf-8", "replace")
    except Unreadable:
        return None
    if not (call.input or call.output or call.cache_write or call.cache_read):
        return None
    return call, gen


def app_calls(path: Path) -> Optional[list[Call]]:
    """A conversation's model calls in step order, read in one snapshot; None when the
    database cannot be read (magpie ``antigravityRead``). Two steps of one response id are
    that response's one call, at its later step."""
    key = _db_stat_key(path)
    hit = _lru_get(_app_calls_cache, key)
    if hit is not None:
        return [replace(c) for c in hit]
    con = _connect(path)
    if con is None:
        return None
    try:
        con.execute("BEGIN")
        models: dict[int, str] = {}
        try:
            for row_idx, (idx, data) in enumerate(con.execute("SELECT idx, data FROM gen_metadata WHERE data IS NOT NULL"), 1):
                model = generator_model(memoryview(data))
                if model:
                    models[int(idx)] = model
                if row_idx % _GIL_YIELD_INTERVAL == 0:
                    time.sleep(0)
        except sqlite3.Error:
            pass
        out: list[Call] = []
        by_response: dict[str, int] = {}
        for row_idx, (idx, meta) in enumerate(con.execute("SELECT idx, metadata FROM steps WHERE metadata IS NOT NULL ORDER BY idx"), 1):
            found = step_call(memoryview(meta))
            if row_idx % _GIL_YIELD_INTERVAL == 0:
                time.sleep(0)
            if found is None:
                continue
            call, gen = found
            call.step, call.model = int(idx), models.get(gen, "")
            if call.response and call.response in by_response:
                out[by_response[call.response]] = call
                continue
            if call.response:
                by_response[call.response] = len(out)
            out.append(call)
        _lru_put(_app_calls_cache, key, tuple(replace(c) for c in out), _APP_CALLS_CACHE_MAX)
        return out
    except sqlite3.Error:
        return None
    finally:
        con.close()


# -- conversation_summaries.db -------------------------------------------------

def folder(uri: str, windows: bool = sys.platform == "win32") -> str:
    """The local folder a workspace URI names (magpie ``agyFolder``): on Windows
    ``file:///C:/p`` and VS Code's ``file:///c%3A/p`` are ``C:\\p`` and
    ``file://server/share/p`` is ``\\\\server\\share\\p``; elsewhere the path of a URI
    on this computer. "" for a URI that names no local folder."""
    try:
        parsed = urlparse(str(uri))
    except ValueError:
        return ""
    path = unquote(parsed.path)
    if parsed.scheme != "file" or not path:
        return ""
    host = parsed.netloc
    if not windows:
        return path if host in ("", "localhost") else ""
    if host not in ("", "localhost"):
        return "\\\\" + host + path.replace("/", "\\")
    if len(path) >= 3 and path[0] == "/" and path[2] == ":":
        path = path[1].upper() + path[2:]
    return path.replace("/", "\\")


def first_folder(uris: Any) -> Optional[str]:
    """The first local folder of a row's ``workspace_uris`` (a JSON list)."""
    try:
        listed = json.loads(uris) if isinstance(uris, str) and uris else []
    except json.JSONDecodeError:
        return None
    for uri in listed if isinstance(listed, list) else []:
        found = folder(str(uri))
        if found:
            return found
    return None


def summaries(home: Path) -> dict[str, dict[str, Any]]:
    """Each row of the data folder's ``conversation_summaries.db`` by conversation id:
    ``title``, ``preview``, ``cwd``, ``modified`` (the text the row keeps), ``parent``
    and ``agent``. A database made before some columns existed is read without them."""
    db_path = Path(home) / "conversation_summaries.db"
    key = _db_stat_key(db_path)
    hit = _lru_get(_summaries_cache, key)
    if hit is not None:
        return {cid: dict(row) for cid, row in hit.items()}
    con = _connect(db_path)
    if con is None:
        return {}
    try:
        have = {row[1] for row in con.execute("PRAGMA table_info(conversation_summaries)")}
        cols = [c if c in have else "''" for c in ("title", "preview", "workspace_uris", "last_modified_time",
                                                  "parent_conversation_id", "agent_name")]
        rows = con.execute(f"SELECT conversation_id, {', '.join(cols)} FROM conversation_summaries").fetchall()
    except sqlite3.Error:
        return {}
    finally:
        con.close()
    found = {}
    for row_idx, (cid, title, preview, uris, modified, parent, agent) in enumerate(rows, 1):
        if row_idx % 64 == 0:
            time.sleep(0)
        if not cid:
            continue
        found[str(cid)] = {"title": str(title or ""), "preview": str(preview or ""), "cwd": first_folder(uris),
                           "modified": modified, "parent": str(parent or ""), "agent": str(agent or "")}
    _lru_put(_summaries_cache, key, {cid: dict(row) for cid, row in found.items()}, _SUMMARIES_CACHE_MAX)
    return found


def archived_ids(home: Path) -> set[str]:
    """The conversations the person archived in Antigravity (``conversations_fts.archived = 1``)."""
    db_path = Path(home) / "conversation_summaries.db"
    key = _db_stat_key(db_path)
    hit = _lru_get(_archived_cache, key)
    if hit is not None:
        return set(hit)
    con = _connect(db_path)
    if con is None:
        return set()
    try:
        have = {row[1] for row in con.execute("PRAGMA table_info(conversations_fts)")}
        if not {"conversation_id", "archived"} <= have:
            _lru_put(_archived_cache, key, set(), _SUMMARIES_CACHE_MAX)
            return set()
        rows = con.execute("SELECT DISTINCT conversation_id FROM conversations_fts WHERE archived = 1").fetchall()
        found = {str(row[0]) for row in rows if row[0]}
        _lru_put(_archived_cache, key, set(found), _SUMMARIES_CACHE_MAX)
        return found
    except sqlite3.Error:
        return set()
    finally:
        con.close()


def root(cid: str, rows: dict[str, dict[str, Any]], here: Any) -> str:
    """The conversation at the top of ``cid``'s chain of parents among ``here`` (itself
    when it has none there); a chain that comes round is its own top (magpie ``agyFold``)."""
    top = cid
    for _ in range(64):
        up = (rows.get(top) or {}).get("parent") or ""
        if not up or up not in here:
            return top
        if up == cid:
            return cid
        top = up
    return cid


# -- skills a prompt called up -------------------------------------------------

#: The notes agy adds after a prompt for a skill it puts in the prompt whole: typed as
#: ``/<name>`` at its start, or mentioned. A third note ("The user requested you read and
#: use the "<name>" skill") gives the path only, and the model's read of it is the use.
SKILL_NOTES = ("<SKILL>The user has explicitly invoked the (", "<SKILL>The user mentioned the (")


def asked_skills(content: str) -> list[str]:
    """The skills a prompt called up by itself: those agy added a note for after what the
    person typed, once each (magpie ``agyAskedSkills``). The person's own words, in
    ``<USER_REQUEST>``, call none up."""
    text = str(content or "")
    if "</USER_REQUEST>" in text:
        text = text.split("</USER_REQUEST>", 1)[1]
    if "<SKILL>" not in text:
        return []
    out: list[str] = []
    for note in SKILL_NOTES:
        rest = text
        while note in rest:
            after = rest.split(note, 1)[1]
            if ") skill." not in after:
                break
            name, rest = after.split(") skill.", 1)
            name = name.strip()
            if name and "\n" not in name and name not in out:
                out.append(name)
    return out
