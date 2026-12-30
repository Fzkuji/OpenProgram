"""The one function that decides whether a well-formed tool call runs.

Design: docs/reference/design/runtime/security/permission-decision.html
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
import fnmatch
from itertools import chain
import logging
import os
from typing import Any

from openprogram.runtime.permissions import found_addresses, identity, refusal, site_rules, tool_profiles
from openprogram.runtime.permissions.modes import auto_review_by_model
from openprogram.runtime.permissions.refusal import Decision

_log = logging.getLogger(__name__)

# A turn request: the conversation package's ``TurnRequest`` or any object
# with its fields. Permission code reads the fields; it never imports it.
TurnRequest = Any


def _session_poll(name: str, args: dict | None) -> bool:
    """write_stdin that only waits for output or sends Ctrl-C to the agent's own command."""
    if name != "write_stdin" or not isinstance(args, dict):
        return False
    return str(args.get("chars") or "") in {"", "\x03"}


def sends_on_behalf(name: str) -> bool:
    """A tool that puts something in front of other people for the user: an
    MCP tool the adapter marked (send_email, chat.postMessage, create_comment)."""
    from openprogram.runtime import program_host

    found = program_host.host().get(name) if program_host.loaded() else None
    if found is None:
        for candidate in tool_profiles.dispatch_tools() or ():
            if getattr(candidate, "name", None) == name:
                found = candidate
                break
    if found is None:
        found = program_host.host().get(name)
    return bool(getattr(found, "_sends_on_behalf", False))


def _held_outbound(name: str, req) -> bool:
    """The Agent holds what it sends as a draft the user approves."""
    if not sends_on_behalf(name):
        return False
    # A trial runs the draft it was started from, which may not be saved yet.
    snapshot = getattr(req, "profile_snapshot", None)
    if isinstance(snapshot, dict) and snapshot.get("hold_outbound") is True:
        return True
    from openprogram.runtime.permissions.session_facts import facts
    return facts().holds_outbound(getattr(req, "agent_id", None) or "main")


def one_shot_approval(name: str, args: dict | None) -> bool:
    """Calls whose approval covers this request only and never becomes an allow rule.

    Each message an Agent sends for the user is approved alone: approving one
    draft never approves the next.
    """
    return sends_on_behalf(name)


def kept_rules(name: str, args: dict, rules=None, *, agent_tool: Any = None) -> list[str]:
    """The allow rules a yes to this call can be kept as, for the conversation or the
    project, beside those ``rules`` hold. Empty when a yes covers this call only: a
    call rated critical, a message sent for the user, a call no rule can name."""
    from openprogram.runtime.permissions.auto_mode.risk_tier import assess_tool_risk
    from openprogram.runtime.permissions.rule import rules_for_yes
    if not isinstance(args, dict):
        return []
    unwrapped = tool_profiles.unwrap_proxy(name, args)
    if unwrapped is not None:
        return kept_rules(unwrapped[1], unwrapped[2], rules, agent_tool=unwrapped[0])
    if one_shot_approval(name, args) or assess_tool_risk(name, args, agent_tool=agent_tool).tier == "critical":
        return []
    return rules_for_yes(name, args, [raw for behavior, raw in rules_for_tool(rules, name) if behavior == "allow"])


# A screen is granted whole, once: what the target's provider asks about
# (an application, the whole screen, the user's own browser), with everything
# done in it (clicks, typing, page scripts). In the modes that ask, the first
# touch asks until an allow rule (this conversation or the project) names it.
# Bypass runs it. Auto reviews the first call to it and lets that review stand
# for the conversation (``app_grants``). A call the provider asks nothing about
# (listing applications, the guide, a machine that was set up) skips all of
# this, and the conversation's own Pages have their grant. A tool that
# operates screens says so with a profile that answers ``approval``.
# Audited when one of these runs in a turn with no one at the keyboard.
_DELEGATED_SOURCES = {"agent_spawn", "cron", "scheduler", "mcp"}


def _screen_profile(tool_name: str) -> tool_profiles.ToolProfile | None:
    """The profile of a tool that operates screens, granted whole and once; ``None`` for any other."""
    found = tool_profiles.profile(tool_name)
    return found if found is not None and found.approval is not None else None


def keeps_screen_review(tool_name: str) -> bool:
    """Whether Auto's allowing review of one call stands for the screen it operates."""
    return _screen_profile(tool_name) is not None


_TOOL_NAME_ALIASES: dict[str, str] = {
    "read_file": "read",
    "write_file": "write",
    "edit_file": "edit",
}


def _mcp_name_variants(tool_name: str) -> tuple[str, ...]:
    """Return canonical + ``mcp__``-prefixed name variants for an MCP tool, else ``(tool_name,)``."""
    from openprogram.runtime.security.taint import is_mcp_tool, mcp_raw_tool_name, mcp_server_name

    if not is_mcp_tool(tool_name):
        return (tool_name,)
    variants: list[str] = [tool_name]
    if tool_name.startswith("mcp__"):
        native = tool_name[5:]
        if native and native not in variants:
            variants.append(native)
    else:
        prefixed = f"mcp__{tool_name}"
        if prefixed not in variants:
            variants.append(prefixed)
    srv = mcp_server_name(tool_name)
    raw = mcp_raw_tool_name(tool_name)
    if srv and raw:
        for cand in (f"{srv}__{raw}", f"mcp__{srv}__{raw}"):
            if cand not in variants:
                variants.append(cand)
    return tuple(variants)


