"""The prompts a compaction summary is written with.

* ``SUMMARY_RULES``   What every conversation summary must keep straight:
                      cancelled requests and who said what. Also used by
                      the request checkpoint.
* ``SYSTEM_PROMPT``   The summariser's job: a faithful, specific summary
                      the same agent continues from.
* ``SUMMARY_PROMPT``  The one summary prompt, first summary and update
                      alike (an update reads the summary in effect inside
                      ``<previous-summary>`` tags). Its sections follow
                      Claude Code's (every user message, the current work,
                      the next step with the latest request quoted), and it
                      leaves out what the next request sends anyway, as
                      OpenCode's does.
* ``FORK_SUMMARY_PROMPT``  The same prompt for a summary written as one
                      more turn of the conversation's own request
                      (``compaction/fork.py``). It arrives as a user
                      message, so it says first that it is the system's
                      request and must not be listed or quoted as the
                      user's (Codex's "CONTEXT CHECKPOINT COMPACTION"
                      opener, Claude Code's "the conversation so far").
* ``NUDGE``           Sent once when a reply leaves out a section.

``SUMMARY_SECTIONS`` are the headings a complete summary has
(``missing_sections``).
"""
from __future__ import annotations


SUMMARY_RULES = (
    "Mark every request the user cancelled, withdrew or replaced as "
    "cancelled or replaced, and never list it as outstanding work. "
    "Attribute what the assistant and tools said: write \"the assistant "
    "said X\" or \"the test run reported X\", and do not turn such a claim "
    "into a verified fact or into something the user agreed to."
)


SYSTEM_PROMPT = (
    "You are a summariser preserving conversation context across a "
    "model context-window boundary. Output a faithful summary that "
    "the same agent will continue work from. Be specific: include "
    "file paths, ids, command names, error messages, names of "
    "variables / functions / endpoints under discussion. Do NOT "
    "moralise, hedge, or add commentary about the task. Do NOT include "
    "preamble (\"Here is a summary…\"). Output the summary directly. "
    + SUMMARY_RULES
)


SUMMARY_SECTIONS = (
    "User intent",
    "All user messages",
    "Decisions and constraints",
    "Completed work",
    "Current work",
    "Next step",
    "Relevant files",
)


SUMMARY_PROMPT = (
    "Summarise the conversation in the source. The summary REPLACES that "
    "part of the transcript in your context window, and you continue the "
    "work from it. When a <previous-summary> is given, write one summary "
    "that supersedes it: keep what still holds, drop what is stale, and "
    "treat the newer messages as authoritative where they disagree.\n"
    "\n"
    "Use exactly these sections, each as a `## ` heading, in this order:\n"
    "\n"
    "## User intent\nThe user's overall goal in one or two sentences.\n"
    "## All user messages\nEvery message the user sent, in order, one per "
    "line, near-verbatim. Mark a request the user cancelled or replaced "
    "as such, and say when the user stopped a reply before it finished.\n"
    "## Decisions and constraints\nEvery instruction, preference and "
    "constraint the user set, and the decisions taken.\n"
    "## Completed work\nFiles created or changed, commands run, findings, "
    "with paths and ids.\n"
    "## Current work\nWhat was being done right before this summary.\n"
    "## Next step\nThe next step, if any, with the user's most recent "
    "request quoted word for word.\n"
    "## Relevant files\nPaths that matter for continuing, one per line.\n"
    "\n"
    "Leave out the system prompt, AGENTS.md, guides and memory: the next "
    "request sends their current versions separately. Write \"None\" under "
    "a section with nothing to say."
)


FORK_SUMMARY_PROMPT = (
    "[Context compaction] This message comes from the system, not from "
    "the user. Do not call tools and do not continue the task: write the "
    "summary below. \"The source\" is the whole conversation above this "
    "message. Leave this message out of every section: it is not one of "
    "the user's messages, and the user's most recent request is the last "
    "user message before it.\n\n"
    + SUMMARY_PROMPT
)


NUDGE = (
    "Your previous answer did not follow the required structure. Answer "
    "again with every one of these `## ` sections, in order: "
    + ", ".join(SUMMARY_SECTIONS) + "."
)


CLM_WORKING_STATE_SYSTEM_PROMPT = (
    "You are writing the working-context summary for an Epoch v2 context "
    "checkpoint that the same agent will continue from. Output concise, "
    "specific plain Markdown data only: include exact file paths, IDs, "
    "commands, error messages, and verified vs. unverified values. Do NOT "
    "emit XML zone wrapper tags (<epoch-header>, <verified-owner-directives>, "
    "<pinned-evidence>, <working-context>, <restored-state>, "
    "<epoch-archive-index>): the runtime attaches those verified zones "
    "separately. Do NOT add preamble or commentary. "
    + SUMMARY_RULES
)


