from __future__ import annotations

import json
from pathlib import Path
import re
import runpy
import subprocess

from scripts.testing import affected_tests, harness, live_tests


ROOT = Path(__file__).resolve().parents[3]
TOP_LEVEL_DIRECTORIES = {
    ".claude",
    ".github",
    "apps",
    "docs",
    "examples",
    "openprogram",
    "scripts",
    "website",
    "tests",
    "translations",
}

TOP_LEVEL_FILES = {
    ".gitattributes",
    ".gitignore",
    "AGENTS.md",
    "CITATION.cff",
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
    "package-lock.json",
    "package.json",
    "README.md",
    "pyproject.toml",
    "setup.py",
    "uv.lock",
}

MAINTENANCE_TOOL_PATHS = (
    "scripts/maintenance/dag_dump.py",
    "scripts/docs_site/__init__.py",
    "scripts/docs_site/build.py",
)
CURRENT_STRUCTURE_GUIDES = (
    "README.md",
    "docs/README.html",
    "docs/README.zh.html",
    "docs/capabilities/installing-programs.html",
    "docs/capabilities/installing-programs.zh.html",
    "docs/server/troubleshooting.html",
    "docs/server/troubleshooting.zh.html",
)

WORKSPACE_READMES = (
    "openprogram/README.md",
    "openprogram/interfaces/server/README.md",
    "apps/web/README.md",
    "apps/desktop/README.md",
    "apps/cli/README.md",
)

PYTHON_CLI_PATHS = (
    "openprogram/interfaces/cli/__init__.py",
    "openprogram/interfaces/cli/__main__.py",
    "openprogram/interfaces/cli/application.py",
    "openprogram/interfaces/cli/parser.py",
    "openprogram/interfaces/cli/chat.py",
    "openprogram/interfaces/cli/ink.py",
    "openprogram/interfaces/cli/commands/__init__.py",
    "openprogram/interfaces/cli/repl/__init__.py",
    "openprogram/interfaces/cli/setup_sections/__init__.py",
)

REMOVED_PYTHON_CLI_PATHS = (
    "openprogram/cli",
    "openprogram/webui",
    "openprogram/cli.py",
    "openprogram/_cli_parser.py",
    "openprogram/cli_chat.py",
    "openprogram/cli_ink.py",
    "openprogram/_cli_chat",
    "openprogram/_cli_cmds",
    "openprogram/_setup_sections",
    "openprogram/cli/parser.py",
    "openprogram/cli/chat.py",
    "openprogram/cli/ink.py",
    "openprogram/cli/commands",
    "openprogram/cli/repl",
    "openprogram/cli/setup_sections",
)


def _tracked_paths() -> tuple[str, ...]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    return tuple(raw.decode() for raw in result.stdout.split(b"\0") if raw)


def test_tracked_top_level_directories_are_declared() -> None:
    actual = {path.split("/", 1)[0] for path in _tracked_paths() if "/" in path}

    assert actual == TOP_LEVEL_DIRECTORIES


def test_tracked_top_level_files_are_intentional() -> None:
    actual = {path for path in _tracked_paths() if "/" not in path}

    assert actual == TOP_LEVEL_FILES


def test_repository_maintenance_tools_live_under_scripts() -> None:
    tracked = set(_tracked_paths())

    assert set(MAINTENANCE_TOOL_PATHS) <= tracked
    assert not any(path == "tools" or path.startswith("tools/") for path in tracked)


def test_context_git_lives_inside_the_context_domain() -> None:
    tracked = set(_tracked_paths())

    assert "openprogram/runtime/context/git/__init__.py" in tracked
    assert "openprogram/runtime/context/git/dag.py" in tracked
    assert not any(path.startswith("openprogram/contextgit/") for path in tracked)


def test_developer_scripts_do_not_live_at_the_repository_root() -> None:
    script_suffixes = {".py", ".ps1", ".sh"}
    misplaced = sorted(
        relative
        for relative in _tracked_paths()
        if "/" not in relative
        and relative != "setup.py"  # Canonical setuptools entry, not a developer utility.
        and (ROOT / relative).is_file()
        and Path(relative).suffix in script_suffixes
    )

    assert misplaced == []


