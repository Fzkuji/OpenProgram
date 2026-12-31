from __future__ import annotations

import itertools
import json
import os
from pathlib import Path
import sys

import pytest

from scripts.testing import affected_tests, processors

from scripts.testing.affected_tests import (
    Selection,
    adds_work,
    build_python_graph,
    commands,
    details_of,
    judge,
    select,
)


# The gate locks with fcntl and lowers its priority with nice.
gate_runs_here = pytest.mark.skipif(os.name == "nt", reason="the gate runs on macOS and Linux")


def _write(root: Path, files: dict[str, str]) -> list[str]:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return sorted(files)


def _repository(root: Path, extra: dict[str, str] | None = None) -> list[str]:
    files = {
        "openprogram/__init__.py": "",
        "openprogram/runtime/__init__.py": "from .engine import run\n",
        "openprogram/runtime/engine.py": "from openprogram.runtime import planner\nrun = 1\n",
        "openprogram/runtime/planner.py": "VALUE = 1\n",
        "openprogram/runtime/catalog.json": "{}\n",
        "openprogram/other.py": "X = 1\n",
        "tests/contracts/repository/test_layout.py": "def test_x(): pass\n",
        "tests/support/fixtures.py": "from openprogram.runtime.engine import run\n",
        "tests/unit/runtime/test_engine.py": "from tests.support.fixtures import run\n",
        "tests/unit/runtime/test_package.py": "from openprogram.runtime import run\n",
        "tests/unit/runtime/test_patch.py": (
            "def test_x(monkeypatch):\n"
            "    monkeypatch.setattr('openprogram.other.X', 2)\n"
        ),
        "tests/unit/runtime/test_source_text.py": (
            "from pathlib import Path\n"
            "TEXT = (Path('.') / 'openprogram' / 'runtime' / 'catalog.json')\n"
        ),
        "tests/unit/runtime/test_planner.py": "def test_x(): pass\n",
        "tests/unit/config/test_docs.py": "from scripts.docs_site import nav\nPAGE = 'docs/start/index.html'\n",
        "tests/unit/config/test_docs_elsewhere.py": (
            "from scripts.docs_site import nav\ndef test_x(tmp_path): tmp_path / 'docs' / 'page.html'\n"
        ),
        "scripts/__init__.py": "",
        "scripts/docs_site/__init__.py": "",
        "scripts/docs_site/nav.py": "",
    }
    files.update(extra or {})
    return _write(root, files)


def test_graph_resolves_relative_submodule_and_string_imports(tmp_path: Path) -> None:
    files = _repository(tmp_path)
    graph = build_python_graph(tmp_path, files)

    assert graph.imports["openprogram/runtime/__init__.py"] == {"openprogram/runtime/engine.py"}
    # "from openprogram.runtime import planner" names the submodule.
    assert "openprogram/runtime/planner.py" in graph.imports["openprogram/runtime/engine.py"]
    assert "openprogram/other.py" in graph.imports["tests/unit/runtime/test_patch.py"]
    assert "openprogram/runtime/catalog.json" in graph.references[
        "tests/unit/runtime/test_source_text.py"
    ]


def test_selects_tests_through_imports_names_and_contracts(tmp_path: Path) -> None:
    files = _repository(tmp_path)
    full = select(["openprogram/runtime/planner.py"], tmp_path, files, include_slow=True)
    assert set(full.python_tests) == {
        "tests/contracts/repository/test_layout.py",
        "tests/unit/runtime/test_engine.py",  # via engine <- support module
        "tests/unit/runtime/test_package.py",  # via the package re-export
        "tests/unit/runtime/test_planner.py",  # named after the module
    }
    local = select(["openprogram/runtime/planner.py"], tmp_path, files)
    assert "tests/unit/runtime/test_planner.py" in local.python_tests
    assert "tests/contracts/repository/test_layout.py" not in local.python_tests
    assert "tests/unit/runtime/test_engine.py" not in local.python_tests


@pytest.mark.parametrize("changed", ["openprogram/other.py", "tests/contracts/repository/data.json"])
def test_a_contract_still_runs_when_history_excludes_an_import_or_sibling(tmp_path, monkeypatch, changed):
    files = _repository(tmp_path, {LAYOUT: "import openprogram.other\n"})
    graphs = affected_tests.Graphs.of(tmp_path, files)
    recorded = affected_tests.executed_code.Reached(recorded={LAYOUT})
    monkeypatch.setattr(affected_tests.executed_code, "reached_by", lambda *args: recorded)

    for required in (True, False):
        wider = select([changed], tmp_path, files, graphs, include_contracts=required, include_slow=required)
        assert LAYOUT in wider.python_tests
        chosen = affected_tests.by_execution(wider, [changed], "HEAD", tmp_path, files, graphs, include_slow=required)
        assert (LAYOUT in affected_tests.stages(chosen)[0].python_tests) == required


def test_explicit_docs_and_deleted_module_references_survive_execution_filtering(tmp_path, monkeypatch):
    docs = "tests/unit/config/test_docs.py"
    files = _repository(tmp_path, {
        docs: "import openprogram.other\nPAGE = 'docs/page.html'\n",
        ENGINE: "import openprogram.removed\n",
    })
    graphs = affected_tests.Graphs.of(tmp_path, files)
    recorded = affected_tests.executed_code.Reached(recorded={docs, ENGINE})
    monkeypatch.setattr(affected_tests.executed_code, "reached_by", lambda *args: recorded)
    changed = ["openprogram/other.py", "openprogram/removed.py", "docs/page.html"]
    wider = select(changed, tmp_path, files, graphs)
    chosen = affected_tests.by_execution(wider, changed, "HEAD", tmp_path, files, graphs)
    assert {docs, ENGINE} <= chosen.python_tests.keys()


def test_changing_a_test_and_its_conftest_still_runs_its_slow_cases(tmp_path):
    conftest = "tests/unit/conftest.py"
    files = _repository(tmp_path, {conftest: ""})
    selected = select([conftest, ENGINE], tmp_path, files)
    assert selected.python_tests[ENGINE] == affected_tests.CHANGED_TEST
    assert f"--slow-only-in={ENGINE}" in commands(selected, tmp_path)[0][1]


def test_monkeypatch_string_targets_count_as_imports(tmp_path: Path) -> None:
    files = _repository(tmp_path)
    selection = select(["openprogram/other.py"], tmp_path, files, include_contracts=False)

    assert set(selection.python_tests) == {"tests/unit/runtime/test_patch.py"}


def test_walk_stops_at_hub_modules(tmp_path: Path) -> None:
    extra = {f"openprogram/user_{index}.py": "import openprogram.runtime.engine\n" for index in range(4)}
    extra["tests/unit/runtime/test_user.py"] = "import openprogram.user_0\n"
    files = _repository(tmp_path, extra)

    through = select(["openprogram/runtime/planner.py"], tmp_path, files, hub_fan_in=10, max_depth=3)
    stopped = select(["openprogram/runtime/planner.py"], tmp_path, files, hub_fan_in=3, max_depth=3)

    assert "tests/unit/runtime/test_user.py" in through.python_tests
    assert "tests/unit/runtime/test_user.py" not in stopped.python_tests
    # A changed hub still selects the tests that import it directly.
    direct = select(["openprogram/runtime/engine.py"], tmp_path, files, hub_fan_in=3)
    assert "tests/unit/runtime/test_engine.py" in direct.python_tests


def test_data_files_select_tests_that_name_them(tmp_path: Path) -> None:
    files = _repository(tmp_path)
    selection = select(["openprogram/runtime/catalog.json"], tmp_path, files)

    assert "tests/unit/runtime/test_source_text.py" in selection.python_tests


def test_files_outside_the_import_graph_select_the_tests_that_name_them(tmp_path: Path) -> None:
    files = _repository(tmp_path, {
        "tests/unit/config/test_release.py": (
            "ROOT = Path(__file__).resolve().parents[3]\n"
            "FLOW = ROOT / '.github' / 'workflows' / 'release.yml'\n"
            "def test_x():\n    (ROOT / 'uv.lock').read_text()\n    read('apps/desktop/main/index.js')\n"
        ),
        "tests/unit/config/test_styles.py": "for one in (ROOT / 'apps/web/styles').glob('*.css'): pass\n",
        "tests/unit/config/test_build.py": "run('npm test', cwd=ROOT / 'apps/web')\nlist(ROOT.glob('openprogram'))\n",
        "tests/support/desktop.py": "MAIN = 'apps/desktop/main/index.js'\n",
        "tests/unit/config/test_shell.py": "from tests.support.desktop import MAIN\n",
    })

    def picked(path: str) -> set[str]:
        selection = select([path], tmp_path, files, include_contracts=False)
        assert bool(selection.python_tests) != (path in selection.uncovered)
        return {test.rpartition("/")[2] for test in selection.python_tests}

    assert picked(".github/workflows/release.yml") == {"test_release.py"}
    assert picked("uv.lock") == {"test_release.py"}
    assert picked("apps/web/styles/base.css") == {"test_styles.py"}
    # A helper's users count, and a file that is gone is still named.
    assert picked("apps/desktop/main/index.js") == {"test_release.py", "test_shell.py"}
    # An application's own folder is where a command runs, not something read.
    assert picked("apps/desktop/main/other.js") == set()


def test_a_fixture_of_the_tests_selects_the_tests_above_it(tmp_path: Path) -> None:
    files = _repository(tmp_path, {"tests/unit/runtime/data/deep/one.json": "{}\n"})
    selection = select(["tests/unit/runtime/data/deep/one.json"], tmp_path, files, include_contracts=False)
    assert "tests/unit/runtime/test_planner.py" in selection.python_tests
    assert not any(test.startswith("tests/unit/config/") for test in selection.python_tests)