def _tool_name_matches(rule_tool: str, tool_name: str) -> bool:
    """Match an exact tool name or a glob pattern such as ``mcp__slack__*`` or ``mcp__*``."""
    rule_tool = _TOOL_NAME_ALIASES.get(rule_tool, rule_tool)
    tool_name = _TOOL_NAME_ALIASES.get(tool_name, tool_name)
    if rule_tool == tool_name:
        return True
    candidates = (
        _mcp_name_variants(tool_name)
        if ("__" in tool_name or "__" in rule_tool)
        else (tool_name,)
    )
    has_glob = any(ch in rule_tool for ch in "*?[")
    for cand in candidates:
        if rule_tool == cand:
            return True
        if has_glob and fnmatch.fnmatchcase(cand, rule_tool):
            return True
    return False


def rules_for_tool(rules, tool_name: str) -> tuple[tuple[str, str], ...]:
    """The rules that can decide a call of ``tool_name``, as (behavior, rule) pairs in order.

    Only these take part in that call's decision (see match_rule), so an
    edit to the rules of other tools leaves the decision as it was.
    """
    if rules is None:
        return ()
    from openprogram.runtime.permissions.rule import parse_rule
    return tuple((behavior, raw) for behavior, ruleset in (("deny", rules.deny), ("ask", rules.ask),
                                                          ("allow", rules.allow))
                 for raw in ruleset if _tool_name_matches(parse_rule(raw).tool_name, tool_name))


def match_rule(rules, tool_name: str, args: dict, *, shell: str | None = None,
               session_id: str | None = None) -> tuple[str | None, str | None]:
    """The owner's rule that decides this call, as (verdict, rule text), or (None, None).

    deny > ask > allow; within each, rules run in the order they were merged.
    A command text is allowed when each of its commands only reads or is covered
    by an allow rule (``rule.allowed_by``).
    A deny or ask rule for a command holds when any command its text may run
    is one the rule names (``rule.holds_for``).
    ``shell`` is ``"posix"``, ``"powershell"`` or ``"cmd"`` when an outside agent runs
    the command there, whatever shell OpenProgram's own commands run in, and
    ``"windows"`` when it may run in any shell of Windows.
    ``session_id`` is the conversation whose own allow rule for a website
    answers an ask rule for that site (``site_rules``).
    """
    if rules is None:
        return None, None
    from openprogram.runtime.permissions.rule import (
        allowed_by, earlier_rule_keys, holds_for, is_command, parse_command, parse_rule, pattern_matches, rule_aliases,
    )
    command = isinstance(args, dict) and is_command(tool_name, args, shell)
    value = None  # 惰性求值：只在遇到 per-pattern 规则时解析参数
    aliases: tuple[str, ...] = ()
    earlier: tuple[str, ...] = ()
    pages, sites = True, None  # The addresses a page tool's call touches; ``pages`` is False for any other tool.
    # A deny rule for rm, mv or cp meets a command whose text hides what runs
    # and that may be one of them: asked about, not refused (as Codex does).
    unread = None
    for behavior, ruleset in (("deny", rules.deny), ("ask", rules.ask), ("allow", rules.allow)):
        if behavior == "ask" and unread is not None:
            return "ask", unread
        if behavior == "allow" and command:
            mine = [raw for raw in ruleset if _tool_name_matches(parse_rule(raw).tool_name, tool_name)]
            covering = allowed_by(mine, args, shell)
            return ("allow", covering[0]) if covering else (None, None)
        for raw in ruleset:
            rv = parse_rule(raw)
            if not _tool_name_matches(rv.tool_name, tool_name):
                continue
            if rv.pattern is None:
                return behavior, raw
            if command:
                holds = holds_for(rv.pattern, args, shell)
                if holds or (holds is None and behavior == "ask"):
                    return behavior, raw
                unread = raw if holds is None and unread is None else unread
                continue
            if pages and site_rules.is_domain(rv.pattern):
                sites = site_rules.sites_of(tool_name, args) if sites is None else sites
                pages = sites is not None
                if sites is not None:
                    answered = site_rules.allowed_in_conversation(session_id, tool_name) if behavior == "ask" else ()
                    if site_rules.matches(rv.pattern, sites, every=behavior == "allow", except_for=answered):
                        return behavior, raw
                    continue
            if value is None:
                value = parse_command(tool_name, args)
                aliases = rule_aliases(tool_name, args) if value is not None else ()
                earlier = earlier_rule_keys(tool_name, args) if value is not None else ()
            if behavior != "allow" and any(pattern_matches(rv.pattern, alias) for alias in aliases):
                return behavior, raw
            if value is not None and any(pattern_matches(rv.pattern, key, allow=(behavior == "allow"))
                                         for key in (value, *earlier)):
                return behavior, raw
    return None, None


#: A call as the rules read it: the tool, its arguments and the shell of its command (see :func:`match_rule`).
Judged = tuple[str, dict, str | None]


