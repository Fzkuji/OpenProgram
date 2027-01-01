"""The Apple silicon command-line package: made on the maintainer's Mac, taken by the publish job.

``gh`` is a stand-in whose release is a folder, so nothing reaches GitHub, and
the build itself is replaced: what is tried here is who puts what where, when,
and that nothing stays behind.
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile

import pytest

from ._support import ROOT

TAG = "v1.2.0"
NAME = "OpenProgram-1.2.0-runtime-macos-arm64.tar.gz"
COMMIT = "a" * 40

# The release is $RELEASE: a "draft" file while it is one, assets/, and
# "starter" with the names of the assets whose upload broke off.
GH = r'''#!/bin/bash
printf '%s\n' "${*//$'\n'/ }" >> "$RELEASE.log"
file=""; dir=""; output=""; query=.; previous=""
broken() { grep -qxF "$1" "$RELEASE/starter" 2>/dev/null; }
for word in "$@"; do
  case "$previous" in --pattern) file="$word" ;; --dir) dir="$word" ;; --output) output="$word" ;; --jq) query="$word" ;; esac
  previous="$word"
done
case "$1 $2" in
  "release view")
    test -d "$RELEASE" || exit 1
    draft=false; test ! -e "$RELEASE/draft" || draft=true
    for name in $(ls "$RELEASE/assets"); do
      state=uploaded; ! broken "$name" || state=starter
      printf '{"name":"%s","state":"%s"}\n' "$name" "$state"
    done | jq -s --argjson draft $draft '{isDraft: $draft, assets: .}' | jq -r "$query" ;;
  "release create") mkdir -p "$RELEASE/assets"; touch "$RELEASE/draft" ;;
  "release download")
    if test -n "${ARRIVES:-}" && test "$(grep -c '^release download' "$RELEASE.log")" -gt 2; then
      cp "$ARRIVES"/* "$RELEASE/assets/"
    fi
    test -f "$RELEASE/assets/$file" && ! broken "$file" || exit 1
    if test "$output" = -; then cat "$RELEASE/assets/$file"; else cp "$RELEASE/assets/$file" "$dir/"; fi ;;
  "release upload")
    if test -n "${UPLOAD_FAILS:-}" && test "$(grep -c '^release upload' "$RELEASE.log")" -le "$UPLOAD_FAILS"; then exit 1; fi
    if test -n "${TAKEN_OFF:-}" && test "$(grep -c '^release upload' "$RELEASE.log")" -eq 2; then rm "$RELEASE"/assets/*.tar.gz; fi
    test ! -e "$RELEASE/starter" || { grep -vxF "$(basename "$6")" "$RELEASE/starter" > "$RELEASE/left"; mv "$RELEASE/left" "$RELEASE/starter"; }
    cp "$6" "$RELEASE/assets/" ;;
  "release delete-asset") rm "$RELEASE/assets/$4" ;;
  "run view") echo 77 ;;
  "run rerun") exit "${RERUN_EXIT:-0}" ;;
esac
'''


def _program(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _program(tmp_path / "bin/gh", GH)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("RELEASE", str(tmp_path / "release"))
    monkeypatch.setenv("GH_TOKEN", "stand-in")
    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    return tmp_path / "release"


def _module():
    spec = importlib.util.spec_from_file_location("take_mac_package", ROOT / "scripts/release/take-mac-package.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _package(folder: Path, commit: str = COMMIT, *, checksum: str | None = None) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    text = f"{commit}\n".encode()
    member = tarfile.TarInfo("runtime/python/lib/python3.12/site-packages/openprogram/_build_revision.txt")
    member.size = len(text)
    with tarfile.open(folder / NAME, "w:gz") as bundle:
        bundle.addfile(member, io.BytesIO(text))
    digest = checksum or hashlib.sha256((folder / NAME).read_bytes()).hexdigest()
    (folder / f"{NAME}.sha256").write_text(f"{digest}  {NAME}\n", encoding="utf-8")


def _draft(release: Path) -> Path:
    (release / "assets").mkdir(parents=True)
    (release / "draft").touch()
    return release / "assets"


# --- the publish job ----------------------------------------------------------


@pytest.mark.parametrize("public", [False, True], ids=["draft", "public release, publish job run again"])
def test_the_publish_job_takes_the_package_as_if_a_job_had_built_it(release: Path, tmp_path: Path, public: bool) -> None:
    _package(_draft(release))
    if public:
        (release / "draft").unlink()
    root = tmp_path / "artifacts"
    root.mkdir()
    assert _module().take(TAG, COMMIT, root, 0) is None
    assert {path.name for path in (root / "product-runtime-macos-arm64").iterdir()} == {NAME, f"{NAME}.sha256"}
    assert (root / "cli-verified-macos-arm64").is_dir()


def test_a_package_that_is_not_there_yet_is_waited_for(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _draft(release)
    _package(tmp_path / "later")
    monkeypatch.setenv("ARRIVES", str(tmp_path / "later"))
    assert _module().take(TAG, COMMIT, tmp_path / "artifacts", 30, pause=0.01) is None


HALVES = ["archive without checksum", "archive that broke off", "checksum without archive"]


def _half(assets: Path, state: str) -> None:
    _package(assets)
    if state == "archive without checksum":
        (assets / f"{NAME}.sha256").unlink()
    elif state == "archive that broke off":
        (assets.parent / "starter").write_text(f"{NAME}\n", encoding="utf-8")
    else:
        (assets / NAME).unlink()


@pytest.mark.parametrize("public", [False, True], ids=["draft", "public"])
@pytest.mark.parametrize("state", ["nothing", "checksum of another archive", *HALVES])
def test_half_an_upload_neither_ships_nor_becomes_public(
    release: Path, tmp_path: Path, state: str, public: bool,
) -> None:
    assets = _draft(release)
    if state in HALVES:
        _half(assets, state)
    elif state != "nothing":
        _package(assets, checksum="0" * 64)
    (assets / "OfficeAssets.zip").touch()
    before = set(assets.iterdir())
    if public:
        (release / "draft").unlink()
    root = tmp_path / "artifacts"
    root.mkdir()
    assert _module().take(TAG, COMMIT, root, 0)
    assert not any(root.iterdir())
    assert set(assets.iterdir()) == (before if public else {assets / "OfficeAssets.zip"})


def test_a_whole_package_that_could_not_be_read_stays_on_the_draft(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assets = _draft(release)
    _package(assets)
    module = _module()
    monkeypatch.setattr(module, "_download", lambda *_: None)
    assert module.take(TAG, COMMIT, tmp_path / "artifacts", 0)
    assert {path.name for path in assets.iterdir()} == {NAME, f"{NAME}.sha256"}


def test_the_macs_package_replaces_the_one_built_for_the_full_app(release: Path, tmp_path: Path) -> None:
    _package(_draft(release))
    built = tmp_path / "artifacts/product-runtime-macos-arm64"
    _package(built, "b" * 40)
    assert _module().take(TAG, COMMIT, tmp_path / "artifacts", 0) is None
    assert _module().built_commit(built / NAME) == COMMIT
    # Without the Mac's own, that one is what the release carries.
    for path in (release / "assets").iterdir():
        path.unlink()
    assert _module().take(TAG, COMMIT, tmp_path / "artifacts", 0)
    assert (built / NAME).is_file()


def test_a_package_of_another_commit_leaves_the_draft_and_is_read_once(release: Path, tmp_path: Path) -> None:
    assets = _draft(release)
    _package(assets, "b" * 40)
    problem = _module().take(TAG, COMMIT, tmp_path / "artifacts", 0.2, pause=0.01)
    assert f"of commit {'b' * 40}" in problem
    assert not list(assets.iterdir())
    calls = (tmp_path / "release.log").read_text().splitlines()
    assert sum(f"--pattern {NAME} " in call for call in calls) == 1, "a refused package is not downloaded again"


def test_the_workflow_plans_the_package_without_a_job_and_takes_it_before_assembling() -> None:
    yaml = pytest.importorskip("yaml")
    jobs = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8"))["jobs"]
    select = next(step for step in jobs["platforms"]["steps"] if step.get("id") == "select")
    assert select["env"]["OPENPROGRAM_RELEASE_MAC_ARM64_ON_GITHUB"] == "${{ vars.OPENPROGRAM_RELEASE_MAC_ARM64_ON_GITHUB }}"
    assert select["env"]["OPENPROGRAM_RELEASE_REHEARSE"] == "${{ inputs.rehearse }}"
    names = [step.get("name") for step in jobs["publish"]["steps"]]
    take = jobs["publish"]["steps"][names.index("Take the Apple silicon package from the release")]
    # The plan decides, so a variable changed during the run cannot split the two.
    assert take["if"] == "${{ contains(needs.platforms.outputs.plan, 'owner-mac') }}"
    assert take["run"] == 'python scripts/release/take-mac-package.py take "$RELEASE_TAG" release-artifacts'
    assert names.index(take["name"]) < names.index("Assemble what this release carries")


# --- a package that came after the publish job --------------------------------


def _late_release(release: Path, listed: bool = False) -> None:
    assets = _draft(release)
    (release / "draft").unlink()
    _package(assets)
    files = [{"path": f"product-runtime-macos-arm64/{NAME}"}] if listed else [{"path": "x/OpenProgram.dmg"}]
    (assets / "release-manifest.json").write_text(json.dumps({"files": files}), encoding="utf-8")


def test_a_late_package_starts_only_the_publish_job_again(release: Path, tmp_path: Path) -> None:
    _late_release(release)
    assert _module().late(TAG, "101") is None
    assert "run rerun --job 77 -R Fzkuji/OpenProgram" in (tmp_path / "release.log").read_text()


@pytest.mark.parametrize("case", [
    "still a draft", "no package", "an upload that broke off", "already listed", "the job cannot start"])
def test_nothing_is_run_again_without_a_late_package(
    release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    _late_release(release, listed=case == "already listed")
    if case == "still a draft":
        (release / "draft").touch()
    elif case == "no package":
        (release / "assets" / NAME).unlink()
    elif case == "an upload that broke off":
        (release / "starter").write_text(f"{NAME}\n", encoding="utf-8")
    elif case == "the job cannot start":
        monkeypatch.setenv("RERUN_EXIT", "1")
    assert _module().late(TAG, "101")
    if case != "the job cannot start":
        assert "run rerun" not in (tmp_path / "release.log").read_text()


# --- making it ----------------------------------------------------------------


def _git(repository: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-C", str(repository), *arguments], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def maker(release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The real script in a repository whose tagged build scripts are stand-ins."""
    for name, value in (("GIT_CONFIG_GLOBAL", os.devnull), ("GIT_CONFIG_SYSTEM", os.devnull),
                        ("GIT_AUTHOR_NAME", "test"), ("GIT_AUTHOR_EMAIL", "test@example.invalid"),
                        ("GIT_COMMITTER_NAME", "test"), ("GIT_COMMITTER_EMAIL", "test@example.invalid")):
        monkeypatch.setenv(name, value)
    programs = tmp_path / "bin"
    _program(programs / "uname", '#!/bin/sh\ntest "$1" = -s && echo Darwin || echo arm64\n')
    _program(programs / "node", "#!/bin/sh\necho ${NODE_IS:-v22.1.0}\n")
    _program(programs / "df", "#!/bin/sh\necho Filesystem\necho disk 900 800 ${FREE_GB:-30} 90%\n")
    _program(programs / "osascript", f'#!/bin/sh\necho "$*" >> "{tmp_path}/osascript.log"\nexit 99\n')
    for name in ("npm", "go"):
        _program(programs / name, f"#!/bin/sh\necho {tmp_path}/cache\n")
    _program(programs / "uv", f"#!/bin/sh\necho {tmp_path}/cache\n")

    repository = tmp_path / "repository"
    scripts = repository / "scripts/release"
    _program(scripts / "build-mac-package.sh", (ROOT / "scripts/release/build-mac-package.sh").read_text(encoding="utf-8"))
    (scripts / "notify-release.py").write_text(
        f"import json, pathlib, sys\npathlib.Path({str(tmp_path / 'notices')!r}).open('a', encoding='utf-8')"
        ".write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENPROGRAM_DOCS_PYTHON", sys.executable)
    (scripts / "product-runtime.json").write_text('{\n  "uv": "1.0.0"\n}\n', encoding="utf-8")
    (scripts / "verify-release-version.py").write_text("", encoding="utf-8")
    _program(scripts / "build-product-runtime.sh", (
        "#!/bin/bash\nset -e\n"
        'case "$HOME:$TMPDIR" in */openprogram-mac-package.*:*/openprogram-mac-package.*) ;; *) echo "not its own home"; exit 1 ;; esac\n'
        'test -z "${GH_TOKEN:-}" || { echo "the build has the token"; exit 1; }\n'
        'test -z "${BUILD_FAILS:-}" || { echo "No space left on device"; exit 1; }\n'
        'at="$OPENPROGRAM_RUNTIME_ROOT/lib/site-packages/openprogram"; mkdir -p "$at" "$OPENPROGRAM_RUNTIME_ROOT/bin"\n'
        'echo "${BUILT_OF:-$(git rev-parse HEAD)}" > "$at/_build_revision.txt"\n'
        f'ln -s "{sys.executable}" "$OPENPROGRAM_RUNTIME_ROOT/bin/python"\n'
        'mkdir -p "$HOME/read-only"; touch "$HOME/read-only/file"; chmod a-w "$HOME/read-only"\n'))
    _program(scripts / "archive-product-runtime.sh", (
        '#!/bin/bash\nset -e\ncd "$OPENPROGRAM_RUNTIME_OUTPUT_DIR"\n'
        f'echo archive > {NAME}\necho checksum > {NAME}.sha256\n'))
    _program(repository / "scripts/install-release.sh",
             '#!/bin/sh\nmkdir -p "$OPENPROGRAM_BIN_DIR"\nprintf "#!/bin/sh\\necho 1.2.0\\n" > "$OPENPROGRAM_BIN_DIR/openprogram"\n'
             'chmod +x "$OPENPROGRAM_BIN_DIR/openprogram"\n')
    (scripts / "smoke-tool-call.py").write_text(
        "import os, sys\nsys.exit(int(os.environ.get('TRIAL_EXIT', '0')))\n", encoding="utf-8")
    _git(tmp_path, "init", "--quiet", "-b", "dev", str(repository))
    _git(repository, "add", ".")
    _git(repository, "commit", "--quiet", "-m", "First")
    _git(repository, "tag", TAG)
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    monkeypatch.setenv("TMPDIR", str(temporary))
    monkeypatch.setenv("OPENPROGRAM_UPLOAD_RETRY_SECONDS", "0")

    def make(*arguments: str) -> subprocess.CompletedProcess:
        done = subprocess.run(["bash", str(scripts / "build-mac-package.sh"), TAG, *arguments],
                              capture_output=True, text=True, timeout=60)
        # However it ended, nothing of it is left, and osascript is never invoked.
        assert set(temporary.iterdir()) <= {make.running}
        assert len(_git(repository, "worktree", "list").splitlines()) == 1
        assert not (tmp_path / "osascript.log").exists(), "build-mac-package.sh must never invoke osascript"
        return done

    make.temporary = temporary
    make.running = None  # The folder of another run that is still at work.
    return make