def test_web_tests_that_read_another_application_run_with_it(tmp_path: Path) -> None:
    files = _write(tmp_path, {
        "apps/web/lib/keys.ts": "import table from '../../../openprogram/state/keys.json';\n",
        "apps/web/tests/keys.test.mjs": "import { keys } from '../lib/keys.ts';\n",
        "apps/web/tests/shell.test.mjs": "await readFile(new URL('../../desktop/main/index.js', import.meta.url));\n",
        "apps/web/tests/other.test.mjs": "import '../lib/other.ts';\n",
    })
    shell = select(["apps/desktop/main/index.js"], tmp_path, files)
    assert set(shell.web_tests) == {"apps/web/tests/shell.test.mjs"} and not shell.uncovered
    keys = select(["openprogram/state/keys.json"], tmp_path, files)
    assert set(keys.web_tests) == {"apps/web/tests/keys.test.mjs"} and not keys.uncovered


def test_changed_tests_always_run_and_docs_changes_run_docs_checks(tmp_path: Path) -> None:
    files = _repository(tmp_path)

    changed_test = select(["tests/unit/runtime/test_planner.py"], tmp_path, files)
    assert "tests/unit/runtime/test_planner.py" in changed_test.python_tests

    # A page runs the tests that read it, in either language, and not those that write pages of their own.
    for page in ("docs/start/index.html", "docs/start/index.zh.html"):
        docs = select([page], tmp_path, files)
        assert set(docs.python_tests) == {"tests/unit/config/test_docs.py"}
        assert docs.docs_check == [page]
    full_docs = select(["docs/start/index.html"], tmp_path, files, include_slow=True)
    assert set(full_docs.python_tests) == {
        "tests/unit/config/test_docs.py",
        "tests/contracts/repository/test_layout.py",
    }


def test_web_tests_follow_imports_and_source_paths(tmp_path: Path) -> None:
    files = _write(tmp_path, {
        "apps/web/lib/a.ts": "export const a = 1;\n",
        "apps/web/lib/b.ts": "import { a } from '@/lib/a';\nexport const b = a;\n",
        "apps/web/components/c.tsx": "export const c = 1;\n",
        "apps/web/components/d.tsx": "export const d = 1;\n",
        "apps/web/tests/lib/b.test.mjs": "import { b } from '../../lib/b.ts';\n",
        "apps/web/tests/components/c.test.mjs": (
            "const source = await readFile(join(web, 'components/c.tsx'), 'utf8');\n"
        ),
    })

    selection = select(["apps/web/lib/a.ts", "apps/web/components/c.tsx"], tmp_path, files, include_slow=True)

    assert set(selection.web_tests) == {
        "apps/web/tests/lib/b.test.mjs",
        "apps/web/tests/components/c.test.mjs",
    }
    assert selection.typecheck == ["apps/web/components/c.tsx", "apps/web/lib/a.ts"]

    untested = select(["apps/web/components/d.tsx"], tmp_path, files)
    assert untested.web_tests == {}
    assert untested.typecheck == ["apps/web/components/d.tsx"]


CLI_TEST = ("apps/cli", ["node", "node_modules/vitest/vitest.mjs", "run", "--maxWorkers=2"])
CLI_TYPES = ("apps/cli", ["node", "../../node_modules/typescript/bin/tsc", "--noEmit"])


def test_cli_runs_the_full_locked_suite_and_typecheck_even_for_a_deleted_file(tmp_path):
    files = _repository(tmp_path, {
        "apps/cli/src/screens/REPL.tsx": "",
        "apps/cli/tests/repl/turn.test.ts": "",
        "apps/web/tests/other.test.mjs": "",
    })
    changes = [
        "apps/cli/src/screens/REPL.tsx", "apps/cli/src/deleted.ts",
        "apps/cli/tests/repl/turn.test.ts", "apps/cli/tests/keyHarness.tsx",
        "apps/cli/package.json", "apps/cli/tsconfig.json", "apps/cli/vitest.config.ts",
        "apps/cli/esbuild.config.mjs", "apps/cli/build.mjs", "package.json", "package-lock.json",
    ]
    for change in changes:
        paths = [change]
        selection = select(paths, tmp_path, files, include_slow=True)
        planned = commands(selection, tmp_path, slow=True)
        assert [item for item in planned if item[0] == "apps/cli"] == [CLI_TEST, CLI_TYPES], paths
        assert not selection.uncovered and selection.docs_check == paths
        assert "tests/contracts/repository/test_layout.py" in selection.python_tests
        assert not any(directory == "apps/web" for directory, _ in planned)
    # Minimal default: a single CLI test runs only itself via Vitest; config/dep changes still run full suite.
    single = select(["apps/cli/tests/repl/turn.test.ts"], tmp_path, files)
    single_cli = [item for item in commands(single, tmp_path) if item[0] == "apps/cli"]
    assert single_cli == [
        ("apps/cli", ["node", "node_modules/vitest/vitest.mjs", "run", "--maxWorkers=2", "tests/repl/turn.test.ts"]),
        CLI_TYPES,
    ]
    cfg = select(["apps/cli/package.json"], tmp_path, files)
    assert [item for item in commands(cfg, tmp_path) if item[0] == "apps/cli"] == [CLI_TEST, CLI_TYPES]
    # A deleted/unmatched CLI source runs CLI tsc without invoking the full 79-file suite.
    deleted = select(["apps/cli/src/deleted.ts"], tmp_path, files)
    assert [item for item in commands(deleted, tmp_path) if item[0] == "apps/cli"] == [CLI_TYPES]
    mixed = select([*changes, "apps/web/tests/other.test.mjs", "apps/desktop/src/main.ts"], tmp_path, files, include_slow=True)
    planned = commands(mixed, tmp_path, slow=True)
    assert mixed.uncovered == ["apps/desktop/src/main.ts"]
    assert planned.count(CLI_TEST) == planned.count(CLI_TYPES) == 1
    assert any(directory == "apps/web" and command[-1] == "tests/other.test.mjs" for directory, command in planned)
    unrelated = select(["apps/web/tests/other.test.mjs", "apps/cli/README.md"], tmp_path, files)
    assert not any(directory == "apps/cli" for directory, _ in commands(unrelated, tmp_path))


def test_cli_shared_sources_also_keep_their_existing_web_checks(tmp_path):
    files = _write(tmp_path, {
        "apps/cli/src/ui/keys.ts": "import { table } from '../../../web/lib/keybindings/core';\n"
                                   "import type { Row } from '../../../web/lib/chat/transcript/model/rows.ts';\n"
                                   "import { gone } from '../../../web/lib/gone.ts';",
        "apps/cli/tests/pulls.test.ts": "import { pulls } from '../../web/lib/git/pull-requests.ts';",
        "apps/web/lib/keybindings/core.ts": "import actions from '../../../../openprogram/state/user/keybinding_actions.json';\n"
                                            "import { vim } from '@/lib/vim/vim';",
        "apps/web/lib/vim/vim.ts": "",
        "apps/web/lib/page-only.ts": "",
        "apps/web/lib/chat/transcript/model/rows.ts": "",
        "apps/web/lib/git/pull-requests.ts": "",
        "apps/web/tests/keys.test.mjs": "import '../lib/keybindings/core.ts';",
        "openprogram/state/user/keybinding_actions.json": "{}",
    })
    for change in ("apps/web/lib/keybindings/core.ts", "apps/web/lib/vim/vim.ts",
                   "apps/web/lib/chat/transcript/model/rows.ts", "apps/web/lib/git/pull-requests.ts",
                   "openprogram/state/user/keybinding_actions.json"):
        selection = select([change], tmp_path, files, include_slow=True)
        assert CLI_TEST in commands(selection, tmp_path, slow=True) and not selection.uncovered
        if change.startswith("apps/web/"):
            assert selection.typecheck == [change]
        if change.endswith("core.ts"):
            assert "apps/web/tests/keys.test.mjs" in selection.web_tests

    # Local default selects only the importing CLI test file (not the full suite).
    local_pull = select(["apps/web/lib/git/pull-requests.ts"], tmp_path, files)
    assert ("apps/cli", ["node", "node_modules/vitest/vitest.mjs", "run", "--maxWorkers=2", "tests/pulls.test.ts"]) in commands(local_pull, tmp_path)

    deleted = select(["apps/web/lib/gone.ts"], tmp_path, files, include_slow=True)
    assert CLI_TEST in commands(deleted, tmp_path, slow=True)
    assert CLI_TEST not in commands(select(["apps/web/lib/page-only.ts"], tmp_path, files, include_slow=True), tmp_path, slow=True)