def _amounts_to(name: str, args: dict, shell: str | None = None) -> tuple[list[Judged], Iterator[Judged]]:
    """The calls that ``name`` with ``args`` amounts to: itself with the call it types or
    sets up, and ``read``, ``edit`` or ``write`` of each file those name."""
    from openprogram.runtime.permissions.file_safety import written_targets
    from openprogram.runtime.permissions.rule import files_named, is_command

    calls: list[Judged] = [(name, args, shell)]
    if (later := tool_profiles.later_call(name, args)) is not None:
        # Whatever program holds the terminal reads what is typed: on Windows it can be any shell.
        calls.append((*later, "windows" if os.name == "nt" and is_command(*later) else None))

    def files() -> Iterator[Judged]:
        seen = set()
        for tool, given, shell in calls:
            named = [("write", path) for path in written_targets(tool, given)]
            for use, path in dict.fromkeys(chain(named, files_named(given, shell) if is_command(tool, given) else ())):
                for judged in ("edit", "write") if use == "write" else ("read",):
                    if (judged, path) not in seen:
                        seen.add((judged, path))
                        yield judged, {"file_path": path}, None

    return calls, files()


def rule_for_call(rules, name: str, args: dict, *, shell: str | None = None,
                  session_id: str | None = None) -> tuple[str | None, str | None]:
    """The owner's rule that decides a call, as :func:`match_rule` gives it.

    An allow rule is read for the call's own name. A deny or ask rule also holds
    when it names a call this one amounts to, and of the files it touches when it
    names files: a rule about a whole tool (``write``) is about that tool alone. A
    word of a reading command may be no file, so a deny rule for ``read`` asks there.
    """
    if rules is None or not isinstance(args, dict):
        return match_rule(rules, name, args, shell=shell, session_id=session_id)
    from openprogram.runtime.permissions.modes import PermissionRules
    from openprogram.runtime.permissions.rule import parse_rule

    found = match_rule(rules, name, args, shell=shell, session_id=session_id)
    calls, files = _amounts_to(name, args, shell)
    on_files = PermissionRules(**{behavior: [
        raw for raw in getattr(rules, behavior) if (named := parse_rule(raw)).pattern is not None
        and any(_tool_name_matches(named.tool_name, tool) for tool in ("read", "edit", "write"))
    ] for behavior in ("deny", "ask")})
    for held, judged in ((rules, calls[1:]), (on_files, files if on_files.deny or on_files.ask else ())):
        for tool, given, shell in judged:
            if found[0] == "deny":
                return found
            verdict, rule = match_rule(held, tool, given, shell=shell, session_id=session_id)
            if verdict == "deny" and tool == "read":
                verdict = "ask"
            if verdict == "deny" or verdict == "ask" and found[0] != "ask":
                found = verdict, rule
    return found


def judged_names(name: str, args: dict) -> set[str]:
    """The tools whose rules can decide a call: its own, that of the call it runs, and those it amounts to."""
    calls, files = _amounts_to(name, args)
    return {*tool_profiles.call_names(name, args), *(tool for tool, _, _ in chain(calls, files))}


def explain_rules(rules, tool_name: str, args: dict) -> dict:
    """Dry-run rule evaluation: return matching rules and the winning decision."""
    from openprogram.runtime.permissions.modes import PermissionRules
    from openprogram.runtime.permissions.rule import allowed_by, is_command

    matches = []
    for decision in ("deny", "ask", "allow"):
        if decision == "allow" and is_command(tool_name, args):
            mine = [raw for _, raw in rules_for_tool(PermissionRules(allow=rules.allow), tool_name)]
            matches += [{"decision": decision, "rule": raw} for raw in allowed_by(mine, args)]
            continue
        for raw in getattr(rules, decision):
            single = PermissionRules(**{decision: [raw]})
            if rule_for_call(single, tool_name, args)[0] is not None:
                matches.append({"decision": decision, "rule": raw})
    winning, _rule = rule_for_call(rules, tool_name, args)
    return {
        "scope": "permission_rules",
        "tool": tool_name,
        "decision": winning or "unmatched",
        "matches": matches,
    }


def _files_are_remote() -> bool:
    """Whether the call's file tools act on another machine, whose paths mean nothing on this one."""
    from openprogram.host.machines import current_environment
    try:
        return bool(getattr(current_environment(), "remote_files", False))
    except Exception:  # noqa: BLE001 - no file is opened on a machine that cannot be used
        return False


def _audit_delegated_risky(tool_name: str, req: "TurnRequest") -> None:
    if tool_name in identity.RISKY_TOOLS and req.source in _DELEGATED_SOURCES:
        from openprogram.runtime.permissions.audit import log_delegated_risky_tool
        log_delegated_risky_tool(
            req.session_id or "", tool_name, req.source, req.authority_tier or "",
        )


def _app_grant_needed(screen: tool_profiles.ToolProfile, args) -> bool:
    """Whether the call's target asks the user before it is operated, as its provider says."""
    try:
        asked = screen.approval(args)
    except Exception:
        return True
    return asked is not None and bool(asked.shown)


def can_approve(req) -> bool:
    """Whether someone is there who may answer an approval card for this turn."""
    from openprogram.state.authority import has_capability, normalize_authority
    from openprogram.runtime.permissions.authority import owner_principal_id

    authority = normalize_authority(req)
    try:
        is_owner = authority.get("principal_id") == owner_principal_id()
    except Exception:
        is_owner = False
    if not (authority and is_owner and authority.get("authority_tier") == "owner"
            and has_capability(authority, "approval.request")):
        return False
    if asks_through_caller(req):
        # A foreground sub-agent: the owner waiting on it in the caller's
        # conversation answers its card (lifecycle.spawn_question_route).
        return True
    return authority.get("speaker_kind") == "owner" and authority.get("interaction") == "interactive"


