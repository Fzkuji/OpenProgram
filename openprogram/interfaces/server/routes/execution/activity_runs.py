"""Read-only run listing and per-run events for Activity's second level.

Open windows read these again when told, not on a timer: on the
``execution.updated`` and ``job_status`` frames, on ``runs`` (a Job's
record or a conversation's topics changed: ``jobs/store.py``,
``conversation/topics.py``), on ``roster`` (what a helper used:
``models/usage/ledger.py``) and on ``work`` (a scheduled task's runs).
All but ``work`` are keyed by session id.
"""
from __future__ import annotations

import contextlib
from typing import Annotated

from fastapi import Query, Request
from fastapi.responses import JSONResponse

from openprogram.host._platform import changes

from . import lifecycle

changes.publish("runs", "roster")

MAX_PAGE = 100
_NOT_FOUND = {"error": "not_found"}
_NO_STORE = {"Cache-Control": "no-store"}


def _may_read(request: Request, session_id: str) -> bool:
    from openprogram.runtime.execution.authorization import ExecutionAuthorizationError, authorize_session_action
    from openprogram.runtime.execution.projections.public import project_id_for_session

    actor, bound_session = lifecycle._actor_and_session(request)
    if bound_session is not None and bound_session != session_id:
        return False
    try:
        authorize_session_action(actor, "execution.snapshot", {
            "project_id": project_id_for_session(session_id), "session_id": session_id,
        })
    except ExecutionAuthorizationError:
        return False
    return True


def _task_entries(session_id: str, task_id: str) -> list[dict] | None:
    """The task's kept runs, or None when it is not this conversation's task."""
    from openprogram.runtime.scheduler import service, task_runs

    from .conversation_work import task_belongs_to_session

    task = next((item for item in service.list_tasks() if str(item.get("id")) == task_id), None)
    if task is None or not task_belongs_to_session(task, session_id):
        return None
    return task_runs.recent(task_id)


def _jobs_of(session_id: str, runs):
    """The sub-agent Jobs a run and what it started may hold: the
    conversation's own, and those of the conversations its sub-agents run in."""
    from openprogram.runtime.jobs.store import stored_jobs

    def jobs_of(link) -> list:
        with runs.reading():
            started = [runs.record(key).session_id for key in runs.under(link.record.execution_id)] \
                if link is not None else runs.sessions()
        return [job for found in dict.fromkeys([session_id, *started]) for job in stored_jobs(found).jobs]

    return jobs_of


def _roster_jobs(session_id: str, runs) -> tuple[list[str], dict[str, str], dict]:
    """The members still going, the helpers the conversation's runs started
    themselves (each with the run it is under), and the Jobs of both: a
    Job is kept by the conversation its helper runs in (``JobAgentInputV1.to_job``),
    so the conversation's own Jobs and those of the conversations they ran in."""
    from openprogram.runtime.execution.projections.session_executions import sub_agents_over
    from openprogram.runtime.jobs.store import stored_jobs

    with runs.reading():
        going = runs.still_open()
        started = {key: runs.root_of(key) for key in runs.sub_agents() if len(sub_agents_over(runs, key)) == 1}
        held_in = [runs.record(key).session_id for key in (*going, *started)]
    jobs = {job.id: job for found in dict.fromkeys([session_id, *held_in]) for job in stored_jobs(found).jobs}
    return going, started, jobs


def _index_of(session_id: str):
    from openprogram.runtime.context.session_database import default_db

    return default_db().read_index(session_id, lambda index: index)


