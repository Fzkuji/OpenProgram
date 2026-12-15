"""ChatAgent: a configured Agent that runs turns of saved conversations."""
from openprogram.runtime.agent.core import Agent
from openprogram.runtime.agent.turns.api import TurnOperations


class ChatAgent(TurnOperations, Agent):
    """Run conversations using saved Agent profiles and persistent Context.

    ``run_turn``, ``resume_turn``, ``arun_turn`` and ``aresume_turn`` run a
    turn of a saved session (see :class:`TurnOperations`); everything else is
    the Agent's. The base class owns execution, events, cancellation and
    continuation. Chat uses the saved system prompt, rather than this Python
    docstring.
    """
    instructions = None
    turn_kind = 'chat'
