# OpenProgram GitHub Action

Composite GitHub Action that runs OpenProgram in headless CI mode (`openprogram -p --output-format json`) on `@openprogram` PR/issue mentions, pull request events, review comments, or manual workflow dispatches.

## Quickstart

Copy [`examples/pr-bot.yml`](./examples/pr-bot.yml) into `.github/workflows/openprogram.yml` in your repository and configure your model provider secret (for example, `ANTHROPIC_API_KEY` or `OPENAI_API_KEY`).

## Supported triggers

- `issue_comment` (`created`) containing `@openprogram`
- `pull_request_review_comment` (`created`) containing `@openprogram`
- `pull_request` (`opened`, `synchronize`, `reopened`, `ready_for_review`)
- `workflow_dispatch` (with `inputs.prompt`)

## Security model

- **Author association gate**: Only `OWNER`, `MEMBER`, and `COLLABORATOR` authors are allowed by default (`allowed_associations`). Bot senders (`[bot]`, `type: Bot`) are always ignored to prevent feedback loops.
- **Fork PR protection**: Pull requests from forks are refused by default (`allow_fork_prs: "false"`). Pushing fix branches is unconditionally disabled on fork PRs.
- **Prompt-injection containment**: HTML comments, fenced code blocks, and inline code spans are ignored when detecting `@openprogram`. Untrusted GitHub fields are sanitized (stripping control/ANSI/bidi override characters) and wrapped inside explicit `<github_untrusted_context>` and `<github_trigger_instruction>` XML boundaries with a hardened `--append-system-prompt`.
- **Credential isolation**: `GH_TOKEN` / `GITHUB_TOKEN` is stripped from the `openprogram` subprocess environment by default (`keep_github_token_in_agent: "false"`), and outbound comments redact token patterns and neutralize self-mentions.
- **Zero shell expression injection**: All action inputs pass through environment variables into Python (`runner.py`) rather than raw shell interpolation.

## Headless CI controls

The action drives OpenProgram's headless print flags directly:

- `--max-turns` (`max_turns`, default `12`)
- `--max-budget-usd` (`max_budget_usd`, default `2.00`)
- `--fallback-model` (`fallback_model`, comma- or newline-separated `PROVIDER/MODEL_ID`)
- `--allowed-tools` / `--disallowed-tools` (`allowed_tools`, `disallowed_tools`)
- `--append-system-prompt` (`append_system_prompt`, appended after the CI security guard)
- `--output-format json --private`

See the full English and Chinese documentation in `docs/integrations/github-action.html` and `docs/integrations/github-action.zh.html`.