def _uploads(tmp_path: Path) -> list[str]:
    log = tmp_path / "release.log"
    return [Path(next(word for word in line.split() if NAME in word)).name
            for line in (log.read_text().splitlines() if log.exists() else []) if line.startswith("release upload")]


def test_the_script_makes_the_draft_first_and_uploads_the_checksum_last(maker, release: Path, tmp_path: Path) -> None:
    done = maker()
    assert done.returncode == 0, done.stdout + done.stderr
    assert (release / "draft").exists()
    assert _uploads(tmp_path) == [NAME, f"{NAME}.sha256"]
    calls = (tmp_path / "release.log").read_text().splitlines()
    assert calls[1].startswith(f"release create {TAG} ") and "--draft --verify-tag" in calls[1]
    assert not (tmp_path / "notices").exists()


def test_no_upload_never_asks_github(maker, tmp_path: Path) -> None:
    done = maker("--no-upload")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not (tmp_path / "release.log").exists()


@pytest.mark.parametrize("fault", [
    {"BUILD_FAILS": "1"}, {"TRIAL_EXIT": "1"}, {"BUILT_OF": "b" * 40}, {"FREE_GB": "7"}, {"NODE_IS": "v24.0.0"},
    {"UPLOAD_FAILS": "9"},
], ids=["disk full in the build", "trial", "other commit", "little disk", "other Node", "upload"])
def test_a_failure_leaves_nothing_and_says_so(
    maker, release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: dict[str, str],
) -> None:
    for name, value in fault.items():
        monkeypatch.setenv(name, value)
    assert maker().returncode != 0
    assert not (release / "assets").is_dir() or not list((release / "assets").iterdir())
    notices = [json.loads(line) for line in (tmp_path / "notices").read_text(encoding="utf-8").splitlines()]
    assert len(notices) == 1
    assert "--title" in notices[0] and "OpenProgram v1.2.0" in notices[0]
    assert "--kind" in notices[0] and "failures" in notices[0]
    assert any("mac-package-v1.2.0.log" in arg for arg in notices[0])