def _finder_numbered_duplicates(root: Path) -> list[str]:
    # A Finder copy is a name with " N" (N >= 2) before the extension AND the
    # un-numbered original next to it. A numbered name on its own is a name,
    # not a copy: the iOS asset catalogs ship "Diamond 40.pdf", "Logo 2.svg".
    numbered_copy = re.compile(r"(?P<stem>.*) [2-9][0-9]*(?P<suffix>(?:\..*)?)$")
    source_roots = ("openprogram", "apps", "scripts", "tests", "docs/reference")
    generated_roots = (
        "openprogram/interfaces/server/_frontend/",
    )

    def belongs_to_nested_git(path: Path) -> bool:
        for parent in path.parents:
            if parent == root:
                return False
            if (parent / ".git").exists():
                return True
        return False

    def is_finder_copy(path: Path) -> bool:
        match = numbered_copy.fullmatch(path.name)
        if match is None:
            return False
        original = path.with_name(match["stem"] + match["suffix"])
        return original.exists() or original.is_symlink()

    duplicates = sorted(
        path.relative_to(root).as_posix()
        for source_root in source_roots
        for path in (root / source_root).rglob("*")
        if not belongs_to_nested_git(path)
        and "__pycache__" not in path.parts
        and "node_modules" not in path.parts
        and not path.relative_to(root).as_posix().startswith(generated_roots)
        and is_finder_copy(path)
    )

    return duplicates


def test_source_tree_has_no_finder_numbered_duplicates() -> None:
    duplicates = _finder_numbered_duplicates(ROOT)

    assert duplicates == []


def test_finder_duplicate_check_covers_files_and_directories_but_skips_nested_git(
    tmp_path: Path,
) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "Makefile").touch()
    (tmp_path / "scripts" / "Makefile 2").touch()
    (tmp_path / "tests" / "fixtures").mkdir(parents=True)
    (tmp_path / "tests" / "fixtures 3").mkdir(parents=True)
    runtime = tmp_path / "openprogram/programs/workflow/user_workflow"
    runtime.mkdir(parents=True)
    (runtime / ".git").write_text("gitdir: /tmp/user-workflow.git\n")
    (runtime / "workflow.py").touch()
    (runtime / "workflow 2.py").touch()

    assert _finder_numbered_duplicates(tmp_path) == [
        "scripts/Makefile 2",
        "tests/fixtures 3",
    ]


def test_finder_duplicate_check_keeps_a_numbered_name_without_its_original(
    tmp_path: Path,
) -> None:
    (tmp_path / "apps").mkdir()
    (tmp_path / "apps" / "Diamond 40.pdf").touch()
    (tmp_path / "apps" / "report.pdf").touch()
    (tmp_path / "apps" / "report 2.pdf").touch()
    (tmp_path / "apps" / "notes.txt 2").touch()
    (tmp_path / "apps" / "notes.txt").touch()

    assert _finder_numbered_duplicates(tmp_path) == [
        "apps/notes.txt 2",
        "apps/report 2.pdf",
    ]