def test_cli_only_command_can_run_without_python_or_web_tests(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(affected_tests, "ROOT", tmp_path)
    monkeypatch.setattr(affected_tests, "repository_files", lambda root: [])
    monkeypatch.setattr(affected_tests, "is_linked_worktree", lambda root: False)
    assert affected_tests.main(["--explain", "apps/cli/src/old.ts"]) == 0
    output = capsys.readouterr().out
    assert "CLI suite and typecheck selected by:\n  apps/cli/src/old.ts" in output
    assert "not covered" not in output and "apps/web" not in output


def _cli_install(root):
    _write(root, {
        "package-lock.json": '{"packages":{"apps/cli/node_modules/vitest":{"version":"4.1.12"},'
                             '"node_modules/typescript":{"version":"5.9.3"}}}',
        "apps/cli/node_modules/vitest/package.json": '{"version":"4.1.12"}',
        "apps/cli/node_modules/vitest/vitest.mjs": "",
        "node_modules/typescript/package.json": '{"version":"5.9.3"}',
        "node_modules/typescript/bin/tsc": "",
    })


def test_cli_worktree_clones_only_its_dependencies_and_isolates_the_test_environment(tmp_path, monkeypatch):
    checkout, tree = tmp_path / "main", tmp_path / "tree"
    _cli_install(checkout)
    _write(checkout, {"apps/web/node_modules/not-for-cli": ""})
    _write(tree, {"package-lock.json": (checkout / "package-lock.json").read_text()})
    monkeypatch.setattr(affected_tests, "main_checkout", lambda root: checkout)
    monkeypatch.setattr(affected_tests.shutil, "which", lambda command: "/bin/node")
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "actual-profile")
    monkeypatch.setenv("NODE_OPTIONS", "--require=/actual-profile/config.js")
    calls = []

    def run(command, directory, *, env):
        assert directory == tree / "apps/cli"
        assert Path(env["HOME"]).is_dir() and env["USERPROFILE"] == env["HOME"]
        assert Path(env["OPENPROGRAM_STATE_DIR"]).is_relative_to(env["HOME"])
        assert "OPENPROGRAM_PROFILE" not in env and "NODE_OPTIONS" not in env
        assert env["npm_config_offline"] == "true"
        calls.append((command, Path(env["HOME"])))
        return 0, ["     Tests  3 passed (3)"]

    monkeypatch.setattr(affected_tests, "_stream", run)
    assert affected_tests.run_planned([CLI_TEST, CLI_TYPES], tree) == 0
    assert sorted(cmd for cmd, _ in calls) == sorted([CLI_TEST[1], CLI_TYPES[1]])
    assert all(not home.exists() for _, home in calls)
    assert not (tree / "apps/web/node_modules").exists()
    for directory, cmd in (CLI_TEST, CLI_TYPES):
        tool = tree / directory / cmd[1]
        assert tool.is_file() and not tool.samefile(checkout / directory / cmd[1])


def test_missing_cli_dependencies_fail_independently_of_web(tmp_path, monkeypatch, capsys):
    _cli_install(tmp_path)
    monkeypatch.setattr(affected_tests, "main_checkout", lambda root: root)
    monkeypatch.setattr(affected_tests.shutil, "which", lambda command: "/bin/node")
    calls = []
    web = ("apps/web", ["node", "--test", "tests/other.test.mjs"])

    def run(command, directory, **kw):
        calls.append(command)
        return 0, ["# tests 2", "    Tests  2 passed (2)"]

    monkeypatch.setattr(affected_tests, "_stream", run)
    planned = [web, CLI_TEST, CLI_TYPES]
    monkeypatch.setattr(affected_tests, "prepare_web", lambda root: "missing Web dependency")
    assert affected_tests.run_planned(planned, tmp_path) == affected_tests.EXIT_UNAVAILABLE
    assert sorted(calls) == sorted([CLI_TEST[1], CLI_TYPES[1]])
    assert "missing Web dependency" in capsys.readouterr().err

    monkeypatch.setattr(affected_tests, "prepare_web", lambda root: None)
    for missing in ("apps/cli/node_modules/vitest/vitest.mjs", "node_modules/typescript/bin/tsc"):
        calls.clear()
        _cli_install(tmp_path)
        (tmp_path / missing).unlink()
        assert affected_tests.run_planned(planned, tmp_path) == affected_tests.EXIT_UNAVAILABLE
        assert calls == [web[1]]
        reason = capsys.readouterr().err
        assert "CLI" in reason and Path(missing).name in reason


def test_cli_rejects_stale_cloned_tools_before_running_them(tmp_path, monkeypatch):
    _cli_install(tmp_path)
    monkeypatch.setattr(affected_tests, "main_checkout", lambda root: root)
    monkeypatch.setattr(affected_tests.shutil, "which", lambda command: "/bin/node")
    (tmp_path / "node_modules/typescript/package.json").write_text('{"version":"1.0.0"}')
    reason = affected_tests.prepare_cli(tmp_path)
    assert reason and "typescript" in reason and "1.0.0" in reason and "5.9.3" in reason


def test_cli_fails_on_test_or_typecheck_failure_and_rejects_empty_runs(tmp_path, monkeypatch, capsys):
    _cli_install(tmp_path)
    monkeypatch.setattr(affected_tests, "main_checkout", lambda root: root)
    monkeypatch.setattr(affected_tests.shutil, "which", lambda command: "/bin/node")
    for statuses, summary, label in [
        ((1, 0), "Tests  1 failed (1)", "Vitest"),
        ((0, 0), "Tests  0 passed (0)", "Vitest"),
        ((0, 0), "Tests  1 skipped (1)", "Vitest"),
        ((0, 1), "Tests  2 passed (2)", "tsc"),
    ]:
        answers = {tuple(CLI_TEST[1]): statuses[0], tuple(CLI_TYPES[1]): statuses[1]}
        monkeypatch.setattr(affected_tests, "_stream", lambda command, *_, **__: (answers.pop(tuple(command)), [summary]))
        assert affected_tests.run_planned([CLI_TEST, CLI_TYPES], tmp_path) == 1
        assert label in capsys.readouterr().out.split("failed: ")[-1]
        assert not answers


def test_a_change_under_the_app_routes_runs_the_scenario_coverage_check(tmp_path: Path) -> None:
    files = _write(tmp_path, {
        "apps/web/app/(shell)/agents/page.tsx": "export default function Page() { return null; }\n",
        "apps/web/lib/a.ts": "export const a = 1;\n",
    })

    routed = select(["apps/web/app/(shell)/agents/page.tsx"], tmp_path, files)
    elsewhere = select(["apps/web/lib/a.ts"], tmp_path, files)

    assert routed.perf_coverage and not elsewhere.perf_coverage
    assert commands(routed, tmp_path)[-2][1][1:] == ["-m", "scripts.testing.perf", "coverage"]
    assert not any(command[1:4] == ["-m", "scripts.testing.perf", "coverage"]
                   for _, command in commands(elsewhere, tmp_path))


def test_commands_cover_each_selected_kind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENPROGRAM_TEST_PROCESSES", raising=False)  # the gate's, when it runs this
    selection = Selection(
        python_tests={"tests/unit/a/test_a.py": "x"},
        web_tests={"apps/web/tests/a.test.mjs": "x"},
        typecheck=["apps/web/a.ts"],
        docs_check=["docs/a.html"],
    )

    planned = commands(selection, tmp_path)

    assert planned[0][1][1:] == [
        "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "scripts.testing.run_order",
        "-n", "auto", "--maxprocesses=3", "--dist", "worksteal",
        "--max-worker-restart=50", "--continue-on-collection-errors",
        "-m", "not live and not browser", "--slow-only-in=", "tests/unit/a/test_a.py",
    ]
    assert planned[1][0] == "apps/web" and planned[1][1][-1] == "tests/a.test.mjs"
    assert "--test-concurrency=2" in planned[1][1]
    assert planned[2] == ("apps/web", ["node", "../../node_modules/typescript/bin/tsc", "--noEmit", "-p", "."])
    assert affected_tests._label(planned[2][1]) == "tsc" and affected_tests._label(CLI_TYPES[1]) == "CLI tsc"
    assert planned[3][1][1:] == ["-m", "scripts.docs_site.check", "docs/a.html"]


def test_every_kind_of_change_runs_the_contracts_and_the_docs_check(tmp_path: Path) -> None:
    files = _repository(tmp_path, {
        "apps/web/lib/a.ts": "export const a = 1;\n",
    })
    for change in ("apps/web/lib/a.ts", "docs/start/index.html", "AGENTS.md", "openprogram/other.py"):
        selection = select([change], tmp_path, files, include_slow=True)
        assert "tests/contracts/repository/test_layout.py" in selection.python_tests, change
        assert selection.docs_check == [change]
        local = select([change], tmp_path, files)
        assert local.docs_check == [change]
        assert "tests/contracts/repository/test_layout.py" not in local.python_tests, change

    nothing = select([], tmp_path, files)
    assert not nothing.python_tests and not nothing.docs_check


def test_docs_check_keeps_the_scope_it_was_asked_for(tmp_path: Path) -> None:
    named = Selection(docs_check=["a.py"])
    range_ = Selection(docs_check=["a.py"], docs_scope=["--base", "dev~3"])
    worktree = Selection(docs_check=["a.py"], docs_scope=[])

    assert commands(named, tmp_path)[0][1][2:] == ["scripts.docs_site.check", "a.py"]
    assert commands(range_, tmp_path)[0][1][2:] == ["scripts.docs_site.check", "--base", "dev~3"]
    assert commands(worktree, tmp_path)[0][1][2:] == ["scripts.docs_site.check"]