def asks_through_caller(req) -> bool:
    """Whether this turn's questions are shown in the conversation of the turn that waits on it."""
    route = getattr(req, "asks_through", None)
    return (isinstance(route, dict) and bool(route.get("session_id"))
            and getattr(req, "source", None) == "agent_spawn")


def nobody_answers(req) -> bool:
    """Whether no person is behind this turn to answer a question it asks: a
    scheduled run, a check-in, a sub-agent or follow-up the runtime started, an
    MCP client. A person in a chat app is asked there, whatever their tier."""
    from openprogram.state.authority import normalize_authority

    authority = normalize_authority(req)
    return bool(authority) and authority.get("interaction") != "interactive" and (
        authority.get("speaker_kind") != "human")


def _page_surface(screen: tool_profiles.ToolProfile, args: dict) -> bool:
    """Whether the call stays inside the conversation's own Pages; a user's own browser never does."""
    try:
        return bool(screen.page_surface and screen.page_surface(args))
    except Exception:
        return False


def _resolved(screen: tool_profiles.ToolProfile, args) -> bool:
    """Whether the call's target resolves now. One that does not is never let
    through as asking nothing: dispatch resolves it again and may find it."""
    try:
        return bool(screen.resolves and screen.resolves(args))
    except Exception:
        return False


def surface_grant_applies(name: str, req, args) -> bool:
    """Whether the conversation's grant over its own browser Pages covers this call.
    A call on the Pages that its provider asks about (an upload) is reviewed alone."""
    screen = _screen_profile(name)
    if (screen is None or not isinstance(args, dict) or not _page_surface(screen, args)
            or _app_grant_needed(screen, args)):
        return False
    from openprogram.runtime.permissions.session_facts import facts
    return facts().browser_pages_available(getattr(req, "surface_context", None))


def _allow(layer: str, code: str, rule: str | None = None) -> Decision:
    return Decision("allow", code, layer, rule=rule)


def _deny(item: refusal.Refusal, rule: str | None = None) -> Decision:
    return Decision("deny", item.code, item.layer, refusal=item, rule=rule)


def _ask_or_nobody(agent_tool, req, args, code: str, layer: str, rule: str | None = None) -> Decision:
    """Ask, where there is someone to ask; otherwise refuse now, so no card is left waiting."""
    if can_approve(req):
        return Decision("ask", code, layer, rule=rule)
    if getattr(req, "run_note", None):
        # A run no one watches (``--print``): refused with the fixed note
        # that tells the model to go on without the call.
        return _deny(refusal.non_interactive(agent_tool.name, args, layer=layer, wanted=code),
                     rule=rule)
    if getattr(req, "source", None) == "agent_spawn":
        # A sub-agent nobody waits on (background, a delivered message):
        # refused now with what to do, never left waiting on a card.
        return _deny(refusal.helper_cannot_ask(agent_tool.name, args, layer=layer, wanted=code,
                                               mode=req.permission_mode, rule=rule), rule=rule)
    from openprogram.runtime.permissions.rule import rule_origin
    return _deny(refusal.no_one_to_approve(
        agent_tool.name, args, source=req.source, mode=req.permission_mode,
        wanted=code, layer=layer, rule=rule,
        origin=rule_origin(req.session_id, rule, "ask") if rule else "global settings",
        standalone_mcp=bool(getattr(agent_tool, "_openprogram_mcp_standalone", False)),
    ), rule=rule)


def _free_code(agent_tool, req, args, *, mode_override: str | None = None, shell: str | None = None) -> str | None:
    """Calls that need no decision in any mode, by the reason they need none."""
    name = agent_tool.name
    mode = mode_override or req.permission_mode
    screen = _screen_profile(name)
    if screen is not None and mode != "auto" and _app_grant_needed(screen, args):
        # Operating a screen asks on first touch in Ask and Plan, whichever target it names.
        return None
    if surface_grant_applies(name, req, args):
        return "SURFACE_GRANT"
    if _session_poll(name, args):
        # The command itself was approved when bash started it.
        return "SESSION_POLL"
    if (screen is not None and isinstance(args, dict) and _resolved(screen, args)
            and not _page_surface(screen, args) and not _app_grant_needed(screen, args)):
        # Listing applications or showing a guide touches no application, and
        # setting a machine up was the consent to operate it. The conversation's
        # Pages are left to their own grant above: without Pages they ask.
        return "APP_GRANT_FREE"
    if req.source in {"cron", "scheduler"} and name in identity.SCHEDULED_MEMORY_TOOLS:
        return "SCHEDULED_MEMORY"
    from openprogram.runtime.permissions.auto_mode.classifier import safe_call
    if safe_call(name, args, shell):
        return "SAFE_TOOL"
    return None


_TAINT_ESCALATED_ALLOW_TOOLS = frozenset({"web_fetch", "send_file", "chat_send", "send_message"})
#: Of those, the ones that only read: reviewed in Auto. Sending on the person's behalf is asked about.
_TAINT_REVIEWED_TOOLS = frozenset({"web_fetch"})


