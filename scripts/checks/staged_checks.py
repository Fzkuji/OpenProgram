"""Index-only staged commit checks for pre-commit.

Every check reads staged blobs from the Git index (never unstaged working-tree
edits), so concurrent sessions sharing the main checkout cannot block one
another's commits.

Usage:
    python -m scripts.checks.staged_checks --all
    python -m scripts.checks.staged_checks --ruff --secrets --unit-layout --readmes
"""
from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
import re
import subprocess
import sys
from typing import Sequence

ROOT = Path(__file__).resolve().parents[2]
_README_MARKER = "Auto-generated from `__init__.py`"

_TOKEN_PATTERN = re.compile(
    r"(?:"
    r"ghp_[A-Za-z0-9]{36}"
    r"|github_pat_[A-Za-z0-9_]{40,}"
    r"|sk-ant-(?:api|admin)[0-9]{2}-[A-Za-z0-9_-]{40,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|AIza[0-9A-Za-z_-]{35}"
    r")"
)
_PRIVATE_KEY_LINE = re.compile(
    r"^[ \t]*-----BEGIN [A-Z ]*PRIVATE KEY-----[ \t]*$"
)


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout


def _staged_paths(root: Path, *prefixes: str, diff_filter: str = "ACMR") -> list[str]:
    args = ["diff", "--cached", "--name-only", f"--diff-filter={diff_filter}", "--", *prefixes]
    raw = _git(root, *args).decode("utf-8", errors="replace")
    return [line for line in raw.splitlines() if line]


def _staged_blob(root: Path, path: str) -> str:
    return _git(root, "show", f":{path}").decode("utf-8", errors="replace")


def _redact(secret: str) -> str:
    if len(secret) <= 12:
        return secret[:3] + "..."
    return f"{secret[:6]}...{secret[-4:]}"


def scan_added_lines(diff_text: str) -> list[str]:
    """Scan unified diff added lines for live credential patterns.

    Returns human-readable findings with matched secrets redacted.
    """
    findings: list[str] = []
    current_file = "<staged>"
    in_hunk = False

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            parts = line.split(" b/", 1)
            if len(parts) == 2:
                current_file = parts[1]
            continue
        if line.startswith("+++ "):
            target = line[4:]
            if target.startswith("b/"):
                current_file = target[2:]
            in_hunk = False
            continue
        if line.startswith("--- "):
            in_hunk = False
            continue
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if not in_hunk or not line.startswith("+"):
            continue

        added = line[1:]
        if _PRIVATE_KEY_LINE.match(added):
            findings.append(f"{current_file}: [PRIVATE KEY HEADER]")
            continue
        for match in _TOKEN_PATTERN.finditer(added):
            token = match.group(0)
            if token.endswith("EXAMPLE"):
                continue
            findings.append(f"{current_file}: {_redact(token)}")

    return findings


def check_ruff(root: Path = ROOT) -> tuple[bool, list[str]]:
    """Run Ruff lint gate on staged Python modules under openprogram/."""
    py_paths = [p for p in _staged_paths(root, "openprogram") if p.endswith(".py")]
    if not py_paths:
        return True, []

    if importlib.util.find_spec("ruff") is None:
        print("staged ruff check skipped (ruff not installed)", file=sys.stderr)
        return True, []

    failures: list[str] = []
    for path in py_paths:
        source = _staged_blob(root, path)
        done = subprocess.run(
            [
                sys.executable,
                "-m",
                "ruff",
                "check",
                "--no-cache",
                "--stdin-filename",
                path,
                "--output-format",
                "concise",
                "-",
            ],
            cwd=root,
            input=source,
            capture_output=True,
            text=True,
        )
        if done.returncode == 0:
            continue
        if done.returncode == 1:
            output = (done.stdout or done.stderr).strip()
            if output:
                failures.append(output)
            else:
                failures.append(f"{path}: ruff violation")
        else:
            detail = (done.stderr or done.stdout).strip()
            print(
                f"staged ruff check skipped ({detail or f'exit {done.returncode}'})",
                file=sys.stderr,
            )
            return True, []
    return not failures, failures


def check_secrets(root: Path = ROOT) -> tuple[bool, list[str]]:
    """Scan staged additions for live credential patterns."""
    diff_bytes = _git(root, "diff", "--cached", "-U0")
    diff_text = diff_bytes.decode("utf-8", errors="replace")
    findings = scan_added_lines(diff_text)
    return not findings, findings