def test_an_upload_that_failed_once_is_tried_again(maker, release: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UPLOAD_FAILS", "1")
    assert maker().returncode == 0
    assert {path.name for path in (release / "assets").iterdir()} == {NAME, f"{NAME}.sha256"}


def test_a_public_release_keeps_its_published_package(maker, release: Path, tmp_path: Path) -> None:
    _package(_draft(release))
    (release / "draft").unlink()
    before = (release / "assets" / NAME).read_bytes()
    done = maker()
    assert done.returncode != 0 and "is not replaced" in done.stderr
    assert (release / "assets" / NAME).read_bytes() == before and not _uploads(tmp_path)


@pytest.mark.parametrize("state", ["nothing", *HALVES])
def test_a_public_release_gets_a_package_it_lacks_or_has_half_of(
    maker, release: Path, tmp_path: Path, state: str,
) -> None:
    assets = _draft(release)
    (release / "draft").unlink()
    if state != "nothing":
        _half(assets, state)
    done = maker()
    assert done.returncode == 0, done.stderr
    assert _uploads(tmp_path) == [NAME, f"{NAME}.sha256"]
    assert (assets / NAME).read_text() == "archive\n" and (assets / f"{NAME}.sha256").read_text() == "checksum\n"
    assert not (release / "starter").exists() or not (release / "starter").read_text()


def test_an_older_checksum_never_stands_beside_a_newer_archive(
    maker, release: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _package(_draft(release))
    monkeypatch.setenv("UPLOAD_FAILS", "9")
    assert maker().returncode != 0
    assert {path.name for path in (release / "assets").iterdir()} == {NAME}


def test_an_archive_taken_off_between_the_two_uploads_is_uploaded_again(
    maker, release: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TAKEN_OFF", "1")
    done = maker()
    assert done.returncode == 0, done.stderr
    assert {path.name for path in (release / "assets").iterdir()} == {NAME, f"{NAME}.sha256"}
    assert _uploads(tmp_path) == [NAME, f"{NAME}.sha256"] * 2


def test_what_a_killed_run_left_goes_and_a_running_one_stays(maker) -> None:
    gone = subprocess.Popen(["true"])
    gone.wait()
    dead = maker.temporary / f"openprogram-mac-package.{gone.pid}.abcdef"
    alive = maker.temporary / f"openprogram-mac-package.{os.getpid()}.abcdef"
    for folder in (dead, alive):
        (folder / "build").mkdir(parents=True)
    maker.running = alive
    assert maker("--no-upload").returncode == 0
    assert list(maker.temporary.iterdir()) == [alive]


def test_no_local_build_leaves_its_openprogram_wheel_in_uvs_cache() -> None:
    """uv files a wheel under the path it was installed from, which no later build has: each would stay for good."""
    wheel = re.compile(r"uv_bin\" pip install (?:[^\n]*\\\n)*[^\n]*wheel[^\n]*")
    found = {}
    for folder in ("scripts", "apps/desktop/scripts"):
        for path in sorted((ROOT / folder).rglob("*.sh")):
            for command in wheel.findall(path.read_text(encoding="utf-8")):
                found.setdefault(path.name, []).append("--no-cache" in command)
    assert set(found) == {"build-product-runtime.sh"}
    assert all(all(kept_out) for kept_out in found.values()), found