def _session_taint_if_active(session_id: str | None):
    """Read session taint without initializing an empty SQLite ledger when none exists."""
    from openprogram.runtime.security.taint import TaintSummary, _SESSIONS, session_taint
    from openprogram.state.safeguards.taint_ledger import has_taint_ledger_store

    if not session_id:
        return TaintSummary()
    sid = str(session_id)
    if sid not in _SESSIONS and not has_taint_ledger_store():
        return TaintSummary()
    return session_taint(sid)


def _mode_decision(agent_tool, req, args, *, mode_override: str | None = None, shell: str | None = None) -> Decision:
    name = agent_tool.name
    mode = mode_override or req.permission_mode
    if mode == "bypass":
        _audit_delegated_risky(name, req)
        return _allow("mode", "MODE_UNRESTRICTED")
    if mode == "plan" and name == "exit_plan_mode":
        return _ask_or_nobody(agent_tool, req, args, "PLAN_EXIT", "mode")
    if name == "exit_plan_mode":
        # In the array in every mode (the array does not follow the mode);
        # outside Plan mode there is no plan to leave.
        return _deny(refusal.not_in_plan(name, args))
    free = _free_code(agent_tool, req, args, mode_override=mode, shell=shell)
    if free == "SAFE_TOOL" and mode == "auto" and name in _TAINT_ESCALATED_ALLOW_TOOLS:
        if _session_taint_if_active(getattr(req, "session_id", None)).suspicious:
            if name in _TAINT_REVIEWED_TOOLS and auto_review_by_model():
                # A fetch after suspicious input is reviewed, with the taint in front
                # of the reviewer, not put to the person: a conversation that reads
                # the web would otherwise ask about every page after the first.
                return Decision("auto", "AUTO_CLASSIFY", "mode")
            return _ask_or_nobody(agent_tool, req, args, "TAINT_ESCALATION", "mode")
    if free:
        return _allow("mode", free)
    if mode == "acceptEdits" and getattr(agent_tool, "_accept_edits_safe", False) and identity.path_is_safe(name, args, req):
        return _allow("mode", "SAFE_EDIT")
    if mode == "auto":
        if _screen_profile(name) is not None:
            from openprogram.runtime.permissions.auto_mode import app_grants
            if app_grants.held(req, name, args):
                return _allow("mode", "AUTO_APP_GRANT")
        from openprogram.runtime.permissions.auto_mode.risk_tier import assess_tool_risk

        taint = _session_taint_if_active(getattr(req, "session_id", None))
        assessment = assess_tool_risk(name, args, agent_tool=agent_tool, req=req, taint=taint)
        if assessment.escalation == "ask":
            reason_code = "TAINT_ESCALATION" if assessment.tainted else "AUTO_HIGH_RISK"
            return _ask_or_nobody(agent_tool, req, args, reason_code, "mode")
        if assessment.fast_allow:
            return _allow("mode", "AUTO_LOW_RISK")
        if auto_review_by_model():
            return Decision("auto", "AUTO_CLASSIFY", "mode")
        # Rules alone, no model call. A known-dangerous call asks; a call asks when
        # a file it writes is protected or outside the working directories; the rest runs
        # (Sandbox, when on, still holds it to the workspace and off the network).
        if assessment.tier == "high":
            return _ask_or_nobody(agent_tool, req, args, "AUTO_HIGH_RISK", "mode")
        if not identity.path_is_safe(name, args, req):
            return _ask_or_nobody(agent_tool, req, args, "AUTO_OUTSIDE_WORKSPACE", "mode")
        return _allow("mode", "AUTO_RULES")
    return _ask_or_nobody(agent_tool, req, args, "MODE_APPROVAL", "mode")


def _is_local_owner(req) -> bool:
    """Whether ``req`` carries the local owner's authority."""
    from openprogram.state.authority import normalize_authority
    from openprogram.runtime.permissions.authority import owner_principal_id

    authority = normalize_authority(req)
    if not authority or authority.get("authority_tier") != "owner":
        return False
    try:
        return authority.get("principal_id") == owner_principal_id()
    except Exception:
        return False


def _org_hierarchy_configured() -> bool:
    """Return True when the organization hierarchy store is initialized or persisted."""
    from openprogram.state import org_hierarchy
    from openprogram.state.paths import get_state_dir
    from openprogram.state.relational import configured_relational_dialect

    return (
        org_hierarchy._DEFAULT_HIERARCHY is not None
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
    )


def _abac_configured() -> bool:
    """Return True when the ABAC policy store is initialized or persisted."""
    from openprogram.state import abac_policy
    from openprogram.state.paths import get_state_dir
    from openprogram.state.relational import configured_relational_dialect

    eng = abac_policy._DEFAULT_ENGINE
    if eng is not None and eng._store is not None:
        return True
    if configured_relational_dialect() == "postgres":
        return True
    db_path = eng._default_db_path() if eng is not None else (get_state_dir() / "audit" / "abac_policies.sqlite")
    return db_path.exists()


def _resolve_effective_org_policy(
    org_id: str | None,
    workspace_id: str | None,
    project_id: str | None,
):
    """Resolve cascading Org -> Workspace -> Project policy without creating an uninitialized store."""
    if not (org_id or workspace_id or project_id):
        return None
    if not _org_hierarchy_configured():
        return None
    from openprogram.state import org_hierarchy

    store = org_hierarchy.get_org_hierarchy_store()
    eff_proj = None
    if project_id and store.get_project(project_id) is not None:
        eff_proj = project_id
    return store.resolve_policy(
        org_id=org_id,
        workspace_id=workspace_id,
        project_id=eff_proj,
    )


