# Agent permissions

This package owns permission decisions and their execution lifecycle. Import
session-setting and live-update operations from `openprogram.runtime.permissions`.
Tool adapters import `approval.wrap_with_approval`; interfaces do not implement
permission policy independently.

| Module | Responsibility |
| --- | --- |
| `rule.py` | Rule strings: parsing, printing, command matching and merged global/project/session rule sets |
| `command_text.py` | What a command text runs for certain, from a small strict grammar for each shell, and every command it may run |
| `command_acts.py` | What programs do: which only read, with which options, which a yes is kept for by name, and which delete or endanger |
| `claude_rules.py` | Claude Code's permission rules as rules here, for the import of its settings and the `if` of a hook |
| `state.py` | Persisted modes, authenticated owner validation and atomic version checks |
| `policy.py` | Shared decisions, explicit rules, Plan restrictions and hard constraints |
| `inspector.py` | Pure, side-effect-free 10-layer permission decision dry-run inspector (`/permissions explain` and `/api/permissions/explain`) |
| `auto_mode/classifier.py` | Auto-mode risk classification; only JSON boolean `true` grants approval |
| `approvals/approval.py` | Approval manifests, exact wait consumption and authorized tool execution |
| `approvals/card_text.py` | What an approval card says, in English and Chinese, from the facts its wait keeps |
| `approvals/decide.py` | A decision taken without the asking window (`openprogram approvals`, the decide route): answers the durable wait and records it in the audit chain |
| `approvals/lifecycle.py` | Per-call snapshots, confirmed live changes and durable wait reconciliation |
| `modes.py` | Permission modes (`VALID_PERMISSION`, `DEFAULT_PERMISSION`) and `PermissionRules`; session settings re-export them |
| `session_facts.py` | The session and turn facts permission code reads, registered by the conversation package |
| `found_addresses.py` | The web addresses an unattended research found, which it opens without the firewall's question |
| `tool_profiles.py` | What a tool says about its own calls (capability, read-only, screen approval and rule key, page scripts, written files, the call it amounts to, its danger, its own card), registered by the tool |
| `file_reservations.py` | Worker-local reservations shared by approved file access, tool dispatch and worker threads |
| `file_safety.py` | Path safety: working directories, dangerous files and directories, Windows name tricks, a check-in's protected reads, writes into read-only directory references |

`authority.py` is the identity core: authority fields and constructors, the
fixed tier-capability table (`decide_capability`, `has_capability`) and the
model-visible speaker envelope. It names no tools. `tool_authority.py` maps a
tool call onto one capability (`capability_for_tool`) and decides it
(`decide_tool_authority`); a tool whose arguments decide its capability
says which in its profile. `attended.py` withholds the question tool when
nobody is watching.

The package sits below the call core, the conversation package and the
Programs, and imports none of them. Only a tool knows what its arguments
mean, so each tool that has more to say than its name registers a
`ToolProfile` in `tool_profiles` when it loads (`computer_use`,
`self_update`, `ask_user_question`, `apply_patch`, the builtin readers); the
Program host's generic services (the tool registry, Plan's unsafe tools,
the call prechecks) are reached through `runtime.program_host`. A turn request is any object with `TurnRequest`'s fields;
tools are `AgentTool` from `openprogram.models.providers.types`. What only a
conversation knows (the bound session and execution, a running turn, plan
mode, session-layer rules, project defaults, surface grants, the Agent's
outbound hold, the session's chat model, an execution's turn request) is
read through `session_facts.facts()`, which
`openprogram.runtime.conversation.layer_registrations.permission_registration` registers on
import. Process isolation remains
in `sandbox/`. `SessionStore` owns settings and the execution wait store owns
approval outcomes. Permission updates do not mutate admission identity or reuse
one operation's approval for another operation.
