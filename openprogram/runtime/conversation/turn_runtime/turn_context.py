"""Turn-scoped context bindings — pipeline step 3 (dispatcher-split).

Attach Runtime and Context to the session's GraphStore. Agent methods,
managed source functions and legacy entries record into the same DAG.
The ``_current_runtime`` ContextVar shares the Runtime with nested calls.

``TurnBindings.bind`` sets every per-turn ContextVar (session id, turn
id, worktree cwd, GraphStore, DAG runtime), installs the session-scoped
deferred-tool set and optionally snapshots the project auto-commit baseline.
``release`` resets the tokens — the caller runs it in a ``finally`` so
success, exception and early-return paths all unwind identically.
"""
from __future__ import annotations

import logging
from typing import Optional, TYPE_CHECKING

from openprogram.runtime.execution.run_control import (
    get_current_execution_id as _get_execution_id,
    get_current_session_id as _get_session_id,
    reset_current_execution_id as _reset_execution_id,
    reset_current_session_id as _reset_session_id,
    set_current_execution_id as _set_execution_id,
    set_current_session_id as _set_session_id,
)

if TYPE_CHECKING:
    from openprogram.runtime.agent.turns.request import TurnRequest

_log = logging.getLogger(__name__)


def _unavailable_runtime(error, *, model: str = "unavailable", provider=None):
    """Defer model setup failure while retaining non-model Runtime APIs."""
    from openprogram.runtime.agent.runtime import Runtime

    class UnavailableRuntime(Runtime):
        def exec(self, *args, **kwargs):
            raise self.setup_error

        async def async_exec(self, *args, **kwargs):
            raise self.setup_error

    unavailable = UnavailableRuntime(model="unavailable")
    unavailable.model = model
    unavailable.setup_error = error
    unavailable.provider_id = provider
    return unavailable


def _job_worktree(manager):
    """The active worktree of the job this turn runs for, if it has one.

    A job with ``worktree_id`` binds it before the turn starts
    (``production_driver/execution.py``); the turn keeps that binding
    instead of replacing it with the branch's or the project's folder."""
    try:
        from openprogram.runtime.jobs.runner.shared import _current_job_id
        job_id = _current_job_id.get()
    except Exception:
        return None
    if not job_id:
        return None
    from openprogram.state.worktree.store import find_for_job
    from openprogram.state.worktree.types import WorktreeStatus
    wt = find_for_job(job_id)
    return wt if wt is not None and wt.status == WorktreeStatus.ACTIVE else None


def sandbox_override_for_turn(req: "TurnRequest", db) -> Optional[bool]:
    """Resolve the same sandbox switch before and during a turn binding."""
    from openprogram.runtime.conversation.session_settings.session_config import (
        SessionRunConfig, load_session_run_config, resolve_branch_settings,
        sandbox_override_from_config,
    )
    if getattr(req, "sandbox_config_frozen", False) or getattr(req, "sandbox_enabled", None) is not None:
        sandbox_config = SessionRunConfig(sandbox_enabled=req.sandbox_enabled)
    elif getattr(req, "branch_id", None):
        # The turn's own branch, read through the one resolver.
        settings = resolve_branch_settings(
            req.session_id, req.branch_id, row=db.get_session(req.session_id) or {})
        sandbox_config = SessionRunConfig(sandbox_enabled=settings.config.sandbox_enabled)
    else:
        sandbox_config = load_session_run_config(req.session_id)
    return sandbox_override_from_config(sandbox_config, req.session_id)


def worktree_for_turn(req: "TurnRequest"):
    """A job's isolated worktree takes precedence over its conversation branch."""
    from openprogram.state.worktree.manager import get_manager

    manager = get_manager()
    job = _job_worktree(manager)
    if job is not None:
        return job
    branch = getattr(req, "branch_id", None)
    if branch:
        return manager.find_active_for_session(req.session_id, branch)
    return manager.find_active_for_session(req.session_id)


