"""Short state operations used by the ordinary working chat Agent."""
from openprogram.programs._host.runtime import function


def _session():
    from openprogram.runtime.execution.run_control import get_current_session_id
    sid = get_current_session_id()
    if not sid:
        raise ValueError("Goal tools require an active conversation")
    return sid


@function(name="create_goal", toolset=["core"], unsafe_in=["wechat", "telegram"],
          description="Create a persistent objective for this chat only when explicitly requested. Continue working in this chat and keep multi-step work in a task (task_start). Do not infer a Goal from ordinary requests. Specify token_budget only when requested. Fails if an unfinished goal exists.")
def create_goal(objective: str, token_budget: int | None = None) -> dict:
    return _create_goal_impl(objective, token_budget)


def _create_goal_impl(objective: str, token_budget: int | None = None) -> dict:
    from . import chat
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.permissions.identity import automatic_goal_origin
    session_id = _session()
    request = get_turn_request()
    origin = automatic_goal_origin(request)
    if not origin:
        return chat.create(session_id, objective, token_budget)
    from openprogram.runtime.conversation.always_on.runtime import automatic_goal_limit
    return chat.create(session_id, objective, token_budget, origin=origin,
                       max_cost_usd=automatic_goal_limit(session_id))


@function(name="get_goal", toolset=["core"],
          description="Read the current chat Goal, its status, cumulative usage and its tasks with their steps.")
def get_goal() -> dict:
    import openprogram.programs.tools.planning.goal as goals
    from . import chat
    sid = _session()
    goal = goals.load_goal(sid)
    return {"goal": goal, "tasks": chat.tasks(sid, goal) if goal else [],
            "todos": chat.todos(sid, goal) if goal else []}


@function(name="update_goal", toolset=["core"], unsafe_in=["wechat", "telegram"],
          description="Submit a completion candidate only after checking every requirement against actual evidence and finishing or dropping every task step. This does not mark the Goal achieved: a separate read-only verification turn must pass. Mark blocked only after the SAME blocker recurs across at least three consecutive Goal turns with no independent work available. Never shrink the objective. Budget exhaustion is not completion. User pause/resume and budget changes use the Goal controls. status='rest' with rest_minutes (and a short reason) is for work that can only wait on something outside, such as a build, a review or a download: end the turn after it, and the Goal rests at no cost and continues by itself when the time is up.")
def update_goal(status: str, rest_minutes: float | None = None, reason: str = "") -> dict:
    from . import chat
    if str(status).strip().lower() == "rest":
        if rest_minutes is None:
            raise ValueError("status='rest' needs rest_minutes")
        return chat.rest(_session(), rest_minutes, reason, expected=chat.current_identity())
    return chat.update(_session(), status, expected=chat.current_identity())
