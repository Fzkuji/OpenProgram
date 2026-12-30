"""Central event registry — the admission boundary of the event layer.

``EVENTS`` lists every event type the bus recognizes. An event type enters
this registry only when a real consumer subscribes to it (the same
principle ``bridges.py`` applies to type-B sources — a moment becomes an
event because someone wants to respond to it, never because the code
happens to pass through it). Emitting an unregistered type is tolerated
during migration — the bus logs one warning per type instead of raising.

Three kinds of dispatch:

* ``notify`` — asynchronous observation via ``EventBus.emit``; subscribers
  can never block or influence the emitter.
* ``gate`` — synchronous veto via ``EventBus.emit_gate``; subscribers run
  in the emitter's thread and any deny reason stops the action.
* ``transform`` — synchronous rewrite via ``EventBus.emit_transform``;
  subscribers run in the emitter's thread and each returns the value the
  next one sees.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EventSpec:
    kind: str         # "notify" | "gate" | "transform"
    payload_doc: str  # what the payload dict carries


#: Gate events that refuse nothing: a denial starts one more model turn. A hook
#: that gave no answer never denies there, not even with ``fail_closed``: it
#: would start model turns for as long as it cannot run.
CONTINUES = frozenset({"turn.stop"})


EVENTS: dict[str, EventSpec] = {
    "ws.frame": EventSpec(
        kind="notify",
        payload_doc="{frame: dict} — an already-rendered WebSocket frame "
                    "forwarded from a decoupled runtime producer",
    ),
    "tool.before": EventSpec(
        kind="gate",
        payload_doc="{tool: str, tool_call_id: str, args: dict, "
                    "parent_tool_call_id?: str} — the tool call about to run; "
                    "a deny reason becomes the model's error tool result. "
                    "parent_tool_call_id names the call whose tool makes this "
                    "one (code run by ptc_execute, or program)",
    ),
    "tool.result": EventSpec(
        kind="transform",
        payload_doc="{tool: str, tool_call_id: str, args: dict, is_error: "
                    "bool} — value: the result's text; a rewriter returns "
                    "the text the model sees instead",
    ),
    "tool.after": EventSpec(
        kind="notify",
        payload_doc="{tool: str, tool_call_id: str, args: dict, is_error: bool, "
                    "result_text: str, parent_tool_call_id?: str, "
                    "ran_early?: {started_at: float, ended_at: float}} — a tool "
                    "call finished; result_text carries only the text channel "
                    "of the result; ran_early says when a read ran that "
                    "started before its turn",
    ),
    "tool.finished": EventSpec(
        kind="gate",
        payload_doc="{tool: str, tool_call_id: str, args: dict, result_text: "
                    "str, parent_tool_call_id?: str} — a tool ran and returned "
                    "a result the model has not read yet; a deny reason and the "
                    "context a hook answers are attached to the result, and "
                    "nothing is undone",
    ),
    "tool.finished_with_error": EventSpec(
        kind="gate",
        payload_doc="{tool: str, tool_call_id: str, args: dict, error_text: "
                    "str, parent_tool_call_id?: str} — the same for a tool that "
                    "ran and failed",
    ),
    "session.context": EventSpec(
        kind="gate",
        payload_doc="{session_id, agent_id, source: 'startup'|'resume'|"
                    "'compact'} — a conversation's first message, the first one "
                    "after a compaction, or the first one that finds no earlier "
                    "answer in view; the context a hook answers goes beside the "
                    "message, and a deny reason is only logged",
    ),
    "turn.before": EventSpec(
        kind="gate",
        payload_doc="{session_id, user_msg_id, agent_id, text} — a person's "
                    "message is stored and no model has read it; a deny reason "
                    "ends the turn and keeps the message from the model, and the "
                    "context a hook answers goes beside the message",
    ),
    "turn.stop": EventSpec(
        kind="gate",
        payload_doc="{session_id, user_msg_id, assistant_msg_id, "
                    "last_text: str (≤4000 chars), stop_hook_active: bool, "
                    "continuations?: int} — "
                    "asked after a completed top-level chat turn; Goal "
                    "Workflow rounds use their own completion judge instead; "
                    "a deny reason launches one more continuation turn",
    ),
    "turn.start": EventSpec(
        kind="notify",
        payload_doc="{session_id, user_msg_id, assistant_msg_id} — the user "
                    "message is persisted and the agent loop is about to run",
    ),
    "turn.end": EventSpec(
        kind="notify",
        payload_doc="{session_id, user_msg_id, assistant_msg_id, usage: "
                    "dict} — finalize (persistence + bookkeeping) completed",
    ),
    "turn.failed": EventSpec(
        kind="notify",
        payload_doc="{session_id, user_msg_id, assistant_msg_id, error_type: "
                    "str} — the agent loop raised; the turn ends with an "
                    "error instead of turn.end",
    ),
    "session.start": EventSpec(
        kind="notify",
        payload_doc="{session_id, agent_id, channel} — a session object was "
                    "created (emitted by webui session creation)",
    ),
    "session.end": EventSpec(
        kind="notify",
        payload_doc="{session_id: str, reason: str, cwd?: str} — a session "
                    "ended (deleted or archived)",
    ),
    "permission.request": EventSpec(
        kind="gate",
        payload_doc="{session_id: str, tool: str, tool_call_id: str, args: dict, "
                    "approval_reason: str, risk_level: str, working_dir: str} — "
                    "an approval prompt is about to open for a tool call; a hook "
                    "returning deny refuses it and an allow directive can approve "
                    "mode/auto prompts without pausing",
    ),
    "worktree.created": EventSpec(
        kind="notify",
        payload_doc="{worktree_id: str, path: str, branch: str, base_ref: str, "
                    "source_repo: str, session_id: str | None} — a managed git "
                    "worktree was created",
    ),
    "worktree.removed": EventSpec(
        kind="notify",
        payload_doc="{worktree_id: str, path: str, branch: str, source_repo: str, "
                    "reason: str, session_id: str | None} — a managed git "
                    "worktree was removed (discarded or merged)",
    ),
    "chat.before_send": EventSpec(
        kind="notify",
        payload_doc="{session_id, msg_id, text, agent_id, attachments: bool} "
                    "— a user chat message was persisted and is about to "
                    "enter the runtime",
    ),
    "plugin.enable": EventSpec(
        kind="notify",
        payload_doc="{plugin: str} — the plugin loaded, registered its "
                    "contributions and its hook subscriptions",
    ),
    "plugin.disable": EventSpec(
        kind="notify",
        payload_doc="{plugin: str} — the plugin is about to be unloaded; "
                    "its subscriptions are still live when this fires",
    ),
    "goal.update": EventSpec(
        kind="notify",
        payload_doc="{session_id, goal: {text, status, turns_used, "
                    "max_turns, last_reason, last_question}} — the session "
                    "goal state changed",
    ),
    "user.prompt_submitted": EventSpec(
        kind="notify",
        payload_doc="{msg_id, chars} — the user's message row is persisted",
    ),
    "model.response_started": EventSpec(
        kind="notify",
        payload_doc="{request_id} — one provider request was dispatched "
                    "within the agent loop",
    ),
    "model.response_completed": EventSpec(
        kind="notify",
        payload_doc="{request_id, status, is_error: bool} — one model response ended on every exit; fires "
                    "per loop iteration, not per dispatcher turn",
    ),
    "file.changed": EventSpec(
        kind="notify",
        payload_doc="{path, op: 'write'|'edit'|'patch'} — a file tool "
                    "modified the working tree",
    ),
    "question.asked": EventSpec(
        kind="notify",
        payload_doc="{session_id, question, ...} — the agent asked the user "
                    "a question through the question channel",
    ),
    "mcp.request.cancelled": EventSpec(
        kind="notify",
        payload_doc="{request_id, session_id, client_id, reason} — an MCP-owned "
                    "prompt request was cancelled and cleaned up",
    ),
    "context.compacted": EventSpec(
        kind="notify",
        payload_doc="{ok, tokens_before, tokens_after, ...} — a compaction "
                    "run finished",
    ),
    "memory.degraded": EventSpec(
        kind="notify",
        payload_doc="{reason_code: str} — optional execution memory became unavailable",
    ),
    "memory.ingest_started": EventSpec(
        kind="notify",
        payload_doc="{messages: int} — the session memory watcher began "
                    "ingesting a batch",
    ),
    "memory.ingest_ended": EventSpec(
        kind="notify",
        payload_doc="{ok: bool, retryable: bool, reason: str} — the session "
                    "memory ingest finished; ok=false carries why it did not, "
                    "and retryable=false is the failure a later poll will not "
                    "fix, so the watcher stops offering that session",
    ),
    "channel.message_inbound": EventSpec(
        kind="notify",
        payload_doc="{channel, peer_kind, chars} — a message arrived from an "
                    "external channel (Discord etc.)",
    ),
    "branches.listed": EventSpec(
        kind="notify",
        payload_doc="{session, count} — an agent enumerated a session's "
                    "branches via the collab tools",
    ),
    "branch.message_sent": EventSpec(
        kind="notify",
        payload_doc="{from, to} — one agent dispatched a message to another "
                    "session branch",
    ),
    "security.risky_tool_delegated": EventSpec(
        kind="notify",
        payload_doc="{session_id, tool, source, authority} — a delegated "
                    "risky-tool permission check allowed by bypass or an allow "
                    "rule, not an execution receipt; no argument content",
    ),
    "security.path_violation": EventSpec(
        kind="notify",
        payload_doc="{session_id, tool, reason} — a delegated write-target "
                    "check denied access; fixed reason, no path or argument content",
    ),
    "security.permission_denied": EventSpec(
        kind="notify",
        payload_doc="{session_id, tool, layer, reason_code} — a permission check "
                    "refused a tool call; metadata only, no argument content",
    ),
    "security.extension_scan": EventSpec(
        kind="notify",
        payload_doc="{kind: str, subject: str, policy: str, verdict: str, "
                    "trust_tier: str, allowed: bool, overridden: bool, "
                    "rule_ids: list[str], blocking_count: int, "
                    "warning_count: int, summary: str, ts: float} — static "
                    "security scan completed for an extension or skill",
    ),
    "approval.escalated": EventSpec(
        kind="notify",
        payload_doc="{action: 'escalated', wait_id, execution_id, session_id, "
                    "tool, risk_level, tier, channel, elapsed_seconds} — a "
                    "reminder of an approval nobody has answered yet",
    ),
    "audit.entry": EventSpec(
        kind="notify",
        payload_doc="{seq, event_id, ts, category, action, actor_principal, "
                    "workspace_id, resource, outcome, metadata, prev_hash, "
                    "entry_hash, hmac_sig, key_id} — an entry was appended to "
                    "the audit hash chain; webhook.* actions are not sent",
    ),
    "agents.listed": EventSpec(
        kind="notify",
        payload_doc="{sessions, branches} — an agent enumerated available "
                    "collaboration targets",
    ),
    "reminder.fired": EventSpec(
        kind="notify",
        payload_doc="{task_id, title, message, session_id, agent_id, wake, "
                    "scheduled_for, fired_at} — a scheduled reminder came due; "
                    "scheduler/reminders.py shows it and wakes the agent when "
                    "wake is true",
    ),
    "subagent.started": EventSpec(
        kind="notify",
        payload_doc="{job_id, label} — a background agent job entered its "
                    "running state",
    ),
    "subagent.ended": EventSpec(
        kind="notify",
        payload_doc="{job_id, status, error} — a background agent job "
                    "reached a terminal state",
    ),
    "subagent.remote.delta": EventSpec(
        kind="notify",
        payload_doc="{node_id, session_id, kind, final: bool} — a sub-agent "
                    "running on another mesh node reported progress; at most "
                    "one a second, and always its final frame",
    ),
    "sessions.listed": EventSpec(
        kind="notify",
        payload_doc="{count} — an agent enumerated sessions via the collab "
                    "tools",
    ),
    "skills.changed": EventSpec(
        kind="notify",
        payload_doc="{} — the skills watcher detected an install/update on "
                    "disk",
    ),
    "skills.draft_staged": EventSpec(
        kind="notify",
        payload_doc="{draft_id: str, name: str, action: str, verdict: str, "
                    "session_id: str} — skill evolution staged a pending "
                    "create or patch draft for review",
    ),
    "skills.curation_recommendations": EventSpec(
        kind="notify",
        payload_doc="{recommendations: int, stale_days: int, "
                    "generated_at: float} — the idle skill curator produced "
                    "non-destructive curation recommendations",
    ),
    "plugins.update_available": EventSpec(
        kind="notify",
        payload_doc="{plugin, current, latest} — the plugin update checker "
                    "found a newer version",
    ),
    "credential.cooldown": EventSpec(
        kind="notify",
        payload_doc="{provider, credential, detail: dict} — a provider's "
                    "key or sign-in was set aside for a while (rate limit, "
                    "spent quota)",
    ),
    "credential.rotated": EventSpec(
        kind="notify",
        payload_doc="{provider, credential, detail: dict} — a provider "
                    "moved on to its next key or sign-in",
    ),
    "credential.exhausted": EventSpec(
        kind="notify",
        payload_doc="{provider, credential, detail: dict} — none of a "
                    "provider's keys or sign-ins can take a request now",
    ),
    "tool.failed": EventSpec(
        kind="notify",
        payload_doc="{tool: str, tool_call_id: str, args: dict, error_text: str, "
                    "parent_tool_call_id?: str} — a tool call returned "
                    "is_error=True or failed execution",
    ),
    "subagent.start": EventSpec(
        kind="gate",
        payload_doc="{agent: str, description: str, budget: dict | None} — "
                    "a subagent spawn is about to launch; a deny reason blocks it",
    ),
    "subagent.stop": EventSpec(
        kind="notify",
        payload_doc="{agent: str, execution_id: str | None, snapshot: dict | None} — "
                    "a subagent execution finished",
    ),
    "context.pre_compact": EventSpec(
        kind="gate",
        payload_doc="{session_id: str, tokens: int, trigger: 'manual'|'auto'} — "
                    "context compaction is about to run; a deny reason leaves "
                    "the history as it is",
    ),
    "notification.emit": EventSpec(
        kind="notify",
        payload_doc="{title: str, message: str, level: str} — structured notification event",
    ),
    "workflow.step.started": EventSpec(
        kind="notify",
        payload_doc="{execution_id, step_id, step_name} — a durable workflow "
                    "step began running",
    ),
    "workflow.step.completed": EventSpec(
        kind="notify",
        payload_doc="{execution_id, step_id, step_name} — a durable workflow "
                    "step committed its output",
    ),
    "workflow.step.failed": EventSpec(
        kind="notify",
        payload_doc="{execution_id, step_id, step_name, error} — a durable "
                    "workflow step failed after its retries",
    ),
    "workflow.step.skipped": EventSpec(
        kind="notify",
        payload_doc="{execution_id, step_name} — a workflow step's when "
                    "condition was false, so the step was skipped",
    ),
}