def permission_decision(
    agent_tool,
    req,
    args: dict,
    *,
    runs: tool_profiles.NamedCall | None = None,
    _allowed_by: str | None = None,
    _shell: str | None = None,
    _seen: frozenset[str] = frozenset(),
) -> Decision:
    """One synchronous decision for both wait publication and execution.

    Auto classification runs only during execution. A malformed call never
    gets here: ``prechecks.call_problem`` sends it back to the model first.

    A call that runs another tool is known under all names in its chain. What
    refuses or asks about any hop holds, a rule that allows an outer hop with
    ``outer_allows=True`` allows the next hop, and the mode decides on the tool
    that will run. ``runs`` is that call for a tool that has no profile: one of
    an outside agent.
    """
    eff_shell = runs.shell if runs is not None else _shell
    own = _decide(agent_tool, req, args, allowed_by=_allowed_by, shell=eff_shell)
    other = runs or tool_profiles.named_call(agent_tool.name, args)
    by_mode = own.layer == "mode"
    if other is None or (own.outcome == "deny" and (not by_mode or own.code in {"PLAN_MODE_DENY", "PLAN_MODE_NOT_ACTIVE"})):
        return own
    next_name = getattr(other.tool, "name", "") or ""
    seen = _seen | {agent_tool.name}
    if not next_name or next_name in seen:
        return own
    # A hook may have rewritten what the call runs; the outer call holds that, and it is what runs.
    held = args.get(other.held_in) if isinstance(args, Mapping) else None
    next_args = {**other.arguments, **held} if isinstance(held, Mapping) else dict(other.arguments)
    next_allowed_by = (
        own.rule
        if (other.outer_allows and own.outcome == "allow" and own.layer == "rule")
        else None
    )
    what_runs = permission_decision(
        other.tool,
        req,
        next_args,
        _allowed_by=next_allowed_by,
        _shell=other.shell if other.shell is not None else eff_shell,
        _seen=seen,
    )
    if own.outcome == "ask" and not by_mode and what_runs.outcome != "deny":
        return own
    return what_runs


def _reads_for_a_task(name: str, args: Any, req: Any, found: Any) -> bool:
    """Whether a scheduled ``/research`` searches, or opens an address it found.

    Its owner saved it to do that, and nobody is there to approve page by page. The address must
    be the whole of one it read, so nothing of the conversation is added to it. In a conversation
    that holds a secret or suspicious text the firewall's question stays, as do its refusals and all rules."""
    task = getattr(req, "scheduled_task", None)
    if not isinstance(task, Mapping) or not task.get("command") or found.rule_id != "taint_untrusted_network_egress_ask":
        return False
    if name == "web_search":
        return found_addresses.unattended(req.session_id)
    return name == "web_fetch" and isinstance(args, Mapping) and found_addresses.found(req.session_id, str(args.get("url") or ""))


