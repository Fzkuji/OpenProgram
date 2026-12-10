"""send_message tool family — branch-to-branch communication.

One primitive: ``send_message`` (deliver → trigger → auto-return),
plus its discovery tool ``list_agents`` and the lifecycle tool
``close_agent`` (``archive_agent`` stays registered, hidden from the
model). One tool per subdirectory; session/branch
enumeration and the branch UI emitter shared in ``shared.py``.
Self-register via @function on import. See
docs/reference/design/runtime/collaboration/agent-collaboration.html.
"""
from .send_message import send_message
from .list_agents import list_agents
from .archive_agent import archive_agent
from .close_agent import close_agent
from .manage_session import manage_session

__all__ = ["send_message", "list_agents", "archive_agent", "close_agent", "manage_session"]
