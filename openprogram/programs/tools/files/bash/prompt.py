"""Prompt text for the bash tool (description shown to the LLM).

Each call starts a new shell. A command still running after its yield time
keeps running as a session that write_stdin reaches; shell state such as cd
and exported variables never carries over to the next call.
"""

from __future__ import annotations

# Only for a call outside a conversation, which runs to completion.
DEFAULT_MAX_TIMEOUT_MS = 10 * 60 * 1000   # 10 min

DESCRIPTION = (
    "Run a shell command (shell in <environment>); returns cwd, stdout+stderr, exit code. "
    "In bash, echo prints backslash escapes such as \\n as written; use printf.\n"
    "- Runs in a new shell subprocess per call: `cd` and shell state do not persist between calls. "
    "Prefer `workdir` (literal, no expansion; does not change file-tool paths; omits to currently bound agent "
    "worktree directory or backend's default working directory) or `cd` in the same call as the commands needing it.\n"
    "- Still-running commands after `yield_time_ms` return `Process running with session ID <id>` (max 64 live): "
    "poll/wait via `write_stdin` (empty chars, not `sleep`) or interrupt with \"\\u0003\". "
    "Use `request_secure_input` for passwords/PINs/OTPs.\n"
    "- Parallelize independent calls; prefer file/search tools. Long runs may print `##progress <done>/<total> <what>`.\n"
    "- Git: prefer new commits over amending; never use `--no-verify` unless asked.\n"
    "- Sandbox: no network, workspace writes only (macOS also blocks GUI, Metal/GPU, `ps`/`pgrep`). "
    "Use `sandbox_permissions=\"require_escalated\"` + `justification` when needed or blocked; never retry blocked unchanged.\n"
)

#: Added while another computer is paired.
DEVICE_LINE = (
    "- `device` runs it on another computer of the user instead: {named}. `workdir` is then a folder there (default: the "
    "home folder), the shell is that computer's, and its sandbox settings apply.\n"
)