def test_python_tests_that_run_node_are_recognised(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text("subprocess.run(['node', '-e', ''])\n")
    (tmp_path / "tests/test_b.py").write_text("import _asar_helper\n")
    (tmp_path / "tests/_asar_helper.py").write_text("x = '@electron/asar'\n")
    (tmp_path / "tests/test_c.py").write_text("assert True\n")
    assert affected_tests.needs_node(tmp_path, "tests/test_a.py")
    assert affected_tests.needs_node(tmp_path, "tests/test_b.py")
    assert not affected_tests.needs_node(tmp_path, "tests/test_c.py")


def test_node_tests_are_left_out_and_counted_when_node_is_unavailable(tmp_path, monkeypatch, capsys):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_a.py").write_text("x = 'node_modules'\n")
    (tmp_path / "tests/test_c.py").write_text("assert True\n")
    monkeypatch.setattr(affected_tests, "prepare_web", lambda root: "node is not on PATH")
    ran = []
    monkeypatch.setattr(affected_tests, "_stream", lambda command, directory, env: (ran.append(command), (0, []))[1])
    planned = [(".", ["python", "-m", "pytest", "tests/test_a.py", "tests/test_c.py"])]
    assert affected_tests.run_planned(planned, tmp_path) == affected_tests.EXIT_UNAVAILABLE
    assert ran == [["python", "-m", "pytest", "tests/test_c.py"]]
    assert "COULD NOT RUN 1 Python test files" in capsys.readouterr().err


def test_a_changed_test_file_runs_whole_and_the_rest_skip_slow_tests(tmp_path: Path) -> None:
    selection = Selection(python_tests={
        "tests/unit/a/test_a.py": "changed test file",
        "tests/unit/b/test_b.py": "imports openprogram.b",
    })

    ((_directory, command),) = commands(selection, tmp_path)

    # test_run_order.py runs a pytest with this option.
    assert command[-3:] == ["--slow-only-in=tests/unit/a/test_a.py", "tests/unit/a/test_a.py", "tests/unit/b/test_b.py"]
    assert affected_tests.proved_by(".", command, None)["python"] == {
        "tests/unit/a/test_a.py": "whole", "tests/unit/b/test_b.py": "fast"}
    (everything,) = (command for _directory, command in commands(selection, tmp_path, slow=True))
    assert everything[-2:] == ["tests/unit/a/test_a.py", "tests/unit/b/test_b.py"]
    assert "slow" not in " ".join(everything)
    assert set(affected_tests.proved_by(".", everything, None)["python"].values()) == {"whole"}


def test_performance_gates_check_changed_web_sources_and_worker_modules(tmp_path: Path) -> None:
    files = _repository(tmp_path, {
        "apps/web/components/sidebar/sidebar.tsx": "export const A = 1;\n",
        "apps/web/tests/sidebar.test.mjs": "import '../components/sidebar/sidebar.tsx';\n",
    })
    changed = ["apps/web/components/sidebar/sidebar.tsx", "apps/web/tests/sidebar.test.mjs",
               "openprogram/other.py", "scripts/docs_site/nav.py"]
    selection = select(changed, tmp_path, files)

    assert selection.lint_ratchet == ["apps/web/components/sidebar/sidebar.tsx"]
    assert selection.async_blocking == ["openprogram/other.py"]
    planned = commands(selection, tmp_path)
    assert ("apps/web", ["node", "scripts/lint/ratchet.mjs", "apps/web/components/sidebar/sidebar.tsx"]) in planned
    assert any(argv[1:] == ["-m", "scripts.checks.async_blocking", "openprogram/other.py"]
               for _directory, argv in planned)


def test_counted_work_is_held_for_what_can_change_it(tmp_path: Path) -> None:
    files = {
        "openprogram/a.py": "",
        "openprogram/keys.json": "",
        "openprogram/operations/worker/main.py": "",
        "openprogram/state/store/session/store.py": "",
        "apps/web/components/a.tsx": "",
        "apps/web/app/page.tsx": "",
        "apps/web/lib/chat/store.ts": "",
        "apps/web/tests/perf/perf-budgets.json": "{}",
        "docs/a.html": "",
        "tests/unit/test_a.py": "",
        "scripts/testing/perf/work_paths.py": "",
        "scripts/testing/perf/page_work.py": "",
    }
    _write(tmp_path, files)

    def held(path: str, base: str | None = None, *, include_slow: bool = False, fast: bool = False) -> list[list[str]]:
        sel = select([path], tmp_path, sorted(files), include_slow=include_slow, fast=fast)
        return [command[3:] for _directory, command in commands(sel, tmp_path, base=base)
                if command[1:3] == ["-m", "scripts.testing.perf"] and command[3] in {"worker", "page"}]

    assert held("openprogram/operations/worker/main.py", "abc") == [["worker", "--base", "abc"]]
    assert held("openprogram/state/store/session/store.py") == [["worker", "--base", "HEAD"]]
    assert held("scripts/testing/perf/work_paths.py") == [["worker", "--base", "HEAD"]]
    assert held("apps/web/app/page.tsx") == [["page", "--base", "HEAD"]]
    assert held("apps/web/lib/chat/store.ts") == [["page", "--base", "HEAD"]]
    assert held("scripts/testing/perf/page_work.py") == [["page", "--base", "HEAD"]]
    assert held("apps/web/tests/perf/perf-budgets.json") == [["worker", "--base", "HEAD"], ["page", "--base", "HEAD"]]
    # Non-hot-path modules skip counted work by default, and run it under --slow/--full.
    assert held("openprogram/a.py", "abc") == []
    assert held("openprogram/a.py", "abc", include_slow=True) == [["worker", "--base", "abc"]]
    assert held("apps/web/components/a.tsx") == []
    assert held("apps/web/components/a.tsx", include_slow=True) == [["page", "--base", "HEAD"]]
    assert held("openprogram/keys.json") == []
    assert held("openprogram/keys.json", include_slow=True) == [["worker", "--base", "HEAD"], ["page", "--base", "HEAD"]]
    # --fast skips counted work even for hot-path modules and budget files.
    assert held("openprogram/operations/worker/main.py", fast=True) == []
    assert held("apps/web/tests/perf/perf-budgets.json", fast=True) == []
    assert held("docs/a.html") == held("tests/unit/test_a.py") == []


def test_mobile_and_heavy_tests_stay_scoped_unless_relevant_or_full(tmp_path: Path) -> None:
    files = _repository(tmp_path, {
        "openprogram/unrelated.py": "VAL = 1\n",
        "openprogram/interfaces/server/owner_auth.py": "AUTH = 1\n",
        "openprogram/models/gateway/agents/claude.py": "CLAUDE = 1\n",
        "apps/mobile/ios/Client.swift": "// swift\n",
        "tests/integration/mobile/test_ios_send.py": (
            "from openprogram.unrelated import VAL\n"
            "from openprogram.interfaces.server.owner_auth import AUTH\n"
            "SWIFT = 'apps/mobile/ios/Client.swift'\n"
            "def test_ios(): pass\n"
        ),
        "tests/component/runtime/harnesses/test_agents_on_machines.py": (
            "from openprogram.unrelated import VAL\n"
            "from openprogram.models.gateway.agents.claude import CLAUDE\n"
            "def test_agents(): pass\n"
        ),
    })

    unrelated = select(["openprogram/unrelated.py"], tmp_path, files, include_contracts=False)
    assert "tests/integration/mobile/test_ios_send.py" not in unrelated.python_tests
    assert "tests/component/runtime/harnesses/test_agents_on_machines.py" not in unrelated.python_tests
    assert any("deferred 2 integration/heavy" in note for note in unrelated.notes)

    full = select(["openprogram/unrelated.py"], tmp_path, files, include_contracts=False, include_slow=True)
    assert "tests/integration/mobile/test_ios_send.py" in full.python_tests
    assert "tests/component/runtime/harnesses/test_agents_on_machines.py" in full.python_tests

    # Directly related domain files and mobile app files still select them.
    wire = select(["openprogram/interfaces/server/owner_auth.py"], tmp_path, files, include_contracts=False)
    assert "tests/integration/mobile/test_ios_send.py" in wire.python_tests
    swift = select(["apps/mobile/ios/Client.swift"], tmp_path, files, include_contracts=False)
    assert "tests/integration/mobile/test_ios_send.py" in swift.python_tests
    harnesses = select(["openprogram/models/gateway/agents/claude.py"], tmp_path, files, include_contracts=False)
    assert "tests/component/runtime/harnesses/test_agents_on_machines.py" in harnesses.python_tests


def test_counted_work_over_its_budget_is_named_without_its_numbers() -> None:
    command = [sys.executable, "-m", "scripts.testing.perf", "worker", "--base", "abc"]
    lines = ["worker: 15 paths counted in 40 s (run 1, load 3)\n",
             "send: files_opened is over its budget\n", "    budget 155, now 196; grew most: x.py read: 41, was 0\n",
             "send: fsyncs was raised under its old reason\n", "    budget 22, now 30\n"]
    failed = judge(".", command, 1, lines)
    assert failed is not None and failed.complete
    assert failed.failures == ["send: files_opened is over its budget", "send: fsyncs was raised under its old reason"]
    assert details_of(command, lines)["send: files_opened is over its budget"] == (
        "budget 155, now 196; grew most: x.py read: 41, was 0")
    stopped = judge(".", command, 1, ["RuntimeError: the Worker ended\n"])
    assert stopped is not None and not stopped.complete
    assert details_of(["node", "--test"], lines) == {}


def test_a_count_over_budget_on_the_parent_excuses_no_further_growth() -> None:
    def numbers(now: str, passes: str = " (up to 1,650 passes)") -> str:
        return f"budget 1,500{passes}, now {now}; grew most: x.py read: 41, was 0"

    assert adds_work(numbers("4,000"), numbers("2,000"))
    assert not adds_work(numbers("2,150"), numbers("2,000")), "within the tolerance of the budget"
    assert adds_work(numbers("2,001", passes=""), numbers("2,000", passes=""))
    assert not adds_work("budget 1,500, now 2,000; say why in its reason", numbers("2,000"))


def test_a_change_to_the_rules_or_baselines_checks_every_file(tmp_path: Path) -> None:
    files = _repository(tmp_path)
    selection = select(["apps/web/scripts/lint/baseline.json", "scripts/checks/async_blocking_baseline.json"],
                       tmp_path, files)

    assert selection.lint_ratchet == ["--all"]
    assert selection.async_blocking == ["--all"]
    planned = commands(selection, tmp_path)
    assert ("apps/web", ["node", "scripts/lint/ratchet.mjs", "--all"]) in planned
    assert any(argv[1:] == ["-m", "scripts.checks.async_blocking"] for _directory, argv in planned)
    assert {affected_tests._label(argv) for _directory, argv in planned} >= {"lint ratchet", "async blocking check"}


def test_live_tests_are_excluded_from_offline_selection_with_note(tmp_path: Path) -> None:
    files = _repository(tmp_path, {
        "tests/live/context/test_live_compaction.py": (
            "from openprogram.runtime.engine import run\n"
            "def test_live(): pass\n"
        ),
    })

    for changed in (["openprogram/runtime/engine.py"], ["tests/live/context/test_live_compaction.py"]):
        selection = select(changed, tmp_path, files)
        assert not any(path.startswith("tests/live/") for path in selection.python_tests)

    live_edit = select(["tests/live/context/test_live_compaction.py"], tmp_path, files)
    assert any("scripts.testing.live_tests" in note for note in live_edit.notes)


PYTEST = ["python", "-m", "pytest", "-n", "auto", "tests/a/test_a.py"]


@pytest.mark.parametrize(("directory", "command", "output", "failures", "files"), [
    (".", PYTEST, """\
FAILED tests/a/test_a.py::test_one[x - y] - AssertionError: [no] - 1
FAILED tests/a/test_a.py::TestB::test_two
ERROR tests/a/test_a.py::TestB::test_two - RuntimeError
ERROR tests/b/test_b.py - ImportError while importing
FAILED to open a file
3 failed, 9 passed in 0.38s
""", ["tests/a/test_a.py::test_one[x - y]", "tests/a/test_a.py::TestB::test_two", "tests/b/test_b.py"],
     ["tests/a/test_a.py", "tests/b/test_b.py"]),
    ("apps/web", ["node", "--test", "tests/a.test.mjs"], """\
\x1b[31m✖ one (0.8ms)\x1b[39m
ℹ tests 4
✖ failing tests:

test at tests/a.test.mjs:2:1
\x1b[31m✖ one (0.826709ms)\x1b[39m
  AssertionError [ERR_ASSERTION]: 1 == 2
""", ["tests/a.test.mjs: one"], ["tests/a.test.mjs"]),
    ("apps/web", affected_tests.WEB_TYPECHECK, """\
lib/a.ts(3,1): error TS2322: Type 'string'.
lib/a.ts(9,1): error TS2322: Type 'string'.
""", ["lib/a.ts: error TS2322: Type 'string'.", "lib/a.ts: error TS2322: Type 'string'. (2)"], []),
    ("apps/web", ["node", affected_tests.LINT_RATCHET, "a.ts"], """\
a.ts: no-undef 5, the baseline allows 4
  3:1 'x' is not defined
""", ["a.ts: no-undef 5, the baseline allows 4"], []),
    (".", ["python", "-m", "scripts.docs_site.check", "docs/a.html"], """\
docs/a.html:12: error format.style: a style attribute. Fix: use a class.
docs/a.html:14: warning content.band: long. Fix: split it.
""", ["docs/a.html: error format.style: a style attribute. Fix: use a class."], []),
])
def test_failures_are_named_without_their_position(directory, command, output, failures, files) -> None:
    failed = judge(directory, command, 1, output.splitlines(keepends=True))

    assert failed is not None
    assert (failed.failures, failed.files, failed.complete) == (failures, files, True)


#: Printed by Vitest 4.1 for a failed test, a file that cannot be loaded and an error no test waited for.
VITEST = """\
 ❯ tests/bad.test.ts (2 tests | 1 failed) 6ms
     × is wrong > here 5ms
 ✓ tests/unhandled.test.ts (1 test) 22ms
 ❯ tests/load.test.ts (0 test)

⎯⎯⎯⎯⎯⎯ Failed Suites 1 ⎯⎯⎯⎯⎯⎯⎯

 FAIL  tests/load.test.ts [ tests/load.test.ts ]
Error: Cannot find module './nowhere' imported from /tree/apps/cli/tests/load.test.ts
 ❯ tests/load.test.ts:1:1

⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯

 FAIL  tests/bad.test.ts > a group > is wrong > here
AssertionError: expected 1 to be 2 // Object.is equality

⎯⎯⎯⎯⎯⎯ Unhandled Errors ⎯⎯⎯⎯⎯⎯

Vitest caught 1 unhandled error during the test run.
This might cause false positive tests. Resolve unhandled errors to make sure your tests are not affected.

⎯⎯⎯⎯ Unhandled Rejection ⎯⎯⎯⎯⎯
TypeError: nobody waits
 ❯ tests/unhandled.test.ts:2:55

This error originated in "tests/unhandled.test.ts" test file. It doesn't mean the error was thrown inside the file itself, but while it was running.
The latest test that might've caused the error is "leaves a rejection". It might mean one of the following:
- The error was thrown, while Vitest was running this test.
⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯

 Test Files  2 failed | 1 passed (3)
      Tests  1 failed | 2 passed (3)
     Errors  1 error
""".splitlines(keepends=True)


def test_the_terminal_suite_names_what_failed_also_an_error_no_test_waited_for() -> None:
    failed = judge(*CLI_TEST, 1, VITEST)
    assert failed is not None and failed.complete
    assert failed.failures == ["tests/load.test.ts", "tests/bad.test.ts: a group > is wrong > here",
                               "tests/unhandled.test.ts: unhandled error"]
    assert failed.files == ["tests/bad.test.ts", "tests/load.test.ts", "tests/unhandled.test.ts"]
    assert details_of(CLI_TEST[1], VITEST) == {
        "tests/unhandled.test.ts: unhandled error": "TypeError: nobody waits (while or after 'leaves a rejection' ran)"}

    # Every test passed, and still the exit status is 1.
    alone = [line for line in VITEST[VITEST.index("⎯⎯⎯⎯⎯⎯ Unhandled Errors ⎯⎯⎯⎯⎯⎯\n"):] if "originated" not in line and "latest" not in line]
    failed = judge(*CLI_TEST, 1, alone)
    assert failed is not None and failed.complete and failed.failures == ["unhandled error"]
    assert failed.files == [], "no file is known: the whole suite answers again"

    silent = judge(*CLI_TEST, 1, ["Segmentation fault\n"])
    assert silent is not None and not silent.complete
    types = judge(*CLI_TYPES, 2, ["src/a.ts(3,1): error TS2322: Type 'string'.\n"])
    assert types is not None and types.complete and types.failures == ["src/a.ts: error TS2322: Type 'string'."]


def test_the_commands_run_side_by_side_within_one_budget(tmp_path: Path, monkeypatch, capsys) -> None:
    """Every output is printed whole, in the same order whatever ends first, and one failure loses nothing."""
    import threading

    monkeypatch.setenv("OPENPROGRAM_TEST_PROCESSES", "4")
    monkeypatch.setattr(affected_tests, "prepare_web", lambda root: None)
    lock, running, most, ends = threading.Lock(), [], [], []
    others_ended, two_at_once = threading.Event(), threading.Barrier(2, timeout=30)

    def stream(command, directory, **_):
        label = affected_tests._label(command)
        with lock:
            running.append(label)
            most.append(list(running))
        if label == "pytest":
            assert others_ended.wait(30), "the others run while the tests do"
        elif label in ("lint ratchet", "docs check"):
            two_at_once.wait()
        with lock:
            running.remove(label)
            ends.append(label)
            if len(ends) == 6:
                others_ended.set()
        return int(label in ("tsc", "docs check")), [f"{label} says one\n", f"{label} says two\n", "ℹ tests 2\n"]

    monkeypatch.setattr(affected_tests, "_stream", stream)
    selection = Selection(python_tests={ENGINE: "x"}, web_tests={"apps/web/tests/a.test.mjs": "x"}, typecheck=["apps/web/a.ts"],
                          docs_check=["a"], lint_ratchet=["--all"], async_blocking=["--all"], worker_work=True)
    report: dict = {}
    assert affected_tests.run_planned(commands(selection, tmp_path), tmp_path, report=report) == 1

    assert ends[-1] == "pytest" and most[:2] == [[affected_tests.WORKER_WORK], ["pytest"]], "the counted work is alone"
    beside = [sum(affected_tests.PROCESSORS.get(label, 1) for label in now if label != "pytest") for now in most[1:]]
    assert max(beside) == 2, "half as many processors as there are processes of pytest"
    output = capsys.readouterr().out
    said = [line.removesuffix(" says one") for line in output.splitlines() if line.endswith(" says one")]
    assert sorted(said[:5]) == sorted(["tsc", "lint ratchet", "async blocking check", "docs check", affected_tests.WORKER_WORK])
    assert said[5:] == ["node --test", "pytest"]
    assert all(f"{label} says one\n{label} says two\n" in output for label in said)
    assert output.rstrip().endswith("failed: tsc, docs check")
    assert sorted(affected_tests._label(failed["command"]) for failed in report["failed"]) == ["docs check", "tsc"]
    assert set(report["seconds"]) == set(said)


def test_other_commands_get_half_as_many_processors_as_there_are_test_processes() -> None:
    from types import SimpleNamespace

    def starts(label: str, running: list[str], processes: int) -> bool:
        return affected_tests._may_start(SimpleNamespace(label=label), [SimpleNamespace(label=one) for one in running], processes)

    assert starts("pytest", ["tsc", "docs check"], 1) and starts("tsc", ["pytest"], 1), "one other command always runs"
    assert not starts("tsc", ["pytest", "docs check"], 3) and starts("tsc", ["docs check"], 3)
    assert starts("tsc", ["pytest", "docs check"], 4) and not starts("tsc", ["pytest", "docs check", "lint ratchet"], 4)
    assert starts(affected_tests.WORKER_WORK, [], 1) and not starts(affected_tests.WORKER_WORK, ["docs check"], 9)
    assert not starts("pytest", [affected_tests.WORKER_WORK], 9) and not starts("docs check", [affected_tests.PAGE_WORK], 9)
    assert starts("node --test", ["pytest", "tsc"], 6) and not starts("node --test", ["pytest", "tsc"], 4), "it runs two files at a time"


def test_an_error_in_one_command_ends_the_others(tmp_path: Path, monkeypatch) -> None:
    sleeper = [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)", "scripts.docs_site.check"]
    monkeypatch.setenv("OPENPROGRAM_TEST_PROCESSES", "2")
    planned = [(".", sleeper), (".", ["/nowhere/python", "-m", "scripts.checks.async_blocking"])]
    with pytest.raises(FileNotFoundError):
        affected_tests.run_planned(planned, tmp_path)
    assert not affected_tests._RUNNING


def test_a_command_that_stopped_early_is_not_complete() -> None:
    interrupted = judge(".", PYTEST, 2, ["ERROR tests/a/test_a.py\n", "Interrupted: 1 error during collection\n"])
    unnamed = judge("apps/web", affected_tests.WEB_TYPECHECK, 1, ["Segmentation fault\n"])
    # One file cannot be loaded, and pytest-xdist therefore ran none of the others.
    mismatch = judge(".", PYTEST, 1, [
        "ERROR tests/a/test_a.py - ImportError while importing test module\n",
        "ERROR gw1 - Different tests were collected between gw0 and gw1. The difference...\n"])

    # A test over its time limit ends its worker and is named. After too many of them pytest-xdist
    # starts no new worker, says nothing and exits as if the others had passed.
    ended = ["worker 'gw0' crashed while running 'tests/a/test_a.py::test_one'\n", "FAILED tests/a/test_a.py::test_one\n"]
    judged = judge(".", PYTEST, 1, ended)
    gave_up = judge(".", PYTEST, 1, ended * (affected_tests.WORKER_RESTARTS + 1))

    assert judged is not None and judged.complete and judged.failures == ["tests/a/test_a.py::test_one"]
    assert gave_up is not None and not gave_up.complete
    assert interrupted is not None and not interrupted.complete
    assert unnamed is not None and not unnamed.complete and unnamed.failures == []
    assert mismatch is not None and not mismatch.complete


def test_type_errors_are_a_finished_run_although_tsc_exits_2() -> None:
    failed = judge("apps/web", affected_tests.WEB_TYPECHECK, 2, ["lib/a.ts(3,1): error TS2322: Type 'string'.\n"])

    assert failed is not None and failed.complete


def test_a_run_without_tests_passes_only_when_markers_left_them_out() -> None:
    assert judge(".", PYTEST, 5, ["no tests ran in 0.33s\n"]) is not None
    assert judge(".", PYTEST, 5, ["1 deselected in 0.01s\n"]) is None
    assert judge(".", [*PYTEST, affected_tests.SLOW_ONLY_IN], 5, ["no tests ran in 0.33s\n"]) is None
    assert judge("apps/web", ["node", "--test", "a"], 0, ["ℹ tests 0\n"]) is not None
    assert judge("apps/web", ["node", "--test", "a"], 0, ["ℹ tests 2\n"]) is None


def test_the_report_lists_what_failed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(affected_tests, "ROOT", tmp_path)
    monkeypatch.setattr(affected_tests, "is_linked_worktree", lambda root: True)
    monkeypatch.setattr(affected_tests, "repository_files", lambda root: files)
    files = _repository(tmp_path)

    def stream(command, directory, **_):
        if "tests/unit/runtime/test_planner.py" not in command:
            return 0, []
        return 1, ["FAILED tests/unit/runtime/test_planner.py::test_x - assert 0\n"]

    monkeypatch.setattr(affected_tests, "_stream", stream)
    target = tmp_path / "report.json"

    assert affected_tests.main(["openprogram/runtime/planner.py", "apps/cli/a.ts", "--run", "--report", str(target)]) == 1

    report = json.loads(target.read_text())
    assert report["selection_seconds"] >= 0
    assert report["uncovered"] == ["apps/cli/a.ts"] and report["unavailable"] is None
    (failed,) = report["failed"]
    assert failed["files"] == ["tests/unit/runtime/test_planner.py"] and failed["complete"]


def test_a_web_test_that_never_ends_is_ended(tmp_path: Path) -> None:
    selection = Selection(web_tests={"apps/web/tests/a.test.mjs": "changed test file"})
    ((_directory, command),) = commands(selection, tmp_path)
    assert f"--test-timeout={affected_tests.WEB_FILE_LIMIT_MS}" in command


@gate_runs_here
def test_a_gate_retry_cannot_run_the_terminal_with_the_callers_profile(tmp_path, monkeypatch):
    from dataclasses import asdict
    from types import SimpleNamespace

    from scripts.testing import gate

    tree = SimpleNamespace(path=tmp_path / "tree", parent=tmp_path / "parent", main=tmp_path, place=lambda *_: None,
                           environment=lambda: {gate.PROCESSES: "3"},
                           common=tmp_path / "git", fingerprint=lambda _: "same", content=lambda _: "parent tree")
    tree.common.mkdir()
    tree.path.mkdir()
    workspace, command = CLI_TEST
    failed = judge(workspace, command, 0, ["Tests 0 passed"])
    assert failed and not failed.complete
    attempts = []
    nothing = {"python": {}, "web": [], "commands": [], "scopes": {}}

    class Commands:
        def run(self, cmd, directory, *, env=None, title="", started=None):
            if "--progress" in cmd:
                Path(cmd[-1]).write_text("".join(json.dumps(line) + "\n" for line in (
                    {"plan": [["CLI Vitest", False]], "pytest": [], "first": [], "uncovered": [], "untouched": [],
                     "unavailable": None, "passed": nothing},
                    {"command": "CLI Vitest", "first": False, "seconds": 1.0, "passed": nothing, "failed": asdict(failed), "details": {}})))
                return 1, []
            assert directory == tree.path / workspace and cmd == command
            assert env is not None and env["HOME"] != str(Path.home())
            assert "NODE_OPTIONS" not in env and "OPENPROGRAM_PROFILE" not in env
            attempts.append(Path(env["HOME"]))
            assert attempts[0].is_dir()
            return 0, ["Tests 0 passed"]

        def close(self):
            pass

    monkeypatch.setenv("OPENPROGRAM_PROFILE", "test-foreign-profile")
    monkeypatch.setenv("NODE_OPTIONS", "--require=/test-foreign-profile/start.cjs")
    monkeypatch.setattr(gate, "Commands", Commands)
    assert gate.judge_change(tree, "previous", "candidate") is None
    assert len(attempts) == 1 and not attempts[0].exists()


# ------------------------------------------------ what earlier runs proved

ENGINE, PLANNER = "tests/unit/runtime/test_engine.py", "tests/unit/runtime/test_planner.py"
LAYOUT = "tests/contracts/repository/test_layout.py"


def _proven(tmp_path: Path, monkeypatch, since: list[str], passed: dict, extra: dict[str, str] | None = None):
    files = _repository(tmp_path, extra)
    monkeypatch.setattr(affected_tests, "changed_files", lambda root, commit: since)
    run = {"commit": "abc", "passed": {"python": {}, "web": [], "commands": [], **passed}}
    return affected_tests.proven_by([run], tmp_path, files, affected_tests.Graphs.of(tmp_path, files))


def test_a_result_holds_until_a_change_reaches_the_test(tmp_path: Path, monkeypatch) -> None:
    passed = {"python": {ENGINE: "fast", PLANNER: "fast", LAYOUT: "fast"}}
    assert set(_proven(tmp_path, monkeypatch, ["openprogram/runtime/planner.py"], passed).python) == {LAYOUT}
    assert set(_proven(tmp_path, monkeypatch, ["openprogram/other.py"], passed).python) == {ENGINE, PLANNER, LAYOUT}
    assert set(_proven(tmp_path, monkeypatch, [PLANNER], passed).python) == {ENGINE, LAYOUT}


def test_no_result_holds_for_a_test_that_executed_the_change(tmp_path: Path, monkeypatch) -> None:
    """However many did, and though imports do not lead to it: a choice may leave some out, a proof may not."""
    from scripts.testing import executed_code

    layout = dict.fromkeys([LAYOUT, *(f"tests/unit/test_{number}.py" for number in range(affected_tests.ENOUGH_TESTS + 5))], "executed it")
    reached = executed_code.Reached(tests=layout, weight=dict.fromkeys(layout, 1.0), parts={"it": set(layout)}, recorded={*layout, ENGINE})
    monkeypatch.setattr(executed_code, "reached_by", lambda *_arguments: reached)
    passed = {"python": {ENGINE: "fast", LAYOUT: "fast"}}
    reached.size = {LAYOUT: 1000}
    assert set(_proven(tmp_path, monkeypatch, ["openprogram/runtime/planner.py"], passed).python) == {ENGINE}


@pytest.mark.parametrize("path", [
    "tests/unit/conftest.py", "tests/unit/deep/er/conftest.py", "pyproject.toml", "uv.lock", "package-lock.json",
    "apps/web/package.json", "scripts/testing/affected_tests.py", "tests/support/loaded.py",
])
def test_what_can_turn_any_result_voids_them_all(tmp_path: Path, monkeypatch, path: str) -> None:
    passed = {"python": {ENGINE: "whole"}, "commands": ["tsc", "CLI tsc", "CLI Vitest"]}
    proven = _proven(tmp_path, monkeypatch, [path], passed, {
        "tests/conftest.py": "from tests.support import loaded\n", "tests/support/loaded.py": ""})
    assert not proven.python and not proven.commands


@pytest.mark.parametrize(("path", "reached"), [
    ("tests/conftest.py", {ENGINE, PLANNER, LAYOUT}),
    ("tests/support/loaded.py", {ENGINE, PLANNER, LAYOUT}),
    ("tests/unit/conftest.py", {ENGINE, PLANNER}),
])
def test_what_acts_on_every_test_selects_every_test(tmp_path: Path, path: str, reached: set[str]) -> None:
    """A guard that tests/conftest.py installs was changed and only the files that import it ran."""
    files = _repository(tmp_path, {
        "tests/conftest.py": "from tests.support import loaded\n", "tests/support/loaded.py": "",
        "tests/unit/conftest.py": ""})
    selected = affected_tests.select([path], tmp_path, files, include_contracts=False).python_tests
    assert {ENGINE, PLANNER, LAYOUT} & set(selected) == reached


def test_a_commit_git_no_longer_has_proves_nothing(tmp_path: Path, monkeypatch) -> None:
    def gone(root, commit):
        raise affected_tests.subprocess.CalledProcessError(128, "git diff")

    files = _repository(tmp_path)
    monkeypatch.setattr(affected_tests, "changed_files", gone)
    run = {"commit": "abc", "passed": {"python": {ENGINE: "whole"}, "web": [], "commands": []}}
    assert not affected_tests.proven_by([run], tmp_path, files, affected_tests.Graphs.of(tmp_path, files)).python


@pytest.mark.parametrize(("since", "held"), [
    ("openprogram/other.py", {"tsc", "CLI tsc", "CLI Vitest"}),
    ("apps/web/lib/a.ts", {"CLI tsc", "CLI Vitest"}),
    ("apps/web/lib/table.json", {"CLI tsc", "CLI Vitest"}),
    ("apps/web/lib/plain.mjs", {"CLI tsc", "CLI Vitest"}),
    ("apps/web/tests/a.test.mjs", {"tsc", "CLI tsc", "CLI Vitest"}),
    ("openprogram/state/keys.json", {"CLI tsc", "CLI Vitest"}),
    ("apps/cli/src/a.ts", {"tsc"}),
])
def test_a_check_of_a_whole_application_holds_while_it_is_unchanged(tmp_path, monkeypatch, since, held) -> None:
    proven = _proven(tmp_path, monkeypatch, [since], {"commands": ["tsc", "CLI tsc", "CLI Vitest"]}, {
        "apps/web/lib/keys.ts": "import table from '../../../openprogram/state/keys.json';\n"})
    assert set(proven.commands) == held


@pytest.mark.parametrize(("since", "held"), [
    ("docs/a.html", {"lint ratchet", "async blocking check", affected_tests.WORKER_WORK, affected_tests.PAGE_WORK}),
    ("openprogram/other.py", {"lint ratchet", affected_tests.PAGE_WORK}),
    ("apps/web/lib/a.ts", {"async blocking check", affected_tests.WORKER_WORK}),
    ("scripts/checks/async_blocking.py", {"lint ratchet", affected_tests.WORKER_WORK, affected_tests.PAGE_WORK}),
    ("apps/web/tests/perf/perf-budgets.json", {"lint ratchet", "async blocking check"}),
])
def test_a_check_holds_until_what_it_looks_at_changes(tmp_path, monkeypatch, since, held) -> None:
    before = {"lint ratchet": ["apps/web/lib/a.ts", "apps/web/lib/b.ts"], "async blocking check": ["openprogram/other.py"],
              affected_tests.WORKER_WORK: [], affected_tests.PAGE_WORK: []}
    proven = _proven(tmp_path, monkeypatch, [since], {"scopes": before})
    selection = Selection(lint_ratchet=["apps/web/lib/a.ts"], async_blocking=["openprogram/other.py"], worker_work=True, page_work=True)
    left, reused = affected_tests.without_proven(selection, proven)
    assert set(reused["scopes"]) == held
    assert {label for label, name in affected_tests.SCOPED_COMMANDS.items() if not getattr(left, name)} == held

    # A file it was not asked about then is not answered for now.
    wider, _reused = affected_tests.without_proven(Selection(lint_ratchet=["apps/web/lib/a.ts", "apps/web/lib/c.ts"]), proven)
    assert wider.lint_ratchet == ["apps/web/lib/a.ts", "apps/web/lib/c.ts"]


def test_only_a_whole_result_answers_for_a_changed_test_and_none_for_a_contract() -> None:
    selection = Selection(
        python_tests={ENGINE: affected_tests.CHANGED_TEST, PLANNER: "imports x", LAYOUT: "contracts always run"},
        web_tests={"apps/web/tests/a.test.mjs": "changed test file"}, typecheck=["apps/web/a.ts"], cli_changes=["apps/cli/a.ts"])
    fast = affected_tests.Proven(python=dict.fromkeys((ENGINE, PLANNER, LAYOUT), ("fast", "abc")),
                                 web={"apps/web/tests/a.test.mjs": "abc"}, commands={"tsc": "abc", "CLI tsc": "abc"})
    left, reused = affected_tests.without_proven(selection, fast)
    assert set(left.python_tests) == {ENGINE, LAYOUT} and not left.web_tests and not left.typecheck
    assert left.cli_changes, "the terminal's two checks are planned together"
    assert reused == {"python": {PLANNER: "fast"}, "web": ["apps/web/tests/a.test.mjs"], "commands": ["tsc"], "scopes": {}}
    whole = affected_tests.Proven(python=dict.fromkeys((ENGINE, PLANNER, LAYOUT), ("whole", "abc")))
    assert set(affected_tests.without_proven(selection, whole)[0].python_tests) == {LAYOUT}
    assert set(affected_tests.without_proven(selection, fast, slow=True)[0].python_tests) == {ENGINE, PLANNER, LAYOUT}


def test_the_two_parts_of_a_run_hold_the_whole_selection_once() -> None:
    selection = Selection(
        python_tests={ENGINE: affected_tests.CHANGED_TEST, PLANNER: "imports x", LAYOUT: "contracts always run",
                      "tests/unit/runtime/test_patch.py": "imports x"},
        web_tests={"apps/web/tests/a.test.mjs": "imports x", "apps/web/tests/b.test.mjs": "imports x"},
        typecheck=["apps/web/a.ts"], cli_changes=["apps/cli/a.ts"], docs_check=["a"], lint_ratchet=["--all"],
        async_blocking=["--all"], perf_coverage=True)
    first, rest = affected_tests.stages(selection, [PLANNER, "apps/web/tests/b.test.mjs"])
    assert set(first.python_tests) == {ENGINE, PLANNER, LAYOUT} and set(first.web_tests) == {"apps/web/tests/b.test.mjs"}

    def pieces(part: Selection) -> list[tuple[str, str]]:
        named = [(directory, argument) for directory, command in commands(part, Path("/nowhere")) for argument in command
                 if argument.startswith("tests/") or argument.endswith(".test.mjs")]
        return named + [(directory, affected_tests._label(command)) for directory, command in commands(part, Path("/nowhere"))
                        if affected_tests._label(command) not in {"pytest", "node --test"}]

    assert sorted(pieces(first) + pieces(rest)) == sorted(pieces(selection))


@gate_runs_here
def test_a_run_takes_more_processes_only_from_an_idle_machine(monkeypatch) -> None:
    assert [processors.fitting(0, idle, (3, 8)) for idle in (13.5, 7, 5, 0)] == [8, 5, 3, 3]
    before = processors.ticks()
    while (after := processors.ticks()) == before:
        pass
    assert 0 <= processors.idle_between(before, after) <= (os.cpu_count() or 1)
    for asked, most in (("6", 6), ("3-8", 8)):
        monkeypatch.setenv("OPENPROGRAM_TEST_PROCESSES", asked)
        ((_directory, command),) = commands(Selection(python_tests={PLANNER: "imports x"}), Path("/nowhere"))
        assert f"--maxprocesses={most}" in command


def test_the_number_of_processes_follows_what_is_idle_while_they_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(processors.os, "cpu_count", lambda: 14)
    changes: list[int] = []
    room = processors.Processes("3-8", tmp_path / "processes", lambda: changes.append(int((tmp_path / "processes").read_text())))
    clock = [0.0, 2 ** 32 - 1000, 2 ** 32 - 500]  # seconds, and two counters about to begin at nothing again

    def seconds_pass(seconds: int, idle: float) -> int:
        for _look in range(seconds // 3):
            clock[:] = clock[0] + 3, clock[1] + idle * 300, clock[2] + 14 * 300
            room.look(clock[0], (int(clock[1]) % 2 ** 32, int(clock[2]) % 2 ** 32))
        return room.number

    with room.in_use():
        assert seconds_pass(12, 7) == 3, "a moment says nothing"
        assert seconds_pass(6, 7) == 8
        assert seconds_pass(12, 0) == 8 and seconds_pass(6, 0) == 6, "what changed the number is not counted twice"
        assert seconds_pass(60, 2) == 6, "two processors stay idle for the owner"
        assert seconds_pass(60, 0) == 3
    assert changes == [8, 6, 5, 3]
    assert seconds_pass(60, 7) == 5, "beside the counted work no test process runs: the start takes what is idle now"


def test_a_run_begins_with_the_processes_there_is_room_for(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("OPENPROGRAM_TEST_PROCESSES", "3-8")
    monkeypatch.setattr(processors, "FIRST", 0.0)
    monkeypatch.setattr(processors, "idle_between", lambda *_: 7.0)
    seen: list[str] = []

    def stream(command, directory, env=None):
        seen.append(env["PYTEST_XDIST_AUTO_NUM_WORKERS"])
        return 0, ["1 passed\n"]

    monkeypatch.setattr(affected_tests, "_stream", stream)
    assert affected_tests.run_planned(commands(Selection(python_tests={ENGINE: "x"}), tmp_path), tmp_path) == 0
    assert seen == ["5"] and "test processes: 5, 7.0 processors were idle" in capsys.readouterr().out


def test_only_the_last_run_of_the_same_change_says_what_failed(tmp_path: Path) -> None:
    from scripts.testing import gate

    numbers = itertools.count()

    def keep(branch: str, failed: list[str], environment: str = "here", files: tuple[str, ...] = ()) -> None:
        gate._keep_run(tmp_path, {"id": f"{next(numbers):020d}", "passed": {"python": {}}, "commit": branch, "environment": environment, "failed": failed,
                                  "change": {"branch": branch, "files": list(files)}})

    keep("side", ["old"])
    keep("side", ["new"])
    keep("side", ["elsewhere"], environment="another Python")
    keep("", ["named"], files=("a.py",))
    keep("other", ["theirs"])

    def failed(branch: str, *files: str) -> list[str]:
        runs = gate._earlier_runs(tmp_path, "here", {"branch": branch, "files": list(files)})
        assert len(runs) == 4, "every run in this environment may prove something"
        return [name for run in runs if run["same_change"] for name in run["failed"]]

    assert failed("side") == ["new"]
    assert failed("", "a.py", "b.py") == ["named"] and failed("", "b.py") == []
    for _ in range(gate.RUNS_KEPT):
        keep("side", [])
    assert failed("side") == ["new"], "a run that found nothing out takes nobody's place"
    for _ in range(gate.RUNS_KEPT):
        keep("side", ["newer"])
    assert len(list((tmp_path / "openprogram-gate/runs").iterdir())) == gate.RUNS_KEPT


def test_skip_history_only_when_it_cannot_prove_any_requested_result(tmp_path, monkeypatch):
    files = _repository(tmp_path)
    graphs = affected_tests.Graphs.of(tmp_path, files)
    calls = []
    monkeypatch.setattr(affected_tests, "changed_files", lambda root, commit: calls.append(commit) or [])

    def run(commit, **passed):
        return {"commit": commit, "passed": {"python": {}, "web": [], "commands": [], **passed}}

    earlier = [
        run("unrelated", python={LAYOUT: "whole"}, commands=["tsc"]),
        run("quick", python={ENGINE: "fast", PLANNER: "fast"}),
        run("quick-again", python={ENGINE: "fast", PLANNER: "fast"}),
        run("whole", python={ENGINE: "whole", PLANNER: "whole"}),
        run("redundant", python={ENGINE: "whole"}),
        run("web", web=["test.ts"], commands=["CLI tsc"]),
        run("rest", commands=["CLI Vitest"], scopes={"lint ratchet": ["a.ts"]}),
        run("wider", scopes={"lint ratchet": ["--all"]}),
    ]
    wanted = Selection(python_tests={ENGINE: affected_tests.CHANGED_TEST, PLANNER: "imports", LAYOUT: "contract"},
                       web_tests={"test.ts": "imports"}, cli_changes=["cli"], lint_ratchet=["a.ts", "b.ts"])
    compare = affected_tests.proven_by(earlier, tmp_path, files, graphs)
    for slow in (False, True):
        calls.clear()
        proven = affected_tests.proven_by(earlier, tmp_path, files, graphs, wanted=wanted, slow=slow)
        assert affected_tests.without_proven(wanted, proven, slow=slow) == affected_tests.without_proven(wanted, compare, slow=slow)
        assert not {"unrelated", "quick-again", "redundant"}.intersection(calls)
        assert ("quick" in calls) is not slow


@pytest.mark.parametrize("option", ["--progress", "--report", "--plan", "--stage", "--earlier"])
def test_quick_checks_cannot_use_gate_inputs_or_results(option, tmp_path):
    target = tmp_path / "result"
    with pytest.raises(SystemExit) as error:
        affected_tests.main(["--quick", "--run", ENGINE, option, "first" if option == "--stage" else str(target)])
    assert error.value.code == 2 and not target.exists()


def test_quick_check_of_named_files_needs_no_graph_or_execution_recorder(tmp_path, monkeypatch, capsys):
    web = "apps/web/tests/sample.test.mjs"
    monkeypatch.setattr(affected_tests, "ROOT", tmp_path)
    monkeypatch.setattr(affected_tests, "repository_files", lambda root: [ENGINE, PLANNER, LAYOUT, web])
    monkeypatch.setattr(affected_tests, "is_linked_worktree", lambda root: False)
    monkeypatch.setattr(affected_tests.Graphs, "of", lambda *a, **k: pytest.fail("unexpected graph"))
    ran = []

    def run_check(planned, root, **kwargs):
        assert kwargs["progress"] is None
        ran.extend(planned)
        return 1

    monkeypatch.setattr(affected_tests, "run_planned", run_check)
    assert affected_tests.main(["--quick", "--run", f"./{ENGINE}"]) == 1
    ((_, command),) = ran
    assert ENGINE in command and PLANNER not in command and LAYOUT not in command
    assert command[command.index("-n") + 1] == "0"
    assert "full gate is still required" in capsys.readouterr().out
    assert affected_tests.main(["--quick", web, LAYOUT]) == 0
    output = capsys.readouterr().out
    assert "sample.test.mjs" in output and LAYOUT in output and "not live and not browser" in output


def test_quick_code_checks_follow_dependencies_and_leave_the_default_gate_intact(tmp_path, monkeypatch, capsys):
    live = "tests/live/test_real_account.py"
    files = _repository(tmp_path, {live: "import openprogram.runtime.planner"})
    monkeypatch.setattr(affected_tests, "ROOT", tmp_path)
    monkeypatch.setattr(affected_tests, "repository_files", lambda root: files)
    monkeypatch.setattr(affected_tests, "is_linked_worktree", lambda root: False)
    monkeypatch.setattr(affected_tests.executed_code, "reached_by", lambda *args: None)
    path = "openprogram/runtime/planner.py"
    assert affected_tests.main(["--quick", path]) == 0
    quick = capsys.readouterr().out
    assert PLANNER in quick and live not in quick
    assert LAYOUT not in quick and "docs check: no" in quick and "counted work: no" in quick
    assert affected_tests.main(["--full", path]) == 0
    full = capsys.readouterr().out
    assert ENGINE in full and LAYOUT in full and "docs check: yes" in full
    assert affected_tests.main(["--quick", live]) == 1
    assert "No focused test found" in capsys.readouterr().err


def test_web_proof_needs_no_python_execution_scan_and_does_not_prove_python(tmp_path, monkeypatch):
    files = _repository(tmp_path)
    graphs = affected_tests.Graphs.of(tmp_path, files)
    monkeypatch.setattr(affected_tests, "changed_files", lambda root, commit: ["openprogram/runtime/planner.py"])
    monkeypatch.setattr(affected_tests, "by_execution", lambda *a, **kw: pytest.fail("unneeded Python comparison"))
    wanted = Selection(python_tests={LAYOUT: "contract"}, web_tests={"a.test.mjs": "imports"})
    passed = {"python": {ENGINE: "whole", LAYOUT: "whole"}, "web": ["a.test.mjs"], "commands": []}
    proven = affected_tests.proven_by([{"commit": "old", "passed": passed}], tmp_path, files, graphs, wanted=wanted)
    assert proven.web == {"a.test.mjs": "old"} and not proven.python
    assert affected_tests.without_proven(wanted, proven)[0].python_tests == wanted.python_tests


def test_repository_contract_scopes_cover_previously_unmapped_contracts():
    scopes = affected_tests.REPOSITORY_CONTRACT_SCOPES
    for contract in (
        "tests/contracts/repository/test_portable_file_handling.py",
        "tests/contracts/repository/test_no_transitional_reexports.py",
        "tests/contracts/repository/test_patched_imports.py",
        "tests/contracts/repository/test_repository_layout.py",
    ):
        assert contract in scopes
    assert affected_tests._contract_relevant(
        "tests/contracts/repository/test_portable_file_handling.py", ["scripts/foo.py"],
    )
    assert affected_tests._contract_relevant(
        "tests/contracts/repository/test_no_transitional_reexports.py", ["openprogram/runtime/x.py"],
    )
    assert affected_tests._contract_relevant(
        "tests/contracts/repository/test_patched_imports.py", ["tests/conftest.py"],
    )
    assert affected_tests._contract_relevant(
        "tests/contracts/repository/test_repository_layout.py", ["README.md"],
    )
    # It reads every module: an unregistered request from host/ once reached dev unseen.
    assert affected_tests._contract_relevant(
        "tests/contracts/security/test_runtime_http_inventory.py", ["openprogram/host/backend/ssh.py"],
    )

