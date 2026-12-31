"""What the Web, the terminal and the documentation are built from, and what is built again."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[4]
STAGING = ROOT / "scripts/release/stage-release-assets.sh"


def test_the_terminal_is_built_from_no_other_web_file_than_its_inputs_name() -> None:
    web, seen = ROOT / "apps/web", set()
    waiting = [path for path in (ROOT / "apps/cli/src").rglob("*.ts*")]
    while waiting:
        path = waiting.pop()
        for name in re.findall(r"""(?:from|import|require\()\s*['"](@/|\.{1,2}/)([^'"]+)['"]""", path.read_text(encoding="utf-8")):
            base = (web if name[0] == "@/" else path.parent / name[0]) / name[1]
            found = next((file for end in ("", ".ts", ".tsx", "/index.ts") if (file := Path(f"{base}{end}")).is_file()), None)
            if found is not None and web in found.resolve().parents and found.resolve() not in seen:
                seen.add(found.resolve())
                waiting.append(found.resolve())
    assert seen, "the terminal shares the key table with the Web"
    inputs = " ".join(line for line in STAGING.read_text(encoding="utf-8").splitlines() if "apps/web/lib/vim" in line)
    named = [ROOT / name for name in re.findall(r"apps/web/[\w./-]+", inputs)]
    assert not [path for path in seen if not any(name == path or name in path.parents for name in named)]
    assert {web / "package.json", web / "tsconfig.json"} <= set(named)


@pytest.mark.skipif(os.name == "nt", reason="the script is for bash on macOS and Linux")
def test_only_the_part_that_changed_is_built_again(tmp_path) -> None:
    repo, log, commands = tmp_path / "repo", tmp_path / "log", tmp_path / "bin"
    script = repo / "scripts/release/stage-release-assets.sh"
    script.parent.mkdir(parents=True)
    script.write_bytes(STAGING.read_bytes())
    log.touch()

    def program(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/usr/bin/env bash\n" + text)
        path.chmod(0o755)

    def git(*arguments: str) -> None:
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", f"core.hooksPath={os.devnull}", *arguments], check=True, capture_output=True)

    def commit(files: dict[str, str]) -> None:
        for name, text in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        git("add", "-A")
        git("commit", "-q", "-m", "change")

    def staged(**environment: str) -> list[str]:
        """What was built, as the stand-ins for the build programs noted it."""
        log.write_text("")
        done = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=120, env={
            "HOME": str(tmp_path), "TMPDIR": str(tmp_path), "LOG": str(log),
            "PATH": os.pathsep.join([str(commands), os.environ["PATH"]]), **environment})
        assert done.returncode == 0, done.stdout + done.stderr
        return log.read_text().splitlines()

    git("init", "-q")
    program(commands / "node", "echo v22")
    program(commands / "npm", '''
        case "$*" in
          *"build --workspace apps/web"*) echo web >> "$LOG"; mkdir -p apps/web/out apps/web/.next/cache
             echo '<body><div id="sidebar"></div></body>' | tee apps/web/out/chat.html > apps/web/out/index.html;;
          *build:standalone*) echo terminal >> "$LOG"; mkdir -p apps/cli/dist; touch apps/cli/dist/index-standalone.cjs;;
          *build:release*) mkdir -p openprogram/interfaces/cli/dist; touch openprogram/interfaces/cli/dist/index.mjs;;
        esac
    ''')
    program(commands / "uv", 'echo docs >> "$LOG"; mkdir -p docs/_site; touch docs/_site/index.html')
    program(repo / "scripts/release/install-node-dependencies.sh", "mkdir -p node_modules")
    actions = "openprogram/state/user/keybinding_actions.json"
    commit({
        ".gitignore": "node_modules/\n_site/\nout/\n.next/\ndist/\n_frontend/\n", "scripts/release/prune-bundled-docs.py": "",
        "package.json": "{}", "package-lock.json": "{}", "apps/web/package.json": "{}", "apps/cli/package.json": "{}",
        "openprogram/a.py": "1", actions: "{}"})

    def built(changed: dict[str, str] | None = None) -> list[str]:
        if changed:
            commit(changed)
        return staged(OPENPROGRAM_INCREMENTAL_ASSETS="1")

    assert built() == ["web", "terminal", "docs"]
    assert built() == []
    assert built({"docs/page.html": "new"}) == ["docs"]
    # The reference pages come from the Python code.
    assert built({"openprogram/a.py": "2", "openprogram/guide.md": "2"}) == ["docs"]
    assert built({"apps/cli/a.ts": "2"}) == ["terminal"]
    assert built({"apps/web/a.tsx": "2"}) == ["web"]
    assert built({"apps/web/lib/vim/vim.ts": "2"}) == ["web", "terminal"]
    assert built({actions: '{"a": 1}'}) == ["web", "terminal", "docs"]
    assert built({"apps/desktop/a.js": "2", "tests/a.py": "2", "scripts/testing/a.py": "2", ".github/a.yml": "2"}) == []
    assert staged() == ["web", "terminal", "docs"], "a release build starts from nothing"


def test_the_web_reads_no_other_file_outside_its_folder_than_its_inputs_name() -> None:
    staging = STAGING.read_text(encoding="utf-8")
    imported = r"^import .*(\.\./){2,}(openprogram|docs|scripts|examples)/.*|new URL\(.(\.\./){2,}(openprogram|docs)/.*"
    listed = subprocess.run(["git", "-C", str(ROOT), "grep", "-hoE", imported, "--", "apps/web/app", "apps/web/components",
                             "apps/web/lib", "apps/web/scripts/runtime", "apps/web/next.config.mjs", "apps/cli/src"],
                            capture_output=True, text=True).stdout
    read = {name.lstrip("./") for name in re.findall(r"(?:\.\./){2,}[A-Za-z0-9_./-]+", listed)}
    assert read and all(staging.count(name) == 2 for name in read), read