class TurnBindings:
    """Holds the ContextVar tokens for one turn, plus the project baseline."""

    def __init__(self) -> None:
        self.project_baseline = None
        self._runtime_token = None
        self._context_binding = None
        self._call_id_token = None
        self._store_token = None
        self._turn_id_token = None
        self._worktree_token = None
        self._session_id_token = None
        self._turn_request_token = None
        self._render_range_token = None
        self._surface_token = None
        self._sandbox_token = None
        self._environment_token = None
        self._req_session_id: Optional[str] = None
        self._execution_id_token = None
        self._open_applications_token = None
        self._tool_default_token = None
        self._egress_domains_token = None

    @classmethod
    def bind(
        cls,
        *,
        req: "TurnRequest",
        assistant_msg_id: str,
        db,
        snapshot_project_baseline: bool = True,
    ) -> "TurnBindings":
        self = cls()
        self._req_session_id = req.session_id
        # Resolve before binding ContextVars: a missing owning branch fails
        # without falling back to another branch or leaving partial bindings.
        sandbox_override = sandbox_override_for_turn(req, db)
        # A normal foreground turn has no outer execution owner. Bind its
        # assistant reply id so every question emitted during this turn is
        # cancellable by exact execution identity. An outer job/subprocess
        # already owns the context and must remain authoritative.
        if not _get_execution_id():
            self._execution_id_token = _set_execution_id(assistant_msg_id)
        # Critical: we use ``create_runtime`` with the chat's selected model
        # (real provider) instead
        # of a stub. Agent method's _inject_runtime would otherwise
        # pick up our stub and any ``runtime.exec`` inside the function
        # body would return whatever the stub's ``call`` does (a fixed
        # string or empty) rather than actually calling an LLM. If
        # runtime construction fails, internal model calls retain that
        # error rather than auto-detecting a different provider.
        from openprogram.state.store import (
            SessionNodeWriter as _GraphStore,
            _store as _store_var,
            _current_turn_id as _turn_id_var,
        )
        from openprogram.runtime.agent.scopes.state import (
            _current_runtime as _current_runtime_var,
            _render_range_override as _render_range_var,
        )
        # Tag this turn so file-mutating tools can attribute backups to
        # the right assistant message via checkpoint.helpers.
        self._turn_id_token = _turn_id_var.set(assistant_msg_id)
        # The execution context an inner AgentSession inherits. A program
        # spawned from this turn derives its own request from this one, so
        # its tools carry the same authority, source and permission mode
        # rather than running ungated (see turn_request_context).
        from openprogram.runtime.agent.turns.request import set_turn_request
        self._turn_request_token = set_turn_request(req)
        from openprogram.runtime.agent.tool_defaults import _host_default_toolset
        self._tool_default_token = _host_default_toolset.set("full")
        # The session half of the pair every collaboration tool reads
        # (agent, send_message, todo, worktree_*, read_conversation).
        # Their error text already promises "the dispatcher sets the
        # session + turn ContextVars on entry", and until now only the
        # turn half was true here: the session id was bound by whichever
        # entry point happened to run the turn. A new thread starts with
        # empty ContextVars, so the paths that call process_user_turn off
        # their own thread (the job runner's follow-up, merge, the CLI
        # /goal turn) left it unbound and every one of those tools failed
        # with "no active parent turn".
        #
        # Fill in only when nothing is bound. An entry point that binds
        # the id for a scope WIDER than the turn (webui exec thread, task
        # runner worker, channel adapter) stays in charge of it, so a
        # nested turn for another session cannot repoint the cancel hook
        # or runtime.ask at a session that registered no turn token.
        if _get_session_id() is None:
            self._session_id_token = _set_session_id(req.session_id)
        # Bind the session's active agent worktree (if any) to the
        # _current_worktree_path ContextVar for the duration of this turn.
        # bash / edit / write / read consult that var to default their cwd
        # to the worktree root. The binding is per-turn so a worktree
        # created mid-turn is picked up by the next turn entry — within
        # the same turn the tool that ran worktree_create also calls
        # set_worktree explicitly so the rest of that turn sees it.
        # Bind the session's environment (the machine its project is on)
        # so every tool in this turn runs where the project is. A machine
        # that was removed, switched off or lost its shell binds nothing:
        # the backend lookup then reports it instead of silently running
        # locally.
        _env = None
        try:
            from openprogram.host.machines import (
                MachineError as _EnvError,
                bind_turn_environment,
                resolve_for_session,
            )
            try:
                _env = resolve_for_session(req.session_id)
            except _EnvError:
                _env = None
            if _env is not None:
                self._environment_token = bind_turn_environment(_env)
        except Exception:
            self._environment_token = None
        try:
            from openprogram.state.worktree.context import set_worktree as _set_wt
            _active_wt = worktree_for_turn(req)
            if _env is not None and _env.remote_files:
                # The project's folder is on that machine: its tools start
                # there, at the project's path on the machine.
                from openprogram.runtime.conversation.session_settings.workdir import remote_project_folder
                self._worktree_token = _set_wt(remote_project_folder(req.session_id))
            elif _active_wt is not None:
                self._worktree_token = _set_wt(_active_wt.worktree_path)
            else:
                # No explicit worktree → default this turn's tool cwd to the
                # session's bound (non-default) project path. Resolved fresh
                # every turn, so a mid-chat set_session_project takes effect
                # on the next turn without moving the session repo.
                from openprogram.runtime.conversation.session_settings.workdir import project_workdir_for
                _proj_wd = project_workdir_for(req.session_id)
                if _proj_wd is not None:
                    self._worktree_token = _set_wt(str(_proj_wd))
        except Exception:
            self._worktree_token = None
        # Deferred tools need no binding: each request reads what its own
        # messages loaded (``programs.loaded_tools``).
        from openprogram.runtime import program_host
        programs = program_host.host()
        # Exposure tiers: an application open in a window for this session
        # has its deferred entries resident for the session's requests.
        try:
            open_ids = programs.open_application_ids(req.session_id)
        except Exception:
            _log.debug("could not read the session's open applications", exc_info=True)
            open_ids = set()
        self._open_applications_token = programs.install_open_applications(open_ids)

        # Project auto-commit (entity layer): snapshot which paths are
        # already dirty in the session's bound project BEFORE the agent
        # touches anything, so the turn-end commit can tell the user's
        # uncommitted work apart from the agent's edits (Strategy A). None
        # when disabled / ad-hoc session. Best-effort — never blocks a turn.
        # Continuation must not re-snapshot: auto-init can commit a
        # not-yet-git project, and a second snapshot treats post-pause
        # agent dirt as the user's.
        if snapshot_project_baseline:
            try:
                from openprogram.state import project_commit as _pc
                self.project_baseline = _pc.snapshot_baseline(req.session_id)
            except Exception:
                self.project_baseline = None
        else:
            self.project_baseline = None
        # Expose the GraphStore via ContextVar so deep code (Runtime.exec,
        # ask_user, Agent method decorator, and the file-checkpoint
        # helper behind write/edit/apply_patch) writes land in the same DAG
        # without threading the store through every layer.
        #
        # Bound BEFORE — and independently of — the DAG runtime below. It
        # used to live inside that try, so a create_runtime() failure (no
        # provider configured, or an exhausted auth pool, which is routine
        # when the chat runtime is a different provider entirely) left
        # _store unbound for the whole turn. checkpoint_before_edit needs
        # _store AND _current_turn_id, so it silently no-op'd: no
        # file-undo/, hence no per-turn file list, no diff, no undo.
        # The store needs a session, not a provider — so it binds regardless.
        from openprogram.runtime.context import Context
        ambient = Context.current()
        writer = (ambient.store if ambient is not None and ambient.store is not None
                  else _GraphStore(db, req.session_id))
        self._store_token = _store_var.set(writer)
        from openprogram.runtime.context.scope import _call_id
        self._call_id_token = _call_id.set(assistant_msg_id)
        active = (ambient if ambient is not None else Context()).derive(
            store=writer, call_id=assistant_msg_id)
        self._context_binding = active.bind()
        self._context_binding.__enter__()
        model = None
        try:
            from openprogram.runtime.agent.runtime.factory import create_runtime as _create_rt
            from openprogram.runtime.conversation import turn_runtime as dispatcher
            from openprogram.runtime.conversation.session_settings.session_model import (
                ensure_session_chat_model, read_session_chat_model, override_string, settle_auto_model,
            )
            from openprogram.runtime.conversation.turn_runtime.loop_runner import turn_backup_models

            profile = (req.profile_snapshot if req.profile_snapshot is not None
                       else dispatcher._load_agent_profile(req.agent_id))
            override = req.model_override
            if not override:
                if req.profile_snapshot is not None:
                    provider, model_id = read_session_chat_model(req.session_id)
                else:
                    provider, model_id = ensure_session_chat_model(
                        req.session_id, req.agent_id,
                    )
                override = override_string(provider, model_id)
                if override:
                    req.model_override = override
            from openprogram.runtime.harness_link import runs_in_harness
            override = settle_auto_model(req, override)
            if runs_in_harness(req):
                model = None
            else:
                # Nested model calls must honour the same selection as the chat
                # loop, not auto-detect a separately authenticated default provider.
                model = dispatcher._resolve_model(profile, override)
                req.model_override = f"{model.provider}/{model.id}"
                _dag_runtime = _create_rt(provider=model.provider, model=model.id)
                _dag_runtime.backup_models = turn_backup_models(req, model)
                self._runtime_token = _current_runtime_var.set(_dag_runtime)
        except Exception as exc:
            # Preserve the setup error until an internal model call needs it.
            # Leaving this unbound would select an unrelated global provider,
            # or inherit another turn's runtime. Non-model tools still work.
            # Runtime parses colons in constructor model strings. Tagged
            # local models must not trigger a second provider lookup here.
            unavailable = _unavailable_runtime(
                exc, model=req.model_override or "unavailable",
                provider=model.provider if model is not None else None,
            )
            self._runtime_token = _current_runtime_var.set(unavailable)
            _log.debug("nested runtime unavailable for selected turn model", exc_info=True)
        self._render_range_token = _render_range_var.set(req.render_range)
        from openprogram.runtime.conversation.surface_context import bind as _bind_surface
        self._surface_token = _bind_surface(req.surface_context)
        # Freeze the effective SandboxPolicy for this turn. Nested
        # (subagent) binds inherit and cannot relax the parent snapshot.
        try:
            from openprogram.host.sandbox import bind_turn_policy
            # The host sandbox governs host paths only. An SSH or Docker
            # environment is its own boundary, so it runs unsandboxed.
            self._sandbox_token = bind_turn_policy(
                False if _env is not None and not _env.is_local
                else sandbox_override,
            )
        except Exception:
            self._sandbox_token = None
        _egress_db_exists = False
        try:
            _auth = req.authority if isinstance(getattr(req, "authority", None), dict) else {}
            _org_id = _auth.get("org_id") if isinstance(_auth.get("org_id"), str) and _auth.get("org_id") else None
            _ws_id = _auth.get("workspace_id") if isinstance(_auth.get("workspace_id"), str) and _auth.get("workspace_id") else None
            _proj_id = getattr(req, "project_id", None) or (
                _auth.get("project_id") if isinstance(_auth.get("project_id"), str) and _auth.get("project_id") else None
            )
            if _proj_id is None and getattr(req, "session_id", None):
                from openprogram.runtime.execution.projections.public import project_id_for_session

                _cand_proj = project_id_for_session(req.session_id)
                if _cand_proj and _cand_proj != "default":
                    _proj_id = _cand_proj
            if _org_id or _ws_id or _proj_id:
                from openprogram.state import org_hierarchy
                from openprogram.state.paths import get_state_dir
                from openprogram.state.relational import configured_relational_dialect

                _egress_db_exists = (
                    org_hierarchy._DEFAULT_HIERARCHY is not None
                    or configured_relational_dialect() == "postgres"
                    or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
                )
                if _egress_db_exists:
                    store = org_hierarchy.get_org_hierarchy_store()
                    eff_proj = None
                    if _proj_id:
                        proj_rec = store.get_project(str(_proj_id))
                        if proj_rec is not None and (_ws_id is None or proj_rec.workspace_id == _ws_id):
                            eff_proj = str(_proj_id)
                    eff_policy = store.resolve_policy(
                        org_id=_org_id,
                        workspace_id=_ws_id,
                        project_id=eff_proj,
                    )
                    if eff_policy.egress_allowed_domains is not None:
                        from openprogram.host.security.url_policy import (
                            current_egress_allowed_domains,
                            set_egress_allowed_domains,
                        )

                        cur_domains = current_egress_allowed_domains()
                        if cur_domains is not None:
                            cur_set = set(cur_domains)
                            new_domains = tuple(
                                d for d in eff_policy.egress_allowed_domains if d.lower() in cur_set or "*" in cur_set
                            )
                        else:
                            new_domains = eff_policy.egress_allowed_domains
                        self._egress_domains_token = set_egress_allowed_domains(new_domains)
        except Exception:
            if _egress_db_exists:
                from openprogram.host.security.url_policy import set_egress_allowed_domains

                self._egress_domains_token = set_egress_allowed_domains(())
            else:
                self._egress_domains_token = None
        return self

    def release(self, *, suspended: bool = False) -> None:
        """Reset every ContextVar bound by :meth:`bind`.

        ``suspended`` means the execution handed off at a durable wait (an
        approval) and resumes in a new frame of the same turn, so its Web
        Use sessions are kept for that frame instead of released.

        Guarded because attach may have silently failed (no provider
        configured). ValueError is what ContextVar.reset raises when the
        token came from a different context — the only failure worth
        tolerating here.
        """
        from openprogram.state.store import (
            _store as _store_var,
            _current_turn_id as _turn_id_var,
        )
        from openprogram.runtime.agent.scopes.state import (
            _current_runtime as _current_runtime_var,
            _render_range_override as _render_range_var,
        )
        def _safe_reset(fn, *args) -> None:
            try:
                fn(*args)
            except ValueError:
                _log.debug(
                    "context var teardown ran in a foreign context for session %s",
                    self._req_session_id, exc_info=True,
                )

        from openprogram.runtime import program_host
        if self._open_applications_token is not None:
            _safe_reset(program_host.host().reset_open_applications, self._open_applications_token)
        if self._surface_token is not None:
            from openprogram.runtime.conversation.surface_context import (
                current as _current_surface,
                release_bindings as _release_surface_bindings,
                reset as _reset_surface,
            )
            _safe_reset(_release_surface_bindings, _current_surface())
            _safe_reset(_reset_surface, self._surface_token)
        if self._context_binding is not None:
            _safe_reset(self._context_binding.__exit__, None, None, None)
            self._context_binding = None
        if self._call_id_token is not None:
            from openprogram.runtime.context.scope import _call_id
            _safe_reset(_call_id.reset, self._call_id_token)
            self._call_id_token = None
        if self._runtime_token is not None:
            _safe_reset(_current_runtime_var.reset, self._runtime_token)
        if self._store_token is not None:
            _safe_reset(_store_var.reset, self._store_token)
        if self._turn_id_token is not None:
            _safe_reset(_turn_id_var.reset, self._turn_id_token)
        if self._turn_request_token is not None:
            from openprogram.runtime.agent.turns.request import reset_turn_request
            _safe_reset(reset_turn_request, self._turn_request_token)
        if self._tool_default_token is not None:
            from openprogram.runtime.agent.tool_defaults import _host_default_toolset
            _safe_reset(_host_default_toolset.reset, self._tool_default_token)
            self._tool_default_token = None
        if self._render_range_token is not None:
            _safe_reset(_render_range_var.reset, self._render_range_token)
        if self._session_id_token is not None:
            _safe_reset(_reset_session_id, self._session_id_token)
        if self._execution_id_token is not None:
            _safe_reset(_reset_execution_id, self._execution_id_token)
        if self._worktree_token is not None:
            from openprogram.state.worktree.context import reset_worktree
            _safe_reset(reset_worktree, self._worktree_token)
        if self._sandbox_token is not None:
            from openprogram.host.sandbox import reset_turn_policy
            _safe_reset(reset_turn_policy, self._sandbox_token)
        if self._environment_token is not None:
            from openprogram.host.machines import reset_turn_environment
            _safe_reset(reset_turn_environment, self._environment_token)
        if self._egress_domains_token is not None:
            from openprogram.host.security.url_policy import reset_egress_allowed_domains
            _safe_reset(reset_egress_allowed_domains, self._egress_domains_token)
            self._egress_domains_token = None