def _load_unit_violation_checker(root: Path):
    layout_test = root / "tests" / "contracts" / "repository" / "test_test_layout.py"
    if not layout_test.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_openprogram_test_test_layout", layout_test)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules["_openprogram_test_test_layout"] = module
    # Ensure repo root is on sys.path for tests.support imports inside test_test_layout.py
    root_str = str(root)
    added_sys_path = False
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
        added_sys_path = True
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 - synthetic test repos may omit test_support
        print(f"staged unit-layout check skipped: {exc}", file=sys.stderr)
        return None
    finally:
        if added_sys_path and sys.path and sys.path[0] == root_str:
            sys.path.pop(0)
    return getattr(module, "_unit_dependency_violations_from_source", None)


def check_unit_layout(root: Path = ROOT) -> tuple[bool, list[str]]:
    """Reject staged unit tests that depend on component-layer resources."""
    unit_tests = [
        p
        for p in _staged_paths(root, "tests/unit")
        if p.endswith(".py") and Path(p).name.startswith("test_")
    ]
    if not unit_tests:
        return True, []

    checker = _load_unit_violation_checker(root)
    if checker is None:
        return True, []

    failures: list[str] = []
    for path in unit_tests:
        source = _staged_blob(root, path)
        try:
            violations = checker(source)
        except SyntaxError:
            continue  # Let pytest / ruff / python report syntax errors clearly.
        if violations:
            kinds = ", ".join(sorted(violations))
            failures.append(
                f"{path}: unit tests must not use {kinds} "
                "(move to tests/component/ or mock/remove the dependency)"
            )
    return not failures, failures


def check_readmes(root: Path = ROOT) -> list[str]:
    """Advise when staged package edits may leave an auto-generated README stale."""
    raw = _git(root, "diff", "--cached", "--name-status", "--", "openprogram").decode(
        "utf-8", errors="replace"
    )
    if not raw.strip():
        return []

    staged_all = set(_staged_paths(root, "openprogram", diff_filter="ACMRD"))
    candidate_dirs: set[Path] = set()

    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = parts[0]
        paths = parts[1:]
        for rel in paths:
            if not rel.endswith(".py"):
                continue
            p = Path(rel)
            if p.name == "__init__.py" or status[0] in {"A", "D", "R"}:
                candidate_dirs.add(p.parent)

    warnings: list[str] = []
    for rel_dir in sorted(candidate_dirs):
        readme_rel = (rel_dir / "README.md").as_posix()
        readme_abs = root / readme_rel
        if readme_rel in staged_all or not readme_abs.is_file():
            continue
        try:
            text = readme_abs.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _README_MARKER in text:
            warnings.append(
                f"{readme_rel} is auto-generated and may need refreshing: "
                "run `python scripts/generators/gen_dir_readmes.py`"
            )
    return warnings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run index-only staged commit checks.")
    parser.add_argument("--all", action="store_true", help="Run all staged checks (default).")
    parser.add_argument("--ruff", action="store_true", help="Run Ruff gate on staged openprogram/*.py.")
    parser.add_argument("--secrets", action="store_true", help="Scan staged diff for live credentials.")
    parser.add_argument("--unit-layout", action="store_true", help="Check staged tests/unit/ dependencies.")
    parser.add_argument("--readmes", action="store_true", help="Warn if auto-generated package READMEs look stale.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    run_all = args.all or not (args.ruff or args.secrets or args.unit_layout or args.readmes)
    do_ruff = run_all or args.ruff
    do_secrets = run_all or args.secrets
    do_unit = run_all or args.unit_layout
    do_readmes = run_all or args.readmes

    blocked = False

    if do_ruff:
        ok, msgs = check_ruff(ROOT)
        if not ok:
            blocked = True
            print("commit refused (staged ruff check):", file=sys.stderr)
            for msg in msgs:
                print(msg, file=sys.stderr)

    if do_secrets:
        ok, msgs = check_secrets(ROOT)
        if not ok:
            blocked = True
            print("commit refused (possible live credentials in staged diff):", file=sys.stderr)
            for msg in msgs:
                print(f"  {msg}", file=sys.stderr)

    if do_unit:
        ok, msgs = check_unit_layout(ROOT)
        if not ok:
            blocked = True
            print("commit refused (staged unit-test layout check):", file=sys.stderr)
            for msg in msgs:
                print(f"  {msg}", file=sys.stderr)

    if do_readmes:
        for warn in check_readmes(ROOT):
            print(f"warning: {warn}", file=sys.stderr)

    return 1 if blocked else 0


if __name__ == "__main__":
    raise SystemExit(main())