def test_finder_duplicate_check_does_not_escape_repository_root(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    checkout = tmp_path / "checkout"
    (checkout / "scripts/helpers").mkdir(parents=True)
    (checkout / "scripts/helpers 2").mkdir(parents=True)

    assert _finder_numbered_duplicates(checkout) == ["scripts/helpers 2"]


def test_current_structure_guides_do_not_reference_removed_roots() -> None:
    removed_roots = (
        "openprogram/functions/",
        "openprogram/programs/workflow/<Repo-Name>",
        "openprogram/programs/workflow/{GUI,Research}",
    )
    stale_references = sorted(
        f"{relative}: {removed}"
        for relative in CURRENT_STRUCTURE_GUIDES
        for removed in removed_roots
        if removed in (ROOT / relative).read_text(encoding="utf-8")
    )

    assert stale_references == []


def test_workspace_entry_readmes_describe_current_ownership() -> None:
    missing = [
        relative for relative in WORKSPACE_READMES if not (ROOT / relative).is_file()
    ]

    assert missing == []

    python_readme = (ROOT / "openprogram/README.md").read_text(encoding="utf-8")
    server_readme = (ROOT / "openprogram/interfaces/server/README.md").read_text(encoding="utf-8")
    web_readme = (ROOT / "apps/web/README.md").read_text(encoding="utf-8")
    desktop_readme = (ROOT / "apps/desktop/README.md").read_text(encoding="utf-8")
    cli_readme = (ROOT / "apps/cli/README.md").read_text(encoding="utf-8")

    assert "programs/" in python_readme
    assert "skills_bundled/" not in python_readme
    assert "FastAPI" in server_readme
    assert "openprogram.interfaces.server" in server_readme
    assert "OpenProgram Web workspace" in web_readme
    assert "create-next-app" not in web_readme
    assert "Electron" in desktop_readme
    assert "Ink" in cli_readme
    assert "dist/index.js" in cli_readme


def test_python_cli_implementation_is_owned_by_the_cli_app() -> None:
    tracked = set(_tracked_paths())
    first_level_packages = {
        path.split("/", 2)[1]
        for path in tracked
        if path.startswith("openprogram/") and path.count("/") >= 2
    }

    assert "cli" not in first_level_packages
    assert "webui" not in first_level_packages
    assert all(relative in tracked for relative in PYTHON_CLI_PATHS)
    assert all(
        relative not in tracked
        and not any(path.startswith(f"{relative}/") for path in tracked)
        for relative in REMOVED_PYTHON_CLI_PATHS
    )


def test_generated_cli_reference_names_the_current_parser_source(tmp_path) -> None:
    generator = runpy.run_path(
        str(ROOT / "scripts" / "docs_site" / "generate_reference.py")
    )
    generator["generate_cli"](tmp_path)
    pages = sorted((tmp_path / "reference" / "cli").glob("*.md"))

    assert pages
    for page in pages:
        text = page.read_text(encoding="utf-8")
        assert "from openprogram/interfaces/cli/parser.py" in text
        assert "from openprogram/cli.py" not in text


def test_programs_route_uses_the_programs_workspace_component() -> None:
    route = (ROOT / "apps/web/app/(shell)/programs/page.tsx").read_text(encoding="utf-8")

    # By the one import() the route and the read-ahead share (lib/abilities/page-code.ts).
    assert 'import { capabilitiesPage } from "@/lib/abilities/page-code"' in route
    assert "dynamic(capabilitiesPage," in route
    code = (ROOT / "apps/web/lib/abilities/page-code.ts").read_text(encoding="utf-8")
    assert 'capabilitiesPage = () => import("@/components/capabilities/capabilities-page")' in code
    hub = (ROOT / "apps/web/components/capabilities/capabilities-page.tsx").read_text(encoding="utf-8")
    assert "@/components/programs/programs-page" in hub
    assert (ROOT / "apps/web/components/programs/programs-page.tsx").is_file()
    assert (ROOT / "apps/web/components/programs/programs-page.module.css").is_file()


def test_generated_package_readmes_are_current() -> None:
    generator = runpy.run_path(str(ROOT / "scripts/generators/gen_dir_readmes.py"))
    render = generator["_readme_for"]
    marker = "Auto-generated from `__init__.py`"
    stale = []

    for package in generator["_package_dirs"](ROOT / "openprogram"):
        readme = package / "README.md"
        if not readme.is_file():
            continue
        current = readme.read_text(encoding="utf-8")
        if marker in current and current != render(readme.parent):
            stale.append(readme.relative_to(ROOT).as_posix())

    assert stale == []


def test_user_docs_do_not_advertise_removed_bundled_skills() -> None:
    user_docs = [
        ROOT / "README.md",
        ROOT / "docs/README.html",
        ROOT / "docs/README.zh.html",
        *sorted((ROOT / "docs/capabilities").glob("*.md")),
        *sorted((ROOT / "docs/start").glob("*.md")),
        ROOT / "openprogram/__init__.py",
        ROOT / "openprogram/extensions/skills/loader.py",
        *sorted((ROOT / "openprogram/runtime/agent/runtime").glob("*.py")),
        ROOT / "openprogram/interfaces/cli/parser.py",
        ROOT / "openprogram/interfaces/cli/commands/capabilities/skills.py",
        ROOT / "openprogram/interfaces/server/routes/catalog/skills.py",
    ]
    stale_markers = (
        "skills_bundled/",
        "five sources",
        "five standard sources",
        "五个来源",
        "load the agentic-programming skill",
    )
    stale = []
    for path in user_docs:
        text = path.read_text(encoding="utf-8")
        if any(marker in text for marker in stale_markers):
            stale.append(path.relative_to(ROOT).as_posix())
    assert stale == []


def test_formal_distribution_implementation_is_grouped_under_release() -> None:
    release_files = {
        "archive-product-runtime.sh",
        "archive-product-runtime.ps1",
        "archive-product-runtime.py",
        "build-product-runtime.sh",
        "build-product-runtime.ps1",
        "create-release-manifest.py",
        "install-release.sh",
        "install-release.ps1",
        "prepare-desktop-runtime.sh",
        "prepare-desktop-runtime.ps1",
        "product-runtime.json",
        "smoke-packaged-runtime.sh",
        "smoke-packaged-runtime.ps1",
        "smoke-linux-runtime-baseline.sh",
        "stage-release-assets.sh",
        "stage-release-assets.ps1",
        "verify-product-runtime.py",
        "verify-release-version.py",
        "verify-staged-web.py",
        "runtime-build-metadata.py",
    }

    assert all(
        (ROOT / "scripts" / "release" / name).is_file() for name in release_files
    )
    assert all(
        not (ROOT / "scripts" / name).exists()
        for name in release_files - {"install-release.sh", "install-release.ps1"}
    )
    assert (ROOT / "scripts" / "install-release.sh").is_file()
    assert (ROOT / "scripts" / "install-release.ps1").is_file()


def test_node_apps_share_one_root_npm_workspace_lock() -> None:
    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))

    assert package["private"] is True
    assert package["workspaces"] == ["apps/web", "apps/desktop", "apps/cli"]
    assert (ROOT / "package-lock.json").is_file()
    assert all(
        not (ROOT / "apps" / app / "package-lock.json").exists()
        for app in ("web", "desktop", "cli", "sdk")
    )