CLM_WORKING_STATE_PROMPT = (
    "Summarise the conversation in the source as the working-context body "
    "of an Epoch v2 checkpoint. When a <previous-summary> or <staged-notes> "
    "block is given, write one summary that supersedes it: preserve every "
    "still-valid fact, decision, constraint, and RULED OUT (do not retry) "
    "path with its failure reason, drop what is stale, and treat newer "
    "messages as authoritative where they disagree.\n"
    "\n"
    "Output plain Markdown data only. Do NOT wrap your reply in "
    "<working-context>, <epoch-header>, <verified-owner-directives>, "
    "<pinned-evidence>, <restored-state>, or <epoch-archive-index> tags.\n"
    "\n"
    "Use exactly these sections, each as a `## ` heading, in this order:\n"
    "\n"
    "## User intent\nThe user's overall goal in one or two sentences.\n"
    "## All user messages\nEvery message the user sent, in order, one per "
    "line, near-verbatim. Mark cancelled, withdrawn, or replaced requests "
    "and stopped replies.\n"
    "## Decisions and constraints\nEvery instruction, preference, constraint, "
    "decision, verified fact, and RULED OUT (do not retry) attempt with its "
    "exact reason.\n"
    "## Completed work\nFiles created or changed, commands run, and observed "
    "findings with exact paths, IDs, and values.\n"
    "## Current work\nWhat was being done right before this epoch.\n"
    "## Next step\nThe concrete next step, if any, with the user's most "
    "recent request quoted word for word.\n"
    "## Relevant files\nPaths that matter for continuing, one per line.\n"
    "\n"
    "Leave out the system prompt, AGENTS.md, guides, memory, and restored "
    "plans/todos/jobs: the runtime sends their current verified versions "
    "separately. Write \"None\" under a section with nothing to say."
)


CLM_FORK_WORKING_STATE_PROMPT = (
    "[Context compaction] This message comes from the system, not from "
    "the user. Do not call tools and do not continue the task: write the "
    "Epoch v2 working-context summary below. \"The source\" is the whole "
    "conversation above this message. Leave this message out of every "
    "section: it is not one of the user's messages, and the user's most "
    "recent request is the last user message before it.\n\n"
    + CLM_WORKING_STATE_PROMPT
)


CLM_INTRA_TURN_SUMMARY_PROMPT = (
    "Summarise the completed tool-loop rounds of this active turn as concise "
    "plain Markdown working-context data for an intra-turn Epoch v2 "
    "checkpoint. The latest active round(s) remain verbatim immediately after "
    "this checkpoint, and raw tool outputs remain archived in session "
    "storage. Carry forward every staged note, active goal, verified finding "
    "with exact paths/IDs/commands/values, observed error, and RULED OUT "
    "(do not retry) attempt so the agent does not repeat completed work. "
    "Do NOT wrap your output in XML zone headers (<epoch-header>, "
    "<verified-owner-directives>, <pinned-evidence>, <working-context>, "
    "<restored-state>, <epoch-archive-index>). "
    + SUMMARY_RULES
)


SHORTEN_PROMPT = (
    "The source is a finished summary that is too long. Rewrite it shorter: "
    "keep every `## ` heading in order, and keep decisions, constraints, "
    "exact paths and IDs, open errors and the next step. Shorten wording and "
    "completed work first. Output only the rewritten summary."
)


def length_limit(tokens: int) -> str:
    """The sentence that tells the model how long the summary may be."""
    return f"Keep the whole summary under {tokens} tokens."


def missing_sections(text: str) -> list[str]:
    """The required section headings ``text`` does not have."""
    lowered = text.lower()
    return [name for name in SUMMARY_SECTIONS if f"## {name.lower()}" not in lowered]


__all__ = [
    "SUMMARY_RULES", "SYSTEM_PROMPT", "SUMMARY_SECTIONS", "SUMMARY_PROMPT",
    "FORK_SUMMARY_PROMPT",
    "NUDGE", "SHORTEN_PROMPT", "length_limit", "missing_sections",
    "CLM_WORKING_STATE_SYSTEM_PROMPT", "CLM_WORKING_STATE_PROMPT",
    "CLM_FORK_WORKING_STATE_PROMPT", "CLM_INTRA_TURN_SUMMARY_PROMPT",
]