def _chart_page(session_id: str, reads, head: str | None, offset: int, limit: int) -> dict | None:
    """A page of the branch with every run's steps and its topic."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation import topics
    from openprogram.runtime.execution.projections.activity_runs import ChartReads, list_runs

    database = default_db()
    chart = ChartReads(_jobs_of(session_id, reads.members), _index_of)
    page = database.read_index(session_id, lambda index: list_runs(
        index, session_id, reads, head=head, offset=offset, limit=limit, chart=chart))
    if page is not None:
        page["topics_sorting"] = topics.annotate_runs(
            session_id, database._session_dir(session_id), page["runs"], page.pop("asks"))
    return page


def register(app) -> None:
    @app.get("/api/session/{session_id}/activity/runs")
    def activity_runs(
        session_id: str,
        request: Request,
        head: str | None = None,
        offset: int = 0,
        limit: int = 20,
        task_id: str | None = None,
        chart: bool = False,
    ):
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.projections.activity_runs import list_runs, list_task_runs
        from openprogram.runtime.execution.projections.run_reads import StoredRunReads

        if not _may_read(request, session_id):
            return JSONResponse(_NOT_FOUND, status_code=404)
        entries = None
        if task_id is not None:
            entries = _task_entries(session_id, task_id)
            if entries is None:
                return JSONResponse(_NOT_FOUND, status_code=404)
        reads = StoredRunReads(default_store(), session_id)
        if chart and entries is None:
            page = _chart_page(session_id, reads, head, max(offset, 0), max(1, min(limit, MAX_PAGE)))
            if page is None:
                return JSONResponse(_NOT_FOUND, status_code=404)
            return JSONResponse(page, headers=_NO_STORE)
        if entries is not None:
            page = default_db().read_index(session_id, lambda index: list_task_runs(index, entries, reads))
        else:
            first = max(offset, 0)
            size = max(1, min(limit, MAX_PAGE))
            page = default_db().read_index(
                session_id, lambda index: list_runs(index, session_id, reads, head=head, offset=first, limit=size))
        if page is None:
            return JSONResponse(_NOT_FOUND, status_code=404)
        return JSONResponse(page, headers=_NO_STORE)

    @app.get("/api/session/{session_id}/activity/tasks/{task_id}")
    def activity_task(session_id: str, task_id: str, request: Request, filter: str = "all",
                      offset: int = 0, limit: int = 20):
        """One scheduled task's runs for its page: how many, how many did not
        finish or told the reader, the last 24 outcomes, what they cost, and a
        page of runs newest first (``filter``: all, unfinished, notified)."""
        from openprogram.runtime.scheduler import service, task_activity

        from .conversation_work import task_belongs_to_session

        if not _may_read(request, session_id):
            return JSONResponse(_NOT_FOUND, status_code=404)
        task = next((item for item in service.list_tasks() if str(item.get("id")) == task_id), None)
        if task is None or not task_belongs_to_session(task, session_id) or filter not in task_activity.FILTERS:
            return JSONResponse(_NOT_FOUND, status_code=404)
        runs = task_activity.read_runs(session_id).get(task_id, [])
        body = task_activity.page(runs, kind=filter, offset=max(offset, 0), limit=max(1, min(limit, MAX_PAGE)),
                                  costs=task_activity.read_costs(session_id) if runs else {})
        for row in body["page"]:
            row["helpers"] = _helpers_of(session_id, row["execution_id"])
        return JSONResponse({"task_id": task_id, **body}, headers=_NO_STORE)

    @app.get("/api/session/{session_id}/activity/roster")
    def activity_roster(session_id: str, request: Request, head: Annotated[list[str] | None, Query()] = None):
        """What the overview's Agents rows add to the executions: the status,
        subtree usage and tool calls of each helper still going, the messages
        still unanswered in other conversations, and what the helpers of each
        branch in ``head`` cost (``""``: of the whole conversation)."""
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.execution import default_store, hooks
        from openprogram.runtime.execution.conversation_runs import conversation_runs

        if not _may_read(request, session_id):
            return JSONResponse(_NOT_FOUND, status_code=404)
        if default_db().read_index(session_id, lambda _index: True) is None:
            return JSONResponse(_NOT_FOUND, status_code=404)
        facts = hooks.registered("agent_roster_facts")
        body: dict = {"agents": {}, "outgoing": [], "costs": {}}
        if facts is not None:
            with contextlib.suppress(Exception):  # noqa: BLE001 - the rows still show without their facts
                store = default_store()
                going, started, jobs = _roster_jobs(session_id, conversation_runs(store, session_id))
                body["agents"] = {key: facts.facts(jobs[key]) for key in going if key in jobs}
                body["outgoing"] = facts.outgoing(session_id, jobs.values())
                body["costs"] = {key: facts.cost_of(helpers) for key, helpers in _helpers_by_head(
                    store, session_id, started, jobs, head or [""]).items()}
        return JSONResponse(body, headers=_NO_STORE)

    @app.get("/api/session/{session_id}/activity/runs/{run_id}/events")
    def activity_run_events(session_id: str, run_id: str, request: Request):
        """Everything one run did, with the executions of the run and its
        sub-agents as they stand."""
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.projections.activity_runs import run_events
        from openprogram.runtime.execution.projections.run_reads import StoredRunReads

        if not _may_read(request, session_id):
            return JSONResponse(_NOT_FOUND, status_code=404)
        reads = StoredRunReads(default_store(), session_id)
        runs = reads.members
        body = default_db().read_index(session_id, lambda index: run_events(
            index, run_id, reads, jobs_of=_jobs_of(session_id, runs), index_of=_index_of))
        if body is None:
            return JSONResponse(_NOT_FOUND, status_code=404)
        execution_id = body.pop("execution_id")
        with runs.reading():
            held = [runs.record(key) for key in (execution_id, *runs.under(execution_id))] if execution_id in runs else []
        body["executions"] = {record.execution_id: lifecycle._execution_payload(record) for record in held}
        return JSONResponse(body, headers=_NO_STORE)


def _helpers_of(session_id: str, execution_id: str) -> list[dict]:
    """The sub-agents under a run, newest first, each named and as it stands."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.conversation_runs import conversation_runs
    from openprogram.runtime.execution.projections.session_executions import is_sub_agent
    from openprogram.runtime.jobs.store import stored_jobs

    runs = conversation_runs(default_store(), session_id)
    with runs.reading():
        helpers = [runs.record(key) for key in runs.under(execution_id) if is_sub_agent(key)]
    helpers.sort(key=lambda record: record.created_at or 0.0, reverse=True)
    jobs = [stored_jobs(record.session_id).by_id.get(record.execution_id) for record in helpers]
    return [{"execution_id": record.execution_id, "status": record.status.value,
             "name": getattr(job, "label", None), "head_id": getattr(job, "head_id", None)}
            for record, job in zip(helpers, jobs, strict=True)]


def _helpers_by_head(store, session_id: str, started: dict[str, str], jobs: dict, heads: list[str]) -> dict[str, list]:
    """The helpers each branch's runs started themselves (``started``: each
    with the run it is under). One a scheduled run started is in its task's
    cost, and one a helper started in the helper's."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.execution.projections.session_executions import TopLevelRuns
    from openprogram.runtime.scheduler import task_activity

    top_level = TopLevelRuns(store, session_id, [head for head in heads if head], default_db())
    tasks = task_activity.RunTasks(store, session_id, top_level.index)
    held: dict[str, list] = {head: [] for head in heads}
    for key, root in started.items():
        if key in jobs and tasks.task_of(root) is None:
            for head in (*top_level.heads_of(root), ""):
                if head in held:
                    held[head].append(jobs[key])
    return held