# A directory is named for what it holds; a bucket name says nothing about it
# (docs/reference/design/repository/structure.html).
BUCKET_DIRECTORY_NAMES = frozenset({"utils", "misc", "helpers", "common"})


def test_no_package_directory_is_a_utility_bucket() -> None:
    buckets = sorted(
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "openprogram").rglob("*")
        if path.is_dir() and path.name in BUCKET_DIRECTORY_NAMES and any(path.glob("*.py"))
    )
    assert buckets == []


def _strings(value: object) -> set[str]:
    if isinstance(value, dict):
        value = [*value, *value.values()]
    if isinstance(value, (list, tuple, set, frozenset)):
        return set().union(*map(_strings, value))
    return {value} if isinstance(value, str) else set()


def test_every_path_the_test_tools_name_matches_a_file() -> None:
    """A folder that moved left its old name in a selection rule, and its tests stopped running unseen."""
    tracked = _tracked_paths()
    folders = tuple(f"{name}/" for name in TOP_LEVEL_DIRECTORIES)
    named = {(module.__name__, name, path)
             for module in (affected_tests, harness, live_tests)
             for name, value in vars(module).items() if name.lstrip("_").isupper()
             for path in _strings(value) if path.startswith(folders)}
    assert len(named) > 100, "the rules are not found"
    # Commands and suites of an application name their files from its folder.
    unmatched = sorted(one for one in named if not any(
        path.startswith((one[2], f"apps/web/{one[2]}", f"apps/cli/{one[2]}")) for path in tracked))
    assert unmatched == []
