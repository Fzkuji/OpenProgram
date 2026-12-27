"""Repository health diagnostics, publish gate, and safe scratch cleanup.

Usage:
    python -m scripts.checks.repo_doctor                 # full health report
    python -m scripts.checks.repo_doctor --json          # JSON health report
    python -m scripts.checks.repo_doctor --publish-gate  # strict 5-check publish gate
    python -m scripts.checks.repo_doctor --fix-hooks     # reinstall versioned Git hooks
    python -m scripts.checks.repo_doctor --clean-scratch # remove ephemeral scratch dirs
"""
from __future__ import annotations

import argparse
from contextlib import nullcontext
import importlib.util
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HOOK_NAMES = ("pre-commit", "commit-msg", "pre-push", "post-merge")


def _run(cmd: Sequence[str], *, cwd: Path = ROOT, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(cmd),
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _git_lines(root: Path, *args: str) -> list[str]:
    res = _run(["git", *args], cwd=root)
    if res.returncode != 0:
        return []
    return [line for line in res.stdout.splitlines() if line]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ------------------------------------------------------------ blocking checks


def check_ruff(root: Path = ROOT) -> dict[str, Any]:
    targets = [d for d in ("openprogram", "tests", "scripts") if (root / d).exists()]
    if not targets:
        return {"ok": True, "details": "no python targets"}
    done = _run(
        [
            sys.executable,
            "-m",
            "ruff",
            "check",
            "--no-cache",
            "--output-format",
            "concise",
            *targets,
        ],
        cwd=root,
    )
    if done.returncode == 0:
        return {"ok": True, "violations": 0, "details": "clean"}
    output = (done.stdout or done.stderr).strip()
    lines = [ln for ln in output.splitlines() if ln.strip()]
    return {
        "ok": False,
        "violations": len(lines),
        "details": output[:2000],
    }


def check_layers(root: Path = ROOT) -> dict[str, Any]:
    repo_tests = root / "tests" / "contracts" / "repository"
    order_path = repo_tests / "test_layer_order.py"
    internals_path = repo_tests / "test_layer_internals.py"
    if not order_path.is_file() or not internals_path.is_file():
        return {"ok": True, "details": "layer contracts absent"}

    added = False
    if str(repo_tests) not in sys.path:
        sys.path.insert(0, str(repo_tests))
        added = True
    try:
        order_mod = _load_module("_doctor_layer_order", order_path)
        internals_mod = _load_module("_doctor_layer_internals", internals_path)
        upward = order_mod.upward_imports()
        cycles = internals_mod.cycle_imports()
        _, assembly = internals_mod.graph()
    finally:
        if added and sys.path and sys.path[0] == str(repo_tests):
            sys.path.pop(0)

    problems = [*upward, *cycles, *assembly]
    return {
        "ok": not problems,
        "upward": len(upward),
        "cycles": len(cycles),
        "assembly": len(assembly),
        "details": "\n".join(problems[:20]) if problems else "lower-triangular and acyclic",
    }


def check_package_readmes(root: Path = ROOT) -> dict[str, Any]:
    gen_path = root / "scripts" / "generators" / "gen_dir_readmes.py"
    if not gen_path.is_file():
        return {"ok": True, "details": "generator absent"}
    generator = runpy.run_path(str(gen_path))
    render = generator["_readme_for"]
    marker = "Auto-generated from `__init__.py`"
    stale: list[str] = []
    for package in generator["_package_dirs"](root / "openprogram"):
        readme = package / "README.md"
        if not readme.is_file():
            continue
        current = readme.read_text(encoding="utf-8")
        if marker in current and current != render(readme.parent):
            stale.append(readme.relative_to(root).as_posix())
    return {
        "ok": not stale,
        "stale": stale,
        "details": ", ".join(stale) if stale else "all auto-generated READMEs current",
    }


def check_cli_translations(root: Path = ROOT) -> dict[str, Any]:
    gen_path = root / "scripts" / "docs_site" / "generate_reference.py"
    if not gen_path.is_file():
        return {"ok": True, "details": "generate_reference absent"}
    generator = runpy.run_path(str(gen_path))
    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            generator["generate_all"](Path(tmp_dir))
    except ValueError as exc:
        return {"ok": False, "details": str(exc)}
    return {"ok": True, "details": "all CLI, config-key, and provider reference strings translated"}


def check_state_dir_classification(root: Path = ROOT) -> dict[str, Any]:
    state_names_path = root / "scripts" / "docs_site" / "governance" / "state_names.py"
    backup_path = root / "openprogram" / "operations" / "backup.py"
    if not state_names_path.is_file() or not backup_path.is_file():
        return {"ok": True, "details": "state_names or backup absent"}
    state_names = _load_module("_doctor_state_names", state_names_path)
    classified = state_names.classified(backup_path.read_text(encoding="utf-8"))
    scanned = state_names.scan(root)
    missing = {
        name: sorted(files)[:3]
        for name, files in scanned.items()
        if name not in classified.known
    }
    return {
        "ok": not missing,
        "missing": missing,
        "details": (
            f"unclassified state dirs: {missing}"
            if missing
            else f"all {len(scanned)} state dir entries classified"
        ),
    }


def check_unit_test_layout(root: Path = ROOT) -> dict[str, Any]:
    layout_path = root / "tests" / "contracts" / "repository" / "test_test_layout.py"
    unit_dir = root / "tests" / "unit"
    if not layout_path.is_file() or not unit_dir.is_dir():
        return {"ok": True, "offenders": {}, "count": 0, "details": "unit layout contract absent"}

    added = False
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
        added = True
    offenders: dict[str, list[str]] = {}
    try:
        mod = _load_module("_doctor_test_layout", layout_path)
        checker = getattr(mod, "_unit_dependency_violations", None)
        if checker is not None:
            # Share the contract's pure analysis. Older checkouts only have
            # the path-based checker, which must still run on every file.
            reader = getattr(mod, "_file_violations", None)
            if reader is not None:
                from scripts.testing.file_facts import cached_reader

                scan = cached_reader(reader, checker=str(layout_path))
            else:
                scan = nullcontext(None)
            with scan as lookup:
                for rel in _git_lines(root, "ls-files", "--", "tests/unit"):
                    p = root / rel
                    if p.suffix != ".py" or not p.name.startswith("test_") or not p.is_file():
                        continue
                    try:
                        violations = (lookup(rel.removeprefix("tests/"), p.read_text(encoding="utf-8"))
                                      if lookup else checker(p))
                    except SyntaxError:
                        continue
                    if violations:
                        offenders[rel] = sorted(violations)
    finally:
        if added and sys.path and sys.path[0] == str(root):
            sys.path.pop(0)

    return {
        "ok": not offenders,
        "offenders": offenders,
        "count": len(offenders),
        "details": (
            f"{len(offenders)} tests/unit file(s) with component deps"
            if offenders
            else "all tests/unit files respect unit boundary"
        ),
    }


def run_publish_gate(root: Path = ROOT) -> dict[str, Any]:
    checks = {
        "ruff": check_ruff(root),
        "layers": check_layers(root),
        "package_readmes": check_package_readmes(root),
        "cli_translations": check_cli_translations(root),
        "state_dir_classification": check_state_dir_classification(root),
        "unit_test_layout": check_unit_test_layout(root),
    }
    ok = all(item["ok"] for item in checks.values())
    return {"ok": ok, "checks": checks}


# ------------------------------------------------------------ full diagnostics


def check_hooks_status(root: Path = ROOT) -> dict[str, Any]:
    common = _git_lines(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common:
        return {"ok": False, "details": "not a git repository"}
    hooks_dir = Path(common[0]) / "hooks"
    source_dir = root / "scripts" / "git-hooks"
    out_of_sync: list[str] = []
    missing: list[str] = []
    for name in HOOK_NAMES:
        src = source_dir / name
        dst = hooks_dir / name
        if not src.is_file():
            continue
        if not dst.is_file():
            missing.append(name)
        elif src.read_bytes() != dst.read_bytes():
            out_of_sync.append(name)
    stamp_path = hooks_dir / ".installed-from"
    installed_from = stamp_path.read_text(encoding="utf-8").strip() if stamp_path.is_file() else None
    return {
        "ok": not missing and not out_of_sync,
        "missing": missing,
        "out_of_sync": out_of_sync,
        "installed_from": installed_from,
    }


def check_async_blocking(root: Path = ROOT) -> dict[str, Any]:
    script = root / "scripts" / "checks" / "async_blocking.py"
    if not script.is_file():
        return {"ok": True, "details": "async_blocking absent"}
    done = _run([sys.executable, "-B", "-m", "scripts.checks.async_blocking"], cwd=root)
    output = (done.stdout or done.stderr).strip()
    summary = output.splitlines()[-1] if output else f"exit {done.returncode}"
    return {"ok": done.returncode == 0, "details": summary}


def find_ephemeral_scratch(root: Path = ROOT) -> list[str]:
    """Return ONLY verified ephemeral test/build scratch directories."""
    found: list[str] = []
    for rel in ("docs/_site.old", "apps/web/out-profiling"):
        if (root / rel).exists():
            found.append(rel)
    web_dir = root / "apps" / "web"
    if web_dir.is_dir():
        for child in sorted(web_dir.iterdir()):
            if child.is_dir() and child.name.startswith(".") and "-test-" in child.name:
                found.append(child.relative_to(root).as_posix())
    return found


def clean_ephemeral_scratch(root: Path = ROOT) -> list[str]:
    removed: list[str] = []
    for rel in find_ephemeral_scratch(root):
        target = root / rel
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
        removed.append(rel)
    return removed


def find_orphaned_remote_refs(root: Path = ROOT) -> list[str]:
    remotes = set(_git_lines(root, "remote"))
    remote_refs = _git_lines(root, "for-each-ref", "--format=%(refname)", "refs/remotes")
    return [
        ref
        for ref in remote_refs
        if len(ref.split("/")) >= 3 and ref.split("/")[2] not in remotes
    ]


def prune_orphaned_remote_refs(root: Path = ROOT) -> list[str]:
    pruned: list[str] = []
    for ref in find_orphaned_remote_refs(root):
        res = _run(["git", "update-ref", "-d", ref], cwd=root)
        if res.returncode == 0:
            pruned.append(ref)
    return pruned


def git_hygiene_summary(root: Path = ROOT) -> dict[str, Any]:
    count_lines = _git_lines(root, "count-objects", "-vH")
    objects: dict[str, str] = {}
    for line in count_lines:
        if ":" in line:
            k, v = line.split(":", 1)
            objects[k.strip()] = v.strip()

    worktrees = [
        line.split(" ", 1)[1]
        for line in _git_lines(root, "worktree", "list", "--porcelain")
        if line.startswith("worktree ")
    ]
    branches = _git_lines(root, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    stashes = _git_lines(root, "stash", "list")
    archive_refs = _git_lines(root, "for-each-ref", "--format=%(refname)", "refs/archive")
    orphaned_remote_refs = find_orphaned_remote_refs(root)
    untracked = _git_lines(root, "ls-files", "--others", "--exclude-standard")

    return {
        "objects": {
            "loose_count": objects.get("count", "0"),
            "loose_size": objects.get("size", "0 bytes"),
            "packs": objects.get("packs", "0"),
            "pack_size": objects.get("size-pack", "0 bytes"),
        },
        "worktrees": worktrees,
        "local_branches": branches,
        "stash_count": len(stashes),
        "archive_ref_count": len(archive_refs),
        "orphaned_remote_refs": orphaned_remote_refs,
        "untracked_top_level": sorted({p.split("/", 1)[0] for p in untracked}),
    }


def structural_debt_snapshot(root: Path, unit_violations: int) -> dict[str, Any]:
    # 2. Flat .py counts in large directories
    def _flat_py_count(rel_dir: str) -> int:
        d = root / rel_dir
        if not d.is_dir():
            return 0
        return sum(1 for p in d.iterdir() if p.is_file() and p.suffix == ".py")

    # 3. Tracked source files > 2000 lines
    large_files: list[dict[str, Any]] = []
    skip_parts = {"node_modules", "dist", ".next", "build", "document-assets", "out", "out-profiling"}
    for prefix in ("openprogram", "apps"):
        for rel in _git_lines(root, "ls-files", "--", prefix):
            p = root / rel
            if not p.is_file():
                continue
            if p.suffix not in {".py", ".ts", ".tsx", ".js", ".mjs"}:
                continue
            if any(part in skip_parts or (part.startswith(".") and "-test-" in part) for part in p.parts):
                continue
            try:
                line_count = sum(1 for _ in p.open("rb"))
            except OSError:
                continue
            if line_count > 2000:
                large_files.append({"path": rel, "lines": line_count})
    large_files.sort(key=lambda item: item["lines"], reverse=True)

    return {
        "unit_tests_with_component_deps": unit_violations,
        "flat_py_counts": {
            "openprogram/state": _flat_py_count("openprogram/state"),
            "openprogram/models/gateway": _flat_py_count("openprogram/models/gateway"),
        },
        "source_files_over_2000_lines": large_files,
    }


def run_full_report(root: Path = ROOT) -> dict[str, Any]:
    gate = run_publish_gate(root)
    return {
        "ok": gate["ok"],
        "publish_gate": gate["checks"],
        "hooks": check_hooks_status(root),
        "async_blocking": check_async_blocking(root),
        "ephemeral_scratch": find_ephemeral_scratch(root),
        "git_hygiene": git_hygiene_summary(root),
        "structural_debt": structural_debt_snapshot(root, gate["checks"]["unit_test_layout"]["count"]),
    }


def _print_human_report(report: dict[str, Any]) -> None:
    print("=== Publish Gate (Blocking Contracts) ===")
    for name, res in report["publish_gate"].items():
        badge = "PASS" if res["ok"] else "FAIL"
        print(f"  [{badge}] {name}: {res['details']}")

    print("\n=== Git Hooks & Async Blocking ===")
    hooks = report["hooks"]
    if hooks["ok"]:
        print(f"  [PASS] git hooks in sync (installed_from: {hooks.get('installed_from') or 'unknown'})")
    else:
        print(
            f"  [WARN] git hooks drift: missing={hooks.get('missing')}, "
            f"out_of_sync={hooks.get('out_of_sync')} (run --fix-hooks)"
        )
    ab = report["async_blocking"]
    print(f"  [{'PASS' if ab['ok'] else 'FAIL'}] async_blocking: {ab['details']}")

    print("\n=== Ephemeral Scratch & Git Hygiene ===")
    scratch = report["ephemeral_scratch"]
    if scratch:
        print(f"  [INFO] {len(scratch)} ephemeral scratch path(s) (run --clean-scratch): {', '.join(scratch)}")
    else:
        print("  [PASS] no leftover ephemeral scratch directories")
    gh = report["git_hygiene"]
    obj = gh["objects"]
    print(
        f"  Objects: {obj['loose_count']} loose ({obj['loose_size']}), "
        f"{obj['packs']} packs ({obj['pack_size']})"
    )
    print(
        f"  Refs: {len(gh['local_branches'])} local branch(es), "
        f"{len(gh['worktrees'])} worktree(s), "
        f"{gh['stash_count']} stash(es), "
        f"{gh['archive_ref_count']} refs/archive/*"
    )
    if gh["orphaned_remote_refs"]:
        print(f"  [WARN] orphaned remote refs: {', '.join(gh['orphaned_remote_refs'])}")
    if gh["untracked_top_level"]:
        print(f"  Untracked top-level: {', '.join(gh['untracked_top_level'])}")

    print("\n=== Structural Debt Snapshot (Advisory) ===")
    debt = report["structural_debt"]
    print(f"  tests/unit files with component deps: {debt['unit_tests_with_component_deps']}")
    print(f"  flat .py counts: {debt['flat_py_counts']}")
    big = debt["source_files_over_2000_lines"]
    print(f"  source files > 2000 lines: {len(big)}")
    for item in big[:10]:
        print(f"    {item['lines']:5d}  {item['path']}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Repository health check, publish gate, and cleanup.")
    parser.add_argument("--json", action="store_true", help="Print diagnostic output as JSON.")
    parser.add_argument("--publish-gate", action="store_true", help="Run only strict blocking publish checks.")
    parser.add_argument("--fix-hooks", action="store_true", help="Reinstall versioned Git hooks into .git/hooks.")
    parser.add_argument("--clean-scratch", action="store_true", help="Remove verified ephemeral scratch directories.")
    parser.add_argument("--prune-orphaned-refs", action="store_true", help="Delete refs/remotes/<name>/* for removed remotes.")
    parser.add_argument("--git-gc", action="store_true", help="Run lossless `git gc` to pack loose objects.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.fix_hooks:
        done = _run(["sh", str(ROOT / "scripts" / "git-hooks" / "install.sh"), "--force"], cwd=ROOT)
        if done.stdout:
            print(done.stdout, end="")
        if done.stderr:
            print(done.stderr, end="", file=sys.stderr)
        if done.returncode != 0:
            return done.returncode

    if args.clean_scratch:
        removed = clean_ephemeral_scratch(ROOT)
        print(f"Cleaned {len(removed)} scratch path(s)" + (f": {', '.join(removed)}" if removed else "."))

    if args.prune_orphaned_refs:
        pruned = prune_orphaned_remote_refs(ROOT)
        print(f"Pruned {len(pruned)} orphaned remote ref(s)" + (f": {', '.join(pruned)}" if pruned else "."))

    if args.git_gc:
        done = _run(["git", "gc"], cwd=ROOT, timeout=300)
        if done.stdout:
            print(done.stdout, end="")
        if done.stderr:
            print(done.stderr, end="", file=sys.stderr)
        if done.returncode != 0:
            return done.returncode

    if args.fix_hooks or args.clean_scratch or args.prune_orphaned_refs or args.git_gc:
        if not args.publish_gate and not args.json:
            return 0

    if args.publish_gate:
        result = run_publish_gate(ROOT)
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            for name, item in result["checks"].items():
                if not item["ok"]:
                    print(f"[FAIL] {name}: {item['details']}", file=sys.stderr)
                else:
                    print(f"[OK] {name}: {item['details']}")
        return 0 if result["ok"] else 1

    report = run_full_report(ROOT)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_human_report(report)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