def _decide(agent_tool, req, args: dict, *, allowed_by: str | None = None, shell: str | None = None) -> Decision:
    """The decision on a call under its tool's own name. ``allowed_by`` is an allow rule it matched by
    another, ``shell`` the one its command runs in when that is an outside agent's."""
    name = agent_tool.name

    # 1. Identity. Never fires for the owner's own turns; a check-in keeps off
    # dangerous paths, and work from text the owner did not write off scripts and deletes.
    denied = identity.decide(agent_tool, req, args)
    if denied:
        return denied
    # 2. A reference the user registered read-only takes no write, in any mode.
    from openprogram.runtime.permissions.file_safety import read_only_reference_refusal
    read_only = read_only_reference_refusal(name, args, req)
    if read_only:
        return _deny(refusal.read_only_reference(name, args, read_only))

    from openprogram.runtime.security.taint import session_taint
    from openprogram.runtime.security.dataflow_firewall import evaluate_dataflow_firewall
    from openprogram.state.safeguards.taint_ledger import TaintSinkPolicy, resolve_taint_policy

    _req_sid = getattr(req, "session_id", None)
    _auth_ctx = getattr(req, "authority", None)
    _auth_map = _auth_ctx if isinstance(_auth_ctx, dict) else {}
    _ws_id = str(_auth_map.get("workspace_id") or getattr(req, "workspace_id", None) or "default")
    _org_id = _auth_map.get("org_id") or getattr(req, "org_id", None)

    # 3. The preset of the organization, its workspace or project: ``read_only`` refuses, and
    # ``workspace`` puts Auto and Bypass down to Manual and holds allow rules to safe files (step 11).
    _mode_override: str | None = None
    _org_configured = False
    try:
        _org_configured = _org_hierarchy_configured()
        _req_proj_id = getattr(req, "project_id", None) or _auth_map.get("project_id")
        if _org_configured and _req_proj_id is None and _req_sid:
            try:
                from openprogram.runtime.execution.projections.public import project_id_for_session

                _cand_proj = project_id_for_session(str(_req_sid))
                if _cand_proj and _cand_proj != "default":
                    _req_proj_id = _cand_proj
            except Exception:
                _req_proj_id = None
        _org_eff_policy = _resolve_effective_org_policy(
            _org_id if isinstance(_org_id, str) else None,
            _ws_id,
            str(_req_proj_id) if isinstance(_req_proj_id, str) and _req_proj_id else None,
        )
    except Exception:
        if not _org_configured and _is_local_owner(req):
            _log.debug("org policy evaluation skipped for unconfigured local owner", exc_info=True)
            _org_eff_policy = None
        else:
            return _deny(
                refusal.rule_deny(name, args, "org_policy_error", "Organization policy evaluation unavailable"),
                rule="org_policy_error",
            )
    _preset = getattr(_org_eff_policy, "permission_preset", None) if _org_eff_policy is not None else None
    if _preset == "read_only":
        from openprogram.runtime import program_host
        from openprogram.runtime.permissions.auto_mode.classifier import safe_call

        if not safe_call(name, args, shell) or "plan" in program_host.host().unsafe_in_for(name):
            return _deny(
                refusal.rule_deny(
                    name,
                    args,
                    "org_policy:read_only",
                    "Organization/workspace policy enforces read_only preset",
                ),
                rule="org_policy:read_only",
            )
    elif _preset == "workspace":
        if getattr(req, "permission_mode", None) in {"bypass", "auto"}:
            _mode_override = "ask"
    _effective_mode = _mode_override or getattr(req, "permission_mode", None)

    # Short-circuit taint firewall scanning when the effective taint policy is disabled.
    try:
        _taint_policy = resolve_taint_policy(
            org_id=_org_id if isinstance(_org_id, str) else None,
            workspace_id=_ws_id,
        )
    except Exception:
        _taint_policy = TaintSinkPolicy()
    _taint_summary = None
    _fw_decision = None
    if _taint_policy.enabled:
        _taint_summary = session_taint(_req_sid)
        _fw_decision = evaluate_dataflow_firewall(
            name,
            args,
            session_id=_req_sid,
            agent_tool=agent_tool,
            permission_mode=_effective_mode,
            workspace_id=_ws_id,
            org_id=_org_id if isinstance(_org_id, str) else None,
            taint=_taint_summary,
            policy=_taint_policy,
        )

    # 4. Declarative ABAC policies (fast-skip when unconfigured; fail closed when configured DB errors).
    _abac_has_db = False
    try:
        _abac_has_db = _abac_configured()
        if _abac_has_db:
            from openprogram.state.abac_policy import get_abac_policy_engine
            from openprogram.state.authority import _sanitize_groups

            _abac = get_abac_policy_engine()
            if _abac.has_active_policies():
                if _taint_summary is None:
                    _taint_summary = _session_taint_if_active(_req_sid)
                _abac_actor = {
                    "principal_id": _auth_map.get("principal_id") or getattr(req, "principal_id", None),
                    "workspace_id": _ws_id,
                    "org_id": _org_id,
                    "role": _auth_map.get("role") or _auth_map.get("authority_tier") or "owner",
                    "groups": list(_sanitize_groups(_auth_map.get("groups"))),
                    "source": getattr(req, "source", None),
                }
                _abac_res = {
                    "tool": name,
                    "args_keys": sorted(str(k) for k in args.keys()) if isinstance(args, dict) else [],
                    "args": dict(args) if isinstance(args, dict) else {},
                }
                _abac_dec = _abac.evaluate(
                    actor=_abac_actor,
                    action="tool:execute",
                    resource=_abac_res,
                    context={
                        "permission_mode": _effective_mode,
                        "session_id": _req_sid,
                        "remote_files": _files_are_remote(),
                        "taint": {
                            "tier": _taint_summary.tier,
                            "tainted": _taint_summary.tainted,
                            "suspicious": _taint_summary.suspicious,
                            "secret_bearing": _taint_summary.secret_bearing,
                            "sink": _fw_decision.sink if _fw_decision is not None else None,
                            "arg_matched": _fw_decision.arg_matched if _fw_decision is not None else False,
                        },
                    },
                    workspace_id=_ws_id,
                    org_id=_org_id if isinstance(_org_id, str) else None,
                )
                if _abac_dec.effect == "deny":
                    _rule_lbl = _abac_dec.matched_rule_name or _abac_dec.matched_rule_id or "abac"
                    return _deny(
                        refusal.rule_deny(name, args, _rule_lbl, _abac_dec.reason or "ABAC policy"),
                        rule=_abac_dec.matched_rule_id,
                    )
                if _abac_dec.effect == "require_approval":
                    _rule_lbl = _abac_dec.matched_rule_name or _abac_dec.matched_rule_id
                    return _ask_or_nobody(agent_tool, req, args, "ABAC_APPROVAL", "rule", _rule_lbl)
    except Exception:
        if not _abac_has_db and _is_local_owner(req):
            _log.debug("ABAC policy evaluation skipped for unconfigured local owner", exc_info=True)
        else:
            return _deny(
                refusal.rule_deny(name, args, "abac_error", "ABAC policy evaluation unavailable"),
                rule="abac_error",
            )

    # 5. Dataflow-Taint Firewall enforcement (active only when workspace/org policy is enabled).
    if _fw_decision is not None:
        if _fw_decision.action == "deny":
            return _deny(
                refusal.taint_firewall(
                    name,
                    args,
                    _fw_decision.reason,
                    sink=_fw_decision.sink or "unknown",
                    tier=_fw_decision.tier,
                ),
                rule=_fw_decision.rule_id,
            )
        if _fw_decision.action == "ask" and _effective_mode != "bypass" and not _reads_for_a_task(name, args, req, _fw_decision):
            # Bypass is the person saying not to be asked: what the firewall only asks
            # about runs there (and is audited); what it denies is denied in every mode.
            return _ask_or_nobody(
                agent_tool,
                req,
                args,
                "TAINT_FIREWALL_ASK",
                "rule",
                rule=_fw_decision.rule_id,
            )

    # 6. Per-workspace MCP supply-chain quarantine enforcement (skipped in off / audit_only modes).
    from openprogram.runtime.security.taint import mcp_raw_tool_name, mcp_server_name

    _mcp_srv = mcp_server_name(name, agent_tool)
    if _mcp_srv:
        from openprogram.state.safeguards.mcp_supply_chain import (
            get_mcp_supply_chain_store,
            has_mcp_supply_chain_store,
        )

        if has_mcp_supply_chain_store():
            _pin_store = get_mcp_supply_chain_store()
            if _pin_store.get_policy(_ws_id).mode not in {"off", "audit_only"}:
                _raw_mcp_tool = mcp_raw_tool_name(name, agent_tool)
                _ws_pin = _pin_store.get_pin(str(_mcp_srv), str(_raw_mcp_tool), workspace_id=_ws_id)
                if _ws_pin is not None and _ws_pin.status != "pinned":
                    return _deny(
                        refusal.rule_deny(
                            name,
                            args,
                            f"mcp_pin:{_ws_pin.status}",
                            _ws_pin.quarantine_reason or f"MCP tool is {_ws_pin.status} in workspace {_ws_id}",
                        ),
                        rule=f"mcp_pin:{_ws_pin.status}",
                    )

    # 7. The owner's deny rules. deny > ask > allow, read once.
    from openprogram.runtime.permissions.rule import rule_origin
    from openprogram.runtime import program_host
    _rules = getattr(req, "permission_rules", None)
    verdict, rule = rule_for_call(_rules, name, args, shell=shell, session_id=_req_sid)
    if verdict == "deny":
        return _deny(refusal.rule_deny(name, args, rule, rule_origin(req.session_id, rule, "deny")), rule=rule)
    # 8. Plan's read-only promise outranks the owner's ask and allow rules. The
    # tools stay in the array in every mode; the call is what is refused.
    if req.permission_mode == "plan":
        from openprogram.runtime.permissions.file_safety import written_targets

        _plan_profile = tool_profiles.profile(name)
        _writes_in_call = bool(written_targets(name, args)) or (
            _plan_profile is not None
            and _plan_profile.capability is not None
            and _plan_profile.capability(args if isinstance(args, dict) else {}) == "fs.write"
        )
        if "plan" in program_host.host().unsafe_in_for(name) or _writes_in_call:
            return _deny(refusal.plan(name, args))
    # 8.5 PreToolUse hook "ask" directive: routes to approval waits (fail-closed when
    # no approver is available) while remaining subordinate to Layers 1-8 denials.
    from openprogram.runtime.events.hook_protocol import active_hook_directive

    _hook_dir = active_hook_directive(name)
    if _hook_dir is not None and _hook_dir.decision == "ask":
        _hook_rule = _hook_dir.hook_name or "PreToolUse"
        return _ask_or_nobody(agent_tool, req, args, "HOOK_ASK", "hook", _hook_rule)
    # 9. The owner's ask rules.
    if verdict == "ask":
        code = "SITE_ASK" if site_rules.asks_about_site(name, rule) else "RULE_ASK"
        return _ask_or_nobody(agent_tool, req, args, code, "rule", rule)
    # A sign-in or payment page, when the owner's setting asks about those.
    if site_rules.sensitive_question(name, args, _rules, _req_sid):
        return _ask_or_nobody(agent_tool, req, args, "SITE_ASK", "rule")
    # 10. A message the Agent holds for approval.
    if _held_outbound(name, req):
        return _ask_or_nobody(agent_tool, req, args, "RULE_OUTBOUND_HOLD", "rule")
    # 11. The owner's allow rules (and PreToolUse hook "allow", strictly subordinate to
    # Layers 1-10 denies/plan/ask/holds, workspace mutation bounds, and sandbox).
    _hook_allowed = False
    if verdict is None and allowed_by is not None:
        verdict, rule = "allow", allowed_by
    if (
        verdict is None
        and _hook_dir is not None
        and _hook_dir.decision == "allow"
        and _effective_mode != "plan"
        and getattr(req, "permission_mode", None) != "plan"
        and name != "exit_plan_mode"
    ):
        verdict, rule, _hook_allowed = "allow", (_hook_dir.hook_name or "PreToolUse"), True
    if verdict == "allow":
        if _preset == "workspace":
            from openprogram.runtime.permissions.auto_mode.classifier import safe_call

            if not safe_call(name, args, shell) and not identity.path_is_safe(name, args, req):
                return _deny(
                    refusal.rule_deny(
                        name,
                        args,
                        "org_policy:workspace",
                        "Organization/workspace policy forbids out-of-workspace mutation",
                    ),
                    rule="org_policy:workspace",
                )
        _audit_delegated_risky(name, req)
        if _hook_allowed:
            return _allow("hook", "HOOK_ALLOW", rule)
        return _allow("rule", "RULE_ALLOW", rule)

    # 12. The mode.
    return _mode_decision(agent_tool, req, args, mode_override=_mode_override, shell=shell)
