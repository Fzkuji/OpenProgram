"""The viewer's comments on an artifact's page, and sending one to the agent.

After yetone/magpie ``internal/artifact/comments.go`` (``StartThread``,
``Reply``, ``Resolve``, ``DeleteThread``, ``DeleteComment``, ``SetRun``,
``CheckCommentText``, ``CheckAnchor``, ``CommentsStamp``, ``MaxThreads``,
``MaxReplies``) and ``internal/gateway/artifacts_send.go``
(``commentAgent``, ``sendThread``, ``stopThread``, ``sendQueue``,
``sendOne``, ``sendPrompt``, ``publisherSession``, ``sendAgent``,
``opencodeText``, ``runError``) (MIT License, Copyright (c) yetone).

A page that declares ``comments`` is framed in the viewer's shell, which
pins threads to its elements; they are kept in ``<artifact>/comments.json``.
A thread the viewer sends goes to the agent that published the page: the
Claude Code, Codex, OpenCode or Pi installed here, run once in the folder
it published from and, for Claude Code and Codex, in the session that
published it when its transcript names the artifact. One run at a time
for each artifact, each for at most 20 minutes; what it says is posted as
a reply, and the version it published is noted on the thread.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE, replace_file

from . import store

_log = logging.getLogger(__name__)

MAX_TEXT = 4096
MAX_THREADS = 500
MAX_REPLIES = 200
MAX_LABEL, MAX_DETAIL, MAX_QUOTE, MAX_ANCHOR = 128, 512, 512, 1024
#: The agents a comment can be sent to, and their names (magpie ``sendAgents``).
AGENTS = ("claude", "codex", "opencode", "pi")
AGENT_NAMES = {"claude": "Claude Code", "codex": "Codex", "opencode": "OpenCode", "pi": "Pi"}
#: How long one run may take (magpie ``sendFor``).
RUN_FOR = 20 * 60


class CommentError(Exception):
    """A comments call refused: ``code`` is the page's error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _rid() -> str:
    return store.new_id()[:16]


def check_text(text: Any) -> str:
    """A comment's text (magpie ``CheckCommentText``)."""
    if not isinstance(text, str) or not text.strip():
        raise CommentError("invalid", "a comment has text")
    size = len(text.encode("utf-8", "surrogatepass"))
    if size > MAX_TEXT:
        raise CommentError("invalid", f"a comment is at most {MAX_TEXT} bytes as UTF-8; this one is {size}")
    if any(ch not in "\n\t" and unicodedata.category(ch) == "Cc" for ch in text):
        raise CommentError("invalid", "a comment has no control characters but newlines and tabs")
    return text


def _plain_line(text: Any, most: int) -> str:
    """One line, control characters as spaces, cut to ``most`` bytes (magpie ``plainLine``)."""
    flat = "".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in str(text or "")).strip()
    while len(flat.encode()) > most:
        flat = flat[:-1]
    return flat


def check_anchor(anchor: Any) -> Optional[dict[str, Any]]:
    """Where a thread is pinned (magpie ``CheckAnchor``): ``{path, x, y, name}``."""
    if anchor is None:
        return None
    if not isinstance(anchor, dict):
        raise CommentError("invalid", "an anchor is {path, x, y}")
    path, name = str(anchor.get("path") or ""), str(anchor.get("name") or "")
    if not path and not name:
        raise CommentError("invalid", "an anchor has the path anchorFor gave")
    if len(path.encode()) > MAX_ANCHOR or len(name.encode()) > 256:
        raise CommentError("invalid", f"an anchor's path is at most {MAX_ANCHOR} bytes, its name 256")
    if any(unicodedata.category(ch) == "Cc" or ch in "​﻿" for ch in path + name):
        raise CommentError("invalid", "an anchor has no control or invisible characters")
    out: dict[str, Any] = {}
    if path:
        out["path"] = path
    for key in ("x", "y"):
        value = anchor.get(key, 0)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
            raise CommentError("invalid", "an anchor's x and y are numbers")
        out[key] = min(max(float(value), 0.0), 1.0)
    if name:
        out["name"] = name
    return out


