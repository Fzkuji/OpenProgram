# Contributing to OpenProgram

OpenProgram is an open-source self-programming AI agent framework. Contributions
to the runtime, providers, interfaces, documentation, examples, and agent
programs are welcome.

## Before opening an issue

- Ask usage and design questions in [GitHub Discussions](https://github.com/Fzkuji/OpenProgram/discussions).
- Search [existing issues](https://github.com/Fzkuji/OpenProgram/issues) before reporting a duplicate.
- Report vulnerabilities privately through the repository's [Security Advisories](https://github.com/Fzkuji/OpenProgram/security/advisories/new), not in a public issue.

## Development setup

```bash
git clone https://github.com/Fzkuji/OpenProgram.git
cd OpenProgram
uv sync --locked --extra dev
```

On Windows, if you work in a terminal inside an app from the Microsoft Store or
an MSIX package, such as Claude Desktop, create the environment with a full
Python version first, for example `uv venv --python 3.12.16`. With a shorter
version uv points the environment at a folder link in `AppData`, and every file
opened through that link from inside such an app leaves kernel memory behind
that only a restart gives back.

The [documentation](https://openprogram.io/docs/) covers the architecture,
public APIs, installation profiles, and current capabilities.

## Pull requests

1. Create a focused branch from `main`.
2. Add or update the smallest test that proves the behavior.
3. Run the tests your change affects, from the repository root:

   ```bash
   uv run --locked --extra dev ruff check openprogram tests scripts
   uv run --locked --extra dev python -m scripts.testing.affected_tests --base main --run
   ```

   The selection includes the contract tests for source changes. It does not
   cover two packages, and it skips the Web checks:

   | If you changed | Run from that directory |
   | --- | --- |
   | `apps/cli/` | `npm run typecheck && npm test` |
   | `apps/desktop/` | `npm run check` |
   | `apps/web/` | `npm run check` |

External-service and real-provider functional tests under `tests/live/` are strictly excluded from offline pull-request checks, `affected_tests.py`, and remote CI / release packaging workflows (which run without API keys). Run them locally with the required credentials via the isolated runner:

```bash
uv run --locked --extra dev python -m scripts.testing.live_tests --list-providers
uv run --locked --extra dev python -m scripts.testing.live_tests --suite core -s
```

Keep each pull request limited to one coherent change. Explain the user-visible
behavior, verification performed, and any compatibility or migration impact.

## Full suite

Run these only for a release gate. The `CI` workflow, started by hand, runs all
of them except Stability, which is run by hand.

```bash
uv run --locked --extra dev python -m pytest -q tests/contracts
uv run --locked --extra dev python -m pytest -q tests/unit
uv run --locked --extra dev python -m pytest -q tests/component
uv run --locked --extra dev python -m pytest -q tests/integration
uv run --locked --extra dev python -m pytest -q -m "not browser" tests/e2e
uv run --locked --with markdown-it-py --with mdit-py-plugins --with pygments python -m scripts.docs_site.build
uv run --locked --with markdown-it-py --with mdit-py-plugins --with pygments python -m scripts.docs_site.check_landing
uv run --locked --with markdown-it-py --with mdit-py-plugins --with pygments python -m scripts.docs_site.checklinks
```

Web, from `apps/web/`:

```bash
npm ci
npm test
npx tsc --noEmit
npm run check
npm run build
```

CLI, from `apps/cli/`:

```bash
npm ci
npm run typecheck
npm test
npm run build
```

Desktop, from `apps/desktop/`:

```bash
npm ci
npm run check
```

Built Web in a browser, from the repository root:

```bash
uv sync --locked --extra dev --extra browser
uv run --locked --extra dev --extra browser playwright install --with-deps chromium
npm ci --workspace apps/web --include-workspace-root --ignore-scripts
npm --prefix apps/web run build
uv run --locked --extra dev --extra browser python -m pytest -q -m browser tests/e2e/web
```

Unit coverage, with the 40% floor:

```bash
uv run --locked --extra dev coverage run --branch --source=openprogram -m pytest -q tests/unit
uv run --locked --extra dev coverage xml -o coverage.xml
uv run --locked --extra dev coverage report --show-missing --precision=6 --fail-under=40
```

Stability, when test infrastructure, shared fixtures or process state changed
since the last release:

```bash
for run in 1 2 3; do
  uv run --locked --extra dev python -m pytest -q -n 4 tests/contracts tests/unit tests/component tests/integration tests/e2e || exit 1
done
```

## Code and documentation style

- Follow the patterns in the surrounding module before introducing a new abstraction.
- Use type hints and document public APIs.
- Keep documentation examples executable. Link between documentation pages
  with relative links; elsewhere use the website address in
  `openprogram/operations/project_site.py` and `github.com/Fzkuji/OpenProgram`.
- Do not commit credentials, private logs, generated build directories, or local paths.

By participating, you agree that your contribution is licensed under the
repository's [AGPL-3.0 license](LICENSE).
