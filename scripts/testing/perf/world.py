"""Synthetic backend data at a scale, built on the recorded reply shapes.

Every list that grows with use is generated here, so a scenario runs the
same at N and at 10N and only the amount of data differs: conversations,
projects, center tabs (session and web tabs), the length of one long
transcript, the runs it had and the size of a deep project file tree. Ids, titles and text
are derived from indexes: two runs build identical data.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path

from .activity import Activity

FIXTURE = Path(__file__).resolve().parents[3] / "apps/web/tests/perf/fixtures/traffic.json"
EPOCH = 1_795_000_000.0
PAGE_TURNS = 10
TREE_PAGE = 100


@dataclass(frozen=True)
class Scale:
    name: str
    conversations: int
    projects: int
    session_tabs: int
    web_tabs: int
    turns: int
    runs: int
    tree_entries: int
    tree_depth: int


SCALES = {
    "N": Scale("N", conversations=60, projects=6, session_tabs=20, web_tabs=10, turns=40, runs=100,
               tree_entries=30, tree_depth=2),
    "10N": Scale("10N", conversations=600, projects=60, session_tabs=200, web_tabs=100, turns=400, runs=1000,
                 tree_entries=300, tree_depth=20),
}

PARAGRAPHS = [
    "The change keeps the shell still while the page under it moves: the list, the tab strip "
    "and the panel read the route only when a handler runs.",
    "Each measurement ran three times at four times CPU throttle; the counts did not move, "
    "the times moved by a few milliseconds.",
    "A list that grows with use stays virtualized past about a hundred rows, so the work per "
    "interaction does not follow the number of conversations.",
]
CODE = "```ts\nexport function sum(values: number[]): number {\n  return values.reduce((a, b) => a + b, 0);\n}\n```"


def session_id(index: int) -> str:
    return f"local_00000000-0000-4000-8000-{index:012d}"


def project_id(index: int) -> str:
    return "default" if index == 0 else f"00000000-0000-4000-9000-{index:012d}"


@dataclass
class World:
    scale: Scale
    fixture: dict = field(default_factory=lambda: json.loads(FIXTURE.read_text(encoding="utf-8")))

    def __post_init__(self) -> None:
        self.shapes = self.fixture["shapes"]
        self.revision = 10
        # Turns that arrived while a conversation was open, by conversation.
        self.grown: dict[str, int] = {}
        self.activity = Activity(self.long_session, self.scale.runs)
        # Conversations that gained activity while a scenario ran.
        self.active = 0

    # -- conversations -------------------------------------------------
    @property
    def long_session(self) -> str:
        """The conversation with the long transcript: the first in the list."""
        return session_id(0)

    def session_ids(self) -> list[str]:
        return [session_id(i) for i in range(self.scale.conversations)]

    def session(self, index: int) -> dict:
        item = copy.deepcopy(self.shapes["session"])
        item.update({
            "id": session_id(index),
            "title": f"Synthetic conversation {index:04d}",
            "created_at": EPOCH - index * 3600.0,
            "updated_at": EPOCH + 86_400.0 - index * 600.0,
            "preview": PARAGRAPHS[index % len(PARAGRAPHS)][:80],
            "pinned": index in (3, 7),
            "unread": index % 9 == 4,
            "status": "idle",
            # The recorded conversation was being answered in its own app.
            "app_activity": None,
            "project": f"project-{self.project_of(index):03d}",
            "project_id": project_id(self.project_of(index)),
        })
        return item

    def session_update(self, index: int, moves: bool) -> dict:
        """The frame of one changed conversation: new activity, which moves it
        to the top of its list, or a result nobody has read yet."""
        row = self.session(index)
        if moves:
            self.active += 1
            row["updated_at"] = EPOCH + 200_000.0 + self.active
        else:
            row["unread"] = not row["unread"]
        return {"type": "session_updated", "data": row}

    def project_of(self, index: int) -> int:
        return index % self.scale.projects

    def sessions_list(self) -> dict:
        rows = [self.session(i) for i in range(self.scale.conversations)]
        return {"type": "sessions_list", "data": rows, "counts": {"active": len(rows), "archived": 0, "projects": {
            project_id(p): sum(self.project_of(i) == p for i in range(len(rows))) for p in range(self.scale.projects)}}}

    def projects_list(self, session: str = "") -> dict:
        projects = []
        for index in range(self.scale.projects):
            item = copy.deepcopy(self.shapes["project"])
            ids = [session_id(i) for i in range(self.scale.conversations) if self.project_of(i) == index]
            item.update({
                "id": project_id(index),
                "name": "workspace" if index == 0 else f"project-{index:03d}",
                "path": f"/workspace/project-{index:03d}",
                "is_default": index == 0,
                "session_ids": ids,
                "session_count": len(ids),
                "unarchived_session_count": len(ids),
            })
            projects.append(item)
        data = dict(copy.deepcopy(self.shapes["projects_list"]), projects=projects,
                    session_id=session or None)
        return {"type": "projects_list", "data": data}

    # -- transcripts ---------------------------------------------------
    def turn_count(self, session: str) -> int:
        return (self.scale.turns if session == self.long_session else 6) + self.grown.get(session, 0)

    def turn(self, session: str, index: int) -> dict:
        prefix = session[-6:]
        user_id = f"t{prefix}_{index:04d}"
        reply_id = f"{user_id}_reply"
        previous = f"t{prefix}_{index - 1:04d}_reply" if index else "ROOT"
        text = "\n\n".join(PARAGRAPHS[(index + k) % len(PARAGRAPHS)] for k in range(2))
        blocks = [{"index": 0, "type": "text", "text": text, "id": "text:0"}]
        tools = []
        if index % 3 == 1:
            call = f"toolu_{prefix}{index:06d}"
            blocks.append({"index": 1, "type": "tool", "tool": "bash", "tool_call_id": call,
                           "input": json.dumps({"command": f"grep -n render src/part{index}.ts"}),
                           "result": "\n".join(f"src/part{index}.ts:{n}: render()" for n in range(1, 9)),
                           "truncated": False, "is_error": False, "id": call})
            tools.append({"id": call, "tool": "bash", "truncated": False, "isError": False, "status": "done"})
        if index % 4 == 2:
            blocks.append({"index": len(blocks), "type": "text", "text": CODE, "id": "text:1"})
        content = "\n\n".join(block["text"] for block in blocks if block["type"] == "text")
        stamp = EPOCH + index * 60.0
        return {"id": user_id, "rows": [
            {"id": user_id, "role": "user", "content": f"Question {index}: why did the shell render?",
             "status": "done", "timestamp": stamp, "source": "web", "steering": False,
             "calledBy": previous, "pastedElements": [], "siblingIndex": 1, "siblingTotal": 1,
             "origin": "person", "rowKind": "user"},
            {"id": reply_id, "role": "assistant", "content": content, "tools": tools, "blocks": blocks,
             "status": "done", "timestamp": stamp + 5.0, "reverted": False, "calledBy": user_id,
             "siblingIndex": 1, "siblingTotal": 1, "rowKind": "assistant"},
        ]}

    def window(self, session: str, start: int, end: int) -> dict:
        total = self.turn_count(session)
        prefix = session[-6:]
        return {"head_id": f"t{prefix}_{total - 1:04d}_reply", "revision": self.revision,
                "before": f"t{prefix}_{start:04d}" if start > 0 else None,
                "after": f"t{prefix}_{end - 1:04d}" if end < total else None,
                "start": start, "end": end, "total": total}

    def session_loaded(self, session: str, request_id: str | None) -> dict:
        total = self.turn_count(session)
        start = max(0, total - PAGE_TURNS)
        data = copy.deepcopy(self.shapes["session_loaded"])
        index = int(session[-12:]) if session.startswith("local_0000") else 0
        branch = f"branch_{session[-12:]}"
        data.update({
            "request_id": request_id, "id": session, "title": f"Synthetic conversation {index:04d}",
            "active_branch_id": branch, "turns": [self.turn(session, i) for i in range(start, total)],
            "window": self.window(session, start, total), "head_id": f"t{session[-6:]}_{total - 1:04d}_reply",
            # What the Worker sends along, so that the page need not ask (websocket_actions/session/load.py).
            "agent_settings": dict(copy.deepcopy(self.fixture["http"]["/api/agent_settings"]["json"]),
                                   active_branch_id=branch, branch_id=branch),
            "branches": self.branches_list(session)["data"],
        })
        if isinstance(data.get("settings"), dict) and isinstance(data["settings"].get("resolved"), dict):
            data["settings"]["resolved"]["branch_id"] = branch
        return {"type": "session_loaded", "data": data}

    def history_page(self, session: str, request: dict, request_id: str | None) -> dict:
        """A page of turns for ``history_before`` / ``_after`` / ``_around`` / ``_latest``."""
        total = self.turn_count(session)

        def index(turn_id: object, default: int) -> int:
            parts = str(turn_id).split("_")
            return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else default

        if request.get("history_before"):
            end = index(request["history_before"], total)
            start = max(0, end - PAGE_TURNS)
        elif request.get("history_after"):
            start = min(total, index(request["history_after"], total - 1) + 1)
            end = min(total, start + PAGE_TURNS)
        elif request.get("history_around"):
            middle = index(request["history_around"], total - 1)
            start = max(0, min(total - PAGE_TURNS, middle - PAGE_TURNS // 2))
            end = min(total, start + PAGE_TURNS)
        else:
            end = total
            start = max(0, end - PAGE_TURNS)
        return {"type": "session_history_page", "data": {
            "id": session, "turns": [self.turn(session, i) for i in range(start, end)],
            "window": self.window(session, start, end), "request_id": request_id, "action": "load_session"}}

    def branches_list(self, session: str) -> dict:
        data = copy.deepcopy(self.shapes["branches_list"])
        head = f"t{session[-6:]}_{self.turn_count(session) - 1:04d}_reply"
        branch = f"branch_{session[-12:]}"
        for item in data.get("branches", []):
            item.update({"head_msg_id": head, "branch_id": branch, "name": branch[-8:]})
        data.update({"session_id": session, "active": head, "trunk_head": head})
        return {"type": "branches_list", "data": data}

    def update_frame(self, session: str, changes: list[dict]) -> dict:
        """The next numbered update of ``session``."""
        self.revision += 1
        return {"type": "transcript_update", "data": {
            "session_id": session, "view": session, "previous": self.revision - 1, "revision": self.revision,
            "changes": changes}}

    def arriving_turns(self, session: str, count: int) -> dict:
        """One update with the next ``count`` whole turns of an open conversation."""
        first = self.turn_count(session)
        self.grown[session] = self.grown.get(session, 0) + count
        return self.update_frame(session, [
            {"kind": "turn_upsert", "afterTurnId": f"t{session[-6:]}_{index - 1:04d}", "turn": self.turn(session, index)}
            for index in range(first, first + count)])

    def stream_frames(self, session: str, deltas: int) -> list[dict]:
        """A reply streaming into ``session``: one new turn, ``deltas`` text frames, the end."""
        total = self.turn_count(session)
        prefix = session[-6:]
        user_id = f"t{prefix}_{total:04d}"
        reply_id = f"{user_id}_reply"
        branch = f"branch_{session[-12:]}"
        previous = f"t{prefix}_{total - 1:04d}_reply"
        stamp = EPOCH + total * 60.0
        rev = self.revision
        frames: list[dict] = []

        def update(changes: list[dict]) -> None:
            nonlocal rev
            frames.append({"type": "transcript_update", "data": {
                "session_id": session, "view": session, "previous": rev, "revision": rev + 1, "changes": changes}})
            rev += 1

        update([{"kind": "turn_upsert", "afterTurnId": f"t{prefix}_{total - 1:04d}", "turn": {"id": user_id, "rows": [{
            "id": user_id, "role": "user", "content": "Stream a long answer.", "status": "done", "timestamp": stamp,
            "source": "web", "steering": False, "calledBy": previous, "pastedElements": [], "siblingIndex": 1,
            "siblingTotal": 1, "origin": "person", "rowKind": "user"}]}}])
        frames.append({"type": "running_task", "data": {
            "session_id": session, "msg_id": user_id, "reply_id": reply_id, "func_name": "agent",
            "started_at": stamp, "display_params": "", "execution_id": f"exec_{prefix}", "status_version": 1,
            "op_kind": "reply", "op_id": f"op_{prefix}", "run_seq": 1, "branch_id": branch, "status": "running",
            "reason_code": None}})
        assistant = {"id": reply_id, "role": "assistant", "content": "", "status": "running", "timestamp": stamp,
                     "reverted": False, "calledBy": user_id, "siblingIndex": 1, "siblingTotal": 1,
                     "rowKind": "assistant"}
        update([{"kind": "row_upsert", "turnId": user_id, "afterRowId": user_id, "row": dict(assistant)}])
        words = " ".join(PARAGRAPHS).split(" ")
        text = ""
        for seq in range(1, deltas + 1):
            piece = (" " if text else "") + " ".join(words[(seq * 3 + k) % len(words)] for k in range(3))
            if seq % 40 == 0:
                piece += "\n\n"
            frames.append({"type": "chat_response", "data": {
                "type": "stream_event", "session_id": session, "msg_id": user_id,
                "event": {"type": "text", "text": piece}, "seq": seq, "row_id": reply_id, "item_id": "text:0",
                "item_index": 0, "offset": len(text), "branch_id": branch}})
            text += piece
        done = dict(assistant, content=text, status="done", finishedAt=stamp + 30.0, agentId="main",
                    blocks=[{"index": 0, "type": "text", "text": text, "id": "text:0"}])
        update([{"kind": "row_upsert", "turnId": user_id, "afterRowId": user_id, "row": done}])
        frames.append({"type": "chat_response", "data": {
            "type": "result", "session_id": session, "msg_id": user_id, "assistant_msg_id": reply_id,
            "content": text, "blocks": [{"type": "text", "text": text, "round_start": True}], "row_id": reply_id,
            "branch_id": branch}})
        frames.append({"type": "running_task_clear", "data": {
            "session_id": session, "run_seq": 2, "execution_id": f"exec_{prefix}", "msg_id": user_id}})
        return frames

    def long_reply_frames(self, session: str, steps: int, deltas: int) -> tuple[dict, list[dict]]:
        """A running reply that already holds ``steps`` tool steps with a passage
        after every tenth, and ``deltas`` text frames that go on at its end."""
        total = self.turn_count(session)
        self.grown[session] = self.grown.get(session, 0) + 1
        prefix = session[-6:]
        user_id = f"t{prefix}_{total:04d}"
        reply_id = f"{user_id}_reply"
        stamp = EPOCH + total * 60.0
        blocks: list[dict] = []
        texts: list[str] = []
        for step in range(steps):
            call = f"toolu_long{step:06d}"
            blocks.append({"index": len(blocks), "type": "tool", "tool": "bash", "tool_call_id": call, "id": call,
                           "input": json.dumps({"command": f"grep -n render src/part{step}.ts"}),
                           "result": f"src/part{step}.ts:1: render()", "truncated": False, "is_error": False})
            if step % 10 == 9:
                text = f"Step {step + 1}. " + PARAGRAPHS[step // 10 % len(PARAGRAPHS)] + "\n\n" + CODE
                blocks.append({"index": len(blocks), "type": "text", "text": text, "id": f"text:{len(blocks)}"})
                texts.append(text)
        at = len(blocks)
        # The last passage is as long as the steps are many, and still growing.
        tail = "\n\n".join(PARAGRAPHS[k % len(PARAGRAPHS)] for k in range(steps)) + "\n\n"
        blocks.append({"index": at, "type": "text", "text": tail, "id": f"text:{at}"})
        texts.append(tail)
        opening = self.update_frame(session, [{"kind": "turn_upsert", "afterTurnId": f"t{prefix}_{total - 1:04d}",
                                               "turn": {"id": user_id, "rows": [
            {"id": user_id, "role": "user", "content": "Work through every step.", "status": "done",
             "timestamp": stamp, "source": "web", "steering": False, "calledBy": f"t{prefix}_{total - 1:04d}_reply",
             "pastedElements": [], "siblingIndex": 1, "siblingTotal": 1, "origin": "person", "rowKind": "user"},
            {"id": reply_id, "role": "assistant", "content": "\n\n".join(texts), "blocks": blocks, "status": "running",
             "timestamp": stamp, "reverted": False, "calledBy": user_id, "siblingIndex": 1, "siblingTotal": 1,
             "rowKind": "assistant"}]}}])
        words = " ".join(PARAGRAPHS).split(" ")
        offset = len(tail)
        frames = []
        for seq in range(1, deltas + 1):
            piece = " ".join(words[(seq * 3 + k) % len(words)] for k in range(3)) + ("\n\n" if seq % 20 == 0 else " ")
            frames.append({"type": "chat_response", "data": {
                "type": "stream_event", "session_id": session, "msg_id": user_id,
                "event": {"type": "text", "text": piece}, "seq": seq, "row_id": reply_id, "item_id": f"text:{at}",
                "item_index": at, "offset": offset, "branch_id": f"branch_{session[-12:]}"}})
            offset += len(piece)
        return opening, frames

    def long_reply_end(self, session: str, opening: dict, frames: list[dict], steps: int) -> tuple[list[dict], dict]:
        """How that reply goes on once its text is written: ``steps`` more tool
        steps, each a frame as it starts and one as it ends, and its last frame."""
        turn = opening["data"]["changes"][0]["turn"]
        row = turn["rows"][-1]
        written = "".join(frame["data"]["event"]["text"] for frame in frames)
        blocks = [*row["blocks"][:-1], dict(row["blocks"][-1], text=row["blocks"][-1]["text"] + written)]
        updates = []
        for step in range(steps):
            at, call = len(blocks), f"toolu_next{step:06d}"
            running = {"index": at, "type": "tool", "tool": "bash", "tool_call_id": call, "id": call,
                       "input": json.dumps({"command": f"ls part{step}"})}
            blocks.append(dict(running, result="render.ts", truncated=False, is_error=False))
            updates += [self.update_frame(session, [{"kind": "item_upsert", "turnId": turn["id"], "rowId": row["id"],
                                                     "list": "blocks", "index": at, "item": item}])
                        for item in (running, blocks[at])]
        return updates, self.update_frame(session, [{
            "kind": "row_upsert", "turnId": turn["id"], "afterRowId": turn["id"],
            "row": dict(row, blocks=blocks, content=row["content"] + written, status="done",
                        finishedAt=row["timestamp"] + 60.0)}])

    # -- file tree ------------------------------------------------------
    def tree_entries(self, path: str) -> list[dict]:
        depth = len([part for part in path.split("/") if part])
        entries = []
        if depth < self.scale.tree_depth:
            entries.append({"name": f"level-{depth + 1:02d}", "type": "dir", "size": 128, "mtime": EPOCH})
        for index in range(self.scale.tree_entries - len(entries)):
            if index % 5 == 0 and depth < self.scale.tree_depth:
                entries.append({"name": f"folder-{index:03d}", "type": "dir", "size": 96, "mtime": EPOCH})
            else:
                entries.append({"name": f"file-{index:03d}.ts", "type": "file", "size": 1000 + index,
                                "mtime": EPOCH + index})
        return entries

    def file_tree(self, request: dict) -> dict:
        path = request.get("path") or ""
        entries = self.tree_entries(path)
        cursor = request.get("cursor")
        start = int(cursor) if isinstance(cursor, str) and cursor.isdigit() else 0
        page = entries[start:start + TREE_PAGE]
        data = copy.deepcopy(self.shapes["file_tree"])
        data.update({"project_id": request.get("project_id"), "path": path, "snapshot_id": f"snap-{path}",
                     "cursor": cursor, "next_cursor": str(start + TREE_PAGE) if start + TREE_PAGE < len(entries) else None,
                     "page_size": TREE_PAGE, "total": len(entries), "entries": page,
                     "request_id": request.get("request_id"), "sort": request.get("sort", data.get("sort"))})
        return {"type": "project_file_tree_result", "data": data}

    def deep_path(self, depth: int) -> list[str]:
        return [f"level-{level:02d}" for level in range(1, depth + 1)]

    # -- center tabs ----------------------------------------------------
    def center_tabs(self) -> dict:
        tabs = [{"id": f"s:{session_id(i)}", "kind": "session", "title": f"Synthetic conversation {i:04d}",
                 "sessionId": session_id(i)} for i in range(min(self.scale.session_tabs, self.scale.conversations))]
        for index in range(self.scale.web_tabs):
            url = f"https://site-{index:03d}.example.test/page"
            tabs.append({"id": f"w:{url}", "kind": "web", "title": f"site-{index:03d}.example.test", "url": url})
        return {"version": 2, "tabs": tabs, "activeId": tabs[0]["id"], "groups": [],
                "splitWebTabId": None, "splitRatio": 0.5}