# The threads

def _path(ident: str) -> Path:
    if not store.valid_id(ident):
        raise store.NotFound(f"{ident!r} isn't an artifact's id")
    return store.root() / ident / "comments.json"


def threads(ident: str) -> list[dict[str, Any]]:
    """Artifact ``ident``'s threads, oldest first."""
    store.get(ident)
    try:
        raw = json.loads(_path(ident).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    found = raw.get("threads") if isinstance(raw, dict) else None
    return [t for t in found if isinstance(t, dict)] if isinstance(found, list) else []


def stamp(ident: str) -> str:
    """When the threads last changed (magpie ``CommentsStamp``)."""
    try:
        info = _path(ident).stat()
    except (OSError, store.NotFound):
        return ""
    return f"{info.st_mtime_ns}-{info.st_size}"


def _change(ident: str, change) -> Any:
    with store._lock:
        found = threads(ident)
        result = change(found)
        tmp = _path(ident).with_name(".comments.json.tmp")
        tmp.write_text(json.dumps({"threads": found}, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        replace_file(tmp, _path(ident))
    store.tell(ident, {"comments": True})
    return result


def _at(found: list[dict[str, Any]], tid: str) -> dict[str, Any]:
    for t in found:
        if t.get("id") == tid:
            return t
    raise CommentError("not_found", "no such thread")


def thread(ident: str, tid: str) -> dict[str, Any]:
    return _at(threads(ident), tid)


def start(ident: str, *, anchor: Any, label: Any, detail: Any, quote: Any, version: int, author: str, text: Any,
          agent: str = "", sent: bool = False) -> dict[str, Any]:
    """A new thread with its first comment (magpie ``StartThread``)."""
    text = check_text(text)
    pinned = check_anchor(anchor)
    now = _now()
    new = {"id": "t_" + _rid(), "version": version, "author": author, "created": now,
           "comments": [{"id": "c_" + _rid(), "author": author, "text": text, "at": now}]}
    if pinned:
        new["anchor"] = pinned
    for key, value, most in (("label", label, MAX_LABEL), ("detail", detail, MAX_DETAIL), ("quote", quote, MAX_QUOTE)):
        if _plain_line(value, most):
            new[key] = _plain_line(value, most)
    if agent:
        new["comments"][0]["agent"] = agent
    if sent:
        new["comments"][0]["sent"] = True

    def add(found: list[dict[str, Any]]) -> None:
        if len(found) >= MAX_THREADS:
            raise CommentError("upstream_error", f"an artifact keeps at most {MAX_THREADS} threads; resolve or delete "
                                                 "some")
        found.append(new)
    _change(ident, add)
    return new


def reply(ident: str, tid: str, author: str, text: Any, *, agent: str = "", sent: bool = False) -> dict[str, Any]:
    """A comment added to thread ``tid``; a person's reopens it (magpie ``Reply``)."""
    text = check_text(text)
    new = {"id": "c_" + _rid(), "author": author, "text": text, "at": _now()}
    if agent:
        new["agent"] = agent
    if sent:
        new["sent"] = True

    def add(found: list[dict[str, Any]]) -> None:
        t = _at(found, tid)
        if len(t.get("comments") or []) >= MAX_REPLIES:
            raise CommentError("upstream_error", f"a thread keeps at most {MAX_REPLIES} comments")
        t.setdefault("comments", []).append(new)
        if not agent and t.get("resolved"):
            t.pop("resolved", None)
    _change(ident, add)
    return new


def resolve(ident: str, tid: str, resolved: bool) -> None:
    def mark(found: list[dict[str, Any]]) -> None:
        t = _at(found, tid)
        if resolved:
            t["resolved"] = True
        else:
            t.pop("resolved", None)
    _change(ident, mark)


def delete_thread(ident: str, tid: str) -> None:
    def drop(found: list[dict[str, Any]]) -> None:
        found.remove(_at(found, tid))
    _change(ident, drop)


def delete_comment(ident: str, tid: str, cid: str) -> None:
    def drop(found: list[dict[str, Any]]) -> None:
        t = _at(found, tid)
        kept = [c for c in t.get("comments") or [] if c.get("id") != cid]
        if len(kept) == len(t.get("comments") or []):
            raise CommentError("not_found", "no such comment")
        if kept:
            t["comments"] = kept
        else:
            found.remove(t)
    _change(ident, drop)


def set_run(ident: str, tid: str, run: Optional[dict[str, Any]]) -> None:
    """What the agent is doing with thread ``tid`` (magpie ``SetRun``)."""
    def mark(found: list[dict[str, Any]]) -> None:
        t = _at(found, tid)
        if run is None:
            t.pop("run", None)
        else:
            t["run"] = run
    _change(ident, mark)


# Sending a thread to the agent (magpie artifacts_send.go)

def _find(agent: str) -> str:
    from ..agents.base import find_tool
    return find_tool(agent)


def publisher(a: store.Artifact) -> Optional[store.Version]:
    """The newest version an agent published, not the page itself."""
    for v in reversed(a.versions):
        if v.agent and v.agent != store.PAGE_AGENT:
            return v
    return None


def agent_of(name: str) -> str:
    """Which of :data:`AGENTS` a version's agent is (magpie ``sendAgentOf``)."""
    low = (name or "").strip().lower()
    if low in AGENT_NAMES:
        return low
    for prefix, agent in (("claude", "claude"), ("codex", "codex"), ("opencode", "opencode"), ("pi-", "pi"),
                          ("pi/", "pi")):
        if low.startswith(prefix):
            return agent
    return ""


def agent_for(a: store.Artifact) -> str:
    """The agent a comment on ``a`` goes to: its publisher's when installed,
    else the first installed (magpie ``sendAgentFor``)."""
    v = publisher(a)
    if v is not None:
        agent = agent_of(v.agent)
        if agent and _find(agent):
            return agent
    return next((agent for agent in AGENTS if _find(agent)), "")


def comment_agent(a: store.Artifact) -> dict[str, Any]:
    """``{id, name, can}`` for the shell (magpie ``commentAgent``)."""
    agent = agent_for(a)
    if not agent:
        return {"can": "no_session"}
    return {"id": agent, "name": AGENT_NAMES[agent], "can": "available"}


_sends_lock = threading.Lock()
_busy: set[str] = set()
_queue: dict[str, list[str]] = {}
_running: dict[str, "subprocess.Popen[bytes] | None"] = {}
_cancelled: set[str] = set()


def send(a: store.Artifact, tid: str) -> None:
    """Queues thread ``tid`` for the agent (magpie ``sendThread``)."""
    agent = agent_for(a)
    if not agent:
        raise CommentError("claude_unavailable", "no agent can take it on this computer")
    key = a.id + "\x00" + tid
    with _sends_lock:
        if tid in _queue.get(a.id, []) or key in _running:
            return
        _queue.setdefault(a.id, []).append(tid)
        first = a.id not in _busy
        if first:
            _busy.add(a.id)
    set_run(a.id, tid, {"agent": agent, "state": "working" if first else "waiting", "at": _now()})
    if first:
        threading.Thread(target=_drain, args=(a.id,), name=f"artifact-send-{a.id[:8]}", daemon=True).start()


def stop(ident: str, tid: str) -> None:
    """Takes thread ``tid`` off the queue, or stops its run (magpie ``stopThread``)."""
    key = ident + "\x00" + tid
    with _sends_lock:
        waiting = _queue.get(ident, [])
        if tid in waiting:
            waiting.remove(tid)
            queued = True
        else:
            queued = False
            proc = _running.get(key)
            if key in _running:
                _cancelled.add(key)
    if queued:
        set_run(ident, tid, None)
    elif key in _cancelled and proc is not None:
        _kill(proc)


def _kill(proc: "subprocess.Popen[bytes]") -> None:
    """Ends the run and what it started (its process tree, on Windows too)."""
    from openprogram.host._platform.processes import kill_process_tree
    try:
        if not kill_process_tree(proc.pid):
            proc.kill()
    except Exception:  # noqa: BLE001 - it ended on its own
        _log.debug("stopping a comment's run", exc_info=True)


def _drain(ident: str) -> None:
    while True:
        with _sends_lock:
            waiting = _queue.get(ident) or []
            if not waiting:
                _queue.pop(ident, None)
                _busy.discard(ident)
                return
            tid = waiting.pop(0)
            key = ident + "\x00" + tid
            _running[key] = None
        try:
            _one(ident, tid, key)
        except Exception:  # noqa: BLE001 - one run's failure stops no other
            _log.exception("sending comment %s of artifact %s", tid, ident)
        finally:
            with _sends_lock:
                _running.pop(key, None)
                _cancelled.discard(key)


def _one(ident: str, tid: str, key: str) -> None:
    """One thread's run (magpie ``sendOne``)."""
    try:
        a = store.get(ident)
        t = thread(ident, tid)
    except (store.NotFound, CommentError):
        return
    agent = agent_for(a)
    set_run(ident, tid, {"agent": agent, "state": "working", "at": _now()})
    before = a.latest().n
    answer, error = "", ""
    try:
        answer = run_agent(a, t, agent, key)
    except Exception as exc:  # noqa: BLE001 - the agent's failure is the thread's
        error = " ".join(str(exc).split())[:300]
    with _sends_lock:
        cancelled = key in _cancelled
    if cancelled:
        set_run(ident, tid, None)
        return
    try:
        after = store.get(ident).latest().n
    except store.NotFound:
        return
    run: dict[str, Any] = {"agent": agent, "state": "failed" if error else "done", "at": _now()}
    if error:
        run["error"] = error
    if after > before:
        run["version"] = after
    answer = answer.strip()
    if answer:
        if len(answer.encode()) > MAX_TEXT:
            answer = answer.encode()[:MAX_TEXT - 3].decode("utf-8", "ignore") + "…"
        try:
            reply(ident, tid, "agent:" + agent, answer, agent=agent)
        except CommentError:
            pass
    try:
        set_run(ident, tid, run)
    except CommentError:
        pass


def prompt_of(a: store.Artifact, t: dict[str, Any]) -> str:
    """What the agent is asked (magpie ``sendPrompt``)."""
    out = f"A comment on the page {json.dumps(a.title, ensure_ascii=False)} (artifact {a.id}, version {t.get('version')})"
    anchor, label = t.get("anchor") or None, t.get("label") or ""
    where = (anchor or {}).get("path", "") + (anchor or {}).get("name", "") if anchor else ""
    if label and anchor:
        out += f", at {json.dumps(label, ensure_ascii=False)} (element {json.dumps(where, ensure_ascii=False)})"
    elif anchor:
        out += f", at element {json.dumps(where, ensure_ascii=False)}"
    elif label:
        out += f", at {json.dumps(label, ensure_ascii=False)}"
    out += ":\n"
    if t.get("quote"):
        out += f"\nSelected text there: {json.dumps(t['quote'], ensure_ascii=False)}\n"
    if t.get("detail"):
        out += f"About the spot: {json.dumps(t['detail'], ensure_ascii=False)}\n"
    comments = t.get("comments") or []
    if len(comments) > 1:
        out += "\nThe thread so far:\n"
        for c in comments[:-1]:
            out += f"- {'You' if c.get('agent') else 'Person'}: {c.get('text')}\n"
        out += "\nThe latest comment:\n"
    out += "\n" + str(comments[-1].get("text") if comments else "") + "\n\n"
    out += (f"Change the page as the comment asks, and publish it again as the same artifact (id {a.id}): read its "
            "current version first. If the comment only asks a question, answer it and publish nothing. End with one "
            "or two plain sentences saying what you did; they are posted in reply to the comment.")
    return out


def _names(path: Path, ident: str) -> bool:
    """Whether the transcript at ``path`` names artifact ``ident`` (magpie ``fileNames``)."""
    try:
        with path.open("rb") as f:
            tail = b""
            want = ident.encode()
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    return False
                if want in tail + chunk:
                    return True
                tail = chunk[-len(want):]
    except OSError:
        return False


def publisher_session(a: store.Artifact, agent: str) -> tuple[str, str]:
    """The session that published ``a`` and its folder, ``("", "")`` for none
    found (magpie ``publisherSession``): a transcript of ``agent``'s written
    around the version's time that names the artifact."""
    v = publisher(a)
    if v is None or agent_of(v.agent) != agent or agent not in ("claude", "codex"):
        return "", ""
    if agent == "claude":
        from openprogram.state.store.session.external_import import claude_code as source
    else:
        from openprogram.state.store.session.external_import import codex as source  # type: ignore[no-redef]
    try:
        paths = list(source.discover())
    except Exception:  # noqa: BLE001 - no transcripts: none found
        return "", ""
    near = []
    for path in paths:
        try:
            info = path.stat()
        except OSError:
            continue
        if info.st_mtime >= v.at - 60:
            near.append((info.st_mtime, path))
    for _, path in sorted(near, reverse=True):
        if _names(path, a.id):
            sid = path.stem
            if agent == "codex":
                found = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", sid)
                sid = found.group(1) if found else ""
            return sid, v.cwd
    return "", ""


#: What Claude Code may use without asking, on a comment's run (magpie ``sendTools``).
CLAUDE_TOOLS = ("mcp__openprogram-artifacts", "mcp__openprogram-hub", "Read", "Glob", "Grep", "Edit", "Write")


def _run(argv: list[str], folder: str, stdin: str, key: str) -> tuple[str, str, int]:
    from openprogram.host._platform.process_ownership import process_tree_popen_kwargs
    from openprogram.host._platform.terminal import executable_cmd
    from ..agents.base import tool_env
    env = tool_env()
    try:
        # the page's author wrote part of the prompt: no cmd.exe may read it
        # as a command, and its line breaks have to arrive
        started = executable_cmd(argv, env)
    except ValueError:
        raise RuntimeError(f"Windows cannot pass a comment to the batch file {argv[0]}: install the agent with npm, "
                           "or its own .exe") from None
    proc = subprocess.Popen(started, cwd=folder, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, **process_tree_popen_kwargs())
    with _sends_lock:
        _running[key] = proc
        cancelled = key in _cancelled
    if cancelled:
        _kill(proc)
    try:
        out, err = proc.communicate(stdin.encode("utf-8"), timeout=RUN_FOR)
    except subprocess.TimeoutExpired:
        _kill(proc)
        out, err = proc.communicate()
        raise RuntimeError(f"it took longer than {RUN_FOR // 60} minutes") from None
    return out.decode("utf-8", "replace"), err.decode("utf-8", "replace"), proc.returncode


def _failure(code: int, err: str, out: str) -> RuntimeError:
    """What a run that said nothing failed with (magpie ``runError``)."""
    tail = (err.strip() or out.strip())[-400:]
    if tail:
        return RuntimeError(tail)
    return RuntimeError(f"it ended with {code}" if code else "the agent said nothing")


def opencode_text(out: str) -> str:
    """OpenCode's answer in its JSON lines: the text after its last tool use."""
    said: list[str] = []
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        if event.get("type") == "text" or part.get("type") == "text" and part.get("text"):
            said.append(str(part.get("text") or ""))
        elif event.get("type") == "tool_use" or part.get("type") == "tool":
            said = []
    return "\n".join(said).strip()


def _folder_files_out(folder: str, agent: str) -> list[str]:
    """The arguments that leave out the files of ``folder`` that the person has not agreed to
    (``state.store.project.folder_trust``). ``RuntimeError`` says which ones keep the agent from starting."""
    from openprogram.state.store.project import folder_trust
    provider = {"claude": "claude-code"}.get(agent, agent) + "-harness"
    if why := folder_trust.refused_elsewhere(folder, provider, AGENT_NAMES.get(agent, agent)):
        raise RuntimeError(why["message"])
    if agent not in ("claude", "codex") or not folder_trust.asked_about(folder):
        return []
    found = folder_trust.review(folder, provider)
    waiting = found.for_engine()
    if agent == "codex":
        return ["-c", "project_doc_max_bytes=0"] if any(item.kind == "instructions" for item in waiting) else []
    # The servers of the folder's ``.mcp.json`` do not start without its settings; the person's own do, and
    # publishing the page needs one of them.
    more = folder_trust.claude_code_settings(found)
    return [*(["--setting-sources", "user"] if waiting else []), *(["--settings", json.dumps(more)] if more else [])]


def run_agent(a: store.Artifact, t: dict[str, Any], agent: str, key: str) -> str:
    """Runs ``agent`` on the thread and answers what it said (magpie ``sendAgent``)."""
    exe = _find(agent)
    if not exe:
        raise RuntimeError(f"{AGENT_NAMES.get(agent, agent)} isn't installed")
    sid, folder = publisher_session(a, agent)
    if not folder:
        v = publisher(a)
        folder = v.cwd if v is not None else ""
    if not folder or not os.path.isdir(folder):
        folder = str(store.root() / ".runs" / a.id)
        os.makedirs(folder, mode=PRIVATE_DIRECTORY_MODE, exist_ok=True)
    kept_out = _folder_files_out(folder, agent)
    prompt = prompt_of(a, t)
    if agent == "claude":
        argv = [exe, "-p", "--output-format", "json", "--permission-mode", "acceptEdits", "--allowedTools",
                ",".join(CLAUDE_TOOLS)] + kept_out + (["--resume", sid] if sid else [])
        out, err, code = _run(argv, folder, prompt, key)
        line = next((x for x in reversed(out.strip().splitlines()) if x.strip().startswith("{")), "")
        try:
            result = json.loads(line)
        except ValueError:
            raise _failure(code, err, out) from None
        if result.get("is_error"):
            raise RuntimeError(str(result.get("result") or "Claude Code failed"))
        return str(result.get("result") or "")
    if agent == "codex":
        fd, last = tempfile.mkstemp(prefix="openprogram-send-", suffix=".txt")
        os.close(fd)
        try:
            argv = [exe, "exec"] + (["resume", sid] if sid else []) + [
                *kept_out, "--skip-git-repo-check", "-c", 'sandbox_mode="workspace-write"', "-o", last, "-"]
            out, err, code = _run(argv, folder, prompt, key)
            said = Path(last).read_text(encoding="utf-8", errors="replace").strip()
        finally:
            Path(last).unlink(missing_ok=True)
        if not said:
            raise _failure(code, err, out)
        return said
    if agent == "opencode":
        out, err, code = _run([exe, "run", "--format", "json", prompt], folder, "", key)
        said = opencode_text(out)
        if not said:
            raise _failure(code, err, out)
        return said
    if agent == "pi":
        out, err, code = _run([exe, "-p", prompt], folder, "", key)
        if code or not out.strip():
            raise _failure(code, err, out)
        return out
    raise RuntimeError(f"{agent} can't take a comment")


__all__ = ["AGENTS", "AGENT_NAMES", "CLAUDE_TOOLS", "CommentError", "MAX_REPLIES", "MAX_TEXT", "MAX_THREADS",
           "agent_for", "agent_of", "check_anchor", "check_text", "comment_agent", "delete_comment", "delete_thread",
           "opencode_text", "prompt_of", "publisher", "publisher_session", "reply", "resolve", "run_agent", "send",
           "set_run", "stamp", "start", "stop", "thread", "threads"]
