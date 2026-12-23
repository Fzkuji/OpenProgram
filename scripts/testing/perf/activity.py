"""The executions of one long conversation, as the Worker tells Activity of them.

Every turn of the conversation was a run, every fifth run started a
sub-agent, and the newest run and its sub-agent are still going. A list
answers as many of them as the request asks for, and the ones still going;
a request that names no number gets all of them.
"""
from __future__ import annotations

from urllib.parse import parse_qs

START = 1_794_000_000.0
EVERY = 5
PER_TOPIC = 8


class Activity:
    def __init__(self, session: str, runs: int) -> None:
        self.session, self.runs = session, runs
        # How many times the newest run moved while a scenario watched it.
        self.moves = 0

    def _sub_agents(self, number: int) -> bool:
        return number % EVERY == 0 or number == self.runs - 1

    def _execution(self, number: int, sub: bool) -> dict:
        key = f"j_{number:05d}" if sub else f"exec_{number:05d}"
        live = number == self.runs - 1
        parent = f"exec_{number:05d}" if sub else None
        version = 3 + (self.moves if live else 0)
        started = START + number * 60.0 + (5.0 if sub else 0.0)
        status = "running" if live else "completed"
        snapshot = {
            "execution_id": key, "job_id": key, "run_id": f"run_{number:05d}", "parent_execution_id": parent,
            "project_id": "default", "session_id": self.session, "revision_id": "r1", "status": status,
            "status_version": version, "reason_code": None, "current_attempt_id": f"attempt_{key}", "owner_lease": None,
            "resource": None, "checkpoint_head_id": None, "safe_point": None,
            "capabilities": {"fork": False, "pause": False, "retry": False, "safe_point_kinds": [],
                             "state_schema_version": None, "steer": False, "step": False},
            "pending_command_ids": [], "active_child_ids": [], "effect_summary": {},
            "terminal_at": None if live else started + 30.0, "updated_at": started + 30.0 + version,
            "event_sequence": version, "foreground_task": None, "can_continue": False, "can_step": False,
            "display": {"entrypoint": "agent", "kind": "job_agent" if sub else None,
                        "label": f"helper {number}" if sub else None, "tool_name": None,
                        "user_message_id": f"ask_{number:05d}{'_s' if sub else ''}",
                        "assistant_message_id": f"reply_{number:05d}{'_s' if sub else ''}"},
        }
        return {"kind": "execution", "id": key, "execution_id": key, "session_id": self.session,
                "parent_execution_id": parent, "number": number + 1, "sub_agents": [key] if sub else [], "heads": [],
                "scheduled_task_id": None, "task_label": None, "label": "execution", "status": status,
                "started_at": started, "snapshot": snapshot, "event_cursor": self._cursor(key, version)}

    @staticmethod
    def _cursor(key: str, version: int) -> dict:
        return {"execution_id": key, "next_sequence": version + 1, "snapshot_status_version": version}

    def _executions_of(self, number: int) -> list[dict]:
        return [self._execution(number, sub) for sub in ((True, False) if self._sub_agents(number) else (False,))]

    def executions(self, query: dict[str, list[str]]) -> dict:
        wanted = int(query["limit"][0]) if "limit" in query else None
        found: list[dict] = []
        for number in range(self.runs - 1, -1, -1):
            if wanted is not None and number < self.runs - 1 and len(found) >= wanted:
                break
            found.extend(self._executions_of(number))
        for item in found:
            item["heads"] = query.get("head", [])
        total = self.runs + sum(1 for number in range(self.runs) if self._sub_agents(number))
        branches = [{"session_id": self.session, "head_msg_id": f"reply_{self.runs - 1:05d}",
                     "execution_ids": [f"exec_{number:05d}" for number in range(self.runs)]}]
        return {"items": found, "total": total, "now": START + self.runs * 60.0,
                **({"branches": branches} if wanted is None else {})}

    def _sub_agent_event(self, number: int) -> dict:
        live = number == self.runs - 1
        at = START + number * 60.0 + 5.0
        return {"kind": "subagent", "at": at, "ended_at": None if live else at + 20.0, "job_id": f"j_{number:05d}",
                "name": f"helper {number}", "agent_id": "main", "context": "new", "status": "running" if live else "completed",
                "never_started": False, "failed": False, "brief": "Look it up.", "brief_truncated": False,
                "result": None if live else "Found it.", "result_truncated": False, "error": None, "created_at": at,
                "closed_as": None, "conversation": {"session_id": self.session, "head_id": None if live else f"reply_{number:05d}_s"},
                "children": [], "steps": [], "agent_status": "running" if live else "idle",
                "usage": {"tokens": 1200, "cost_usd": "0.010000", "tool_calls": 4}}

    def _run(self, number: int) -> dict:
        live = number == self.runs - 1
        started = START + number * 60.0
        steps = [{"kind": "step", "at": started + 2.0 + step, "node_id": f"call_{number:05d}_{step}",
                  "tool_call_id": f"toolu_{number:05d}_{step}", "name": "bash", "input": {"command": f"grep -n run part{step}.ts"},
                  "input_truncated": False, "result": "1: run()", "result_truncated": False, "failed": False} for step in range(3)]
        if self._sub_agents(number):
            steps.append(self._sub_agent_event(number))
        return {"id": f"reply_{number:05d}", "message_id": f"reply_{number:05d}", "user_message_id": f"ask_{number:05d}",
                "execution_id": f"exec_{number:05d}", "is_report": False, "asked_by": "you",
                "asked_preview": f"Run {number}: look at the list", "reply": "" if live else "Done.", "reply_truncated": False,
                "started_at": started, "ended_at": None if live else started + 30.0,
                "execution_status": "running" if live else "completed", "message_status": None, "reason_code": None,
                "task_outcome": None, "task_text": None, "event_count": len(steps),
                "revision": f"3:{self.moves if live else 0}:{len(steps)}:-", "steps": steps,
                "topic_id": f"topic_{number // PER_TOPIC}", "topic_title": f"Topic {number // PER_TOPIC}",
                "topic_order": number // PER_TOPIC}

    @property
    def newest_topic(self) -> str:
        return f"Topic {(self.runs - 1) // PER_TOPIC}"

    def runs_page(self, query: dict[str, list[str]]) -> dict:
        offset, limit = int(query.get("offset", ["0"])[0]), int(query.get("limit", ["20"])[0])
        newest = self.runs - 1 - offset
        return {"runs": [self._run(number) for number in range(newest, max(-1, newest - limit), -1)],
                "offset": offset, "total": self.runs, "topics_sorting": False}

    def roster(self, query: dict[str, list[str]]) -> dict:
        """The sub-agent still going, and what all of them cost on each asked branch."""
        started = sum(1 for number in range(self.runs) if self._sub_agents(number))
        return {"agents": {f"j_{self.runs - 1:05d}": {"agent_status": "running", "queued": False,
                                                      "usage": {"tokens": 1200, "cost_usd": "0.010000", "tool_calls": 4}}},
                "outgoing": [], "costs": {head: f"{0.01 * started:.6f}" for head in query.get("head", [""])}}

    def processes(self, _query: dict[str, list[str]]) -> dict:
        key = f"exec_{self.runs - 1:05d}"
        at = START + (self.runs - 1) * 60.0
        return {"items": [{"id": "proc_1", "session_id": self.session, "execution_id": key, "tool_call_id": None,
                           "command": "npm test", "cwd": "/workspace", "status": "running", "started_at": at, "ended_at": None,
                           "pid": 1, "exit_code": None, "backend_id": "local", "truncated": False, "can_stop": True,
                           "background": True, "title": "Run the tests", "progress": None, "last_line": None, "sub_agents": []}],
                "calls": [{"id": "call_live", "execution_id": key, "session_id": self.session, "tool_call_id": "toolu_live",
                           "name": "bash", "description": "Build the page", "command": "npm run build", "started_at": at + 8.0,
                           "status": "running"}],
                "now": at + 30.0}

    @staticmethod
    def work(_query: dict[str, list[str]]) -> dict:
        return {"always_on": {"enabled": False, "agent_id": None, "agent_name": None, "config": None, "running": False,
                              "goal": None, "last_wake": None, "next_wake_at": None, "reports": []},
                "open_work": [], "routines": []}

    def answer(self, path: str, query: str) -> dict | None:
        """The reply to one of Activity's reads; none when the path is not one."""
        read = {f"/api/session/{self.session}/executions": self.executions,
                f"/api/session/{self.session}/processes": self.processes,
                f"/api/session/{self.session}/activity/runs": self.runs_page,
                f"/api/session/{self.session}/activity/roster": self.roster,
                f"/api/sessions/{self.session}/work": self.work}.get(path)
        return read(parse_qs(query, keep_blank_values=True)) if read else None

    def moved(self, session: str | None = None) -> dict:
        """The frame of the newest run's next step; ``session`` names another conversation as the one it is of."""
        self.moves += 1
        item = self._execution(self.runs - 1, False)
        if session is not None:
            item["snapshot"].update(session_id=session, execution_id="exec_other", job_id="exec_other")
            item["event_cursor"]["execution_id"] = "exec_other"
        # The frame holds the record's own order of the capabilities, the list has them sorted.
        capabilities = item["snapshot"]["capabilities"]
        item["snapshot"]["capabilities"] = {key: capabilities[key] for key in ("pause", "step", "steer", "fork", "retry", "safe_point_kinds", "state_schema_version")}
        data = {"execution": item["snapshot"], "event_cursor": item["event_cursor"],
                "event_sequence": item["snapshot"]["event_sequence"],
                "conversations": [self.session if session is None else session], "open_calls": ["call_live"]}
        return {"type": "execution.updated", "execution": item["snapshot"], "event_cursor": item["event_cursor"], "data": data}
