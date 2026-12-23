"""Import Claude Code and Codex conversations as OpenProgram sessions.

  * ``claude_code`` / ``codex`` — find and parse each agent's transcripts
                                  into the neutral ``model`` shape.
  * ``sanitize``               — drop host-injected context from user text,
                                  and credentials from everything kept.
  * ``shown``                  — a turn as it is written here, and what a
                                  source has beside what is here.
  * ``writer``                 — write turns as native DAG nodes.
  * ``bring``                  — one source into its conversation, in one
                                  transaction with how far it is read.
  * ``followed``               — which conversation follows which source.
  * ``service``                — ``list_candidates`` / ``plan_imports`` /
                                  ``import_transcripts``.
"""
from .model import AGENT_LABELS, AGENTS, CLAUDE_CODE, CODEX
from .service import import_transcripts, list_candidates, plan_imports

__all__ = [
    "AGENT_LABELS", "AGENTS", "CLAUDE_CODE", "CODEX",
    "import_transcripts", "list_candidates", "plan_imports",
]
