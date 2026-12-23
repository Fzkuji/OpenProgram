"""What the auto_research example starts on the host, loaded without its workflows' libraries."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

EXAMPLE = Path(__file__).parents[3] / "examples" / "applications" / "auto_research"


def _load(relative: str):
    spec = importlib.util.spec_from_file_location("auto_research_" + Path(relative).stem, EXAMPLE / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_time_limit_ends_a_command_and_what_it_started(tmp_path):
    common = _load("tasks/discovery/common.py")
    # The child holds the output open: ending only its parent would wait for it.
    child = "import time; time.sleep(90)"
    command = [sys.executable, "-c", "import subprocess, sys; print('started', flush=True); "
               f"subprocess.run([sys.executable, '-c', {child!r}])"]
    result = common.run(command, tmp_path, 12)
    assert result["code"] is None and result["seconds"] < 60
    assert result["stdout"].strip() == "started"


def test_a_command_that_ends_in_time_keeps_its_output(tmp_path):
    common = _load("tasks/discovery/common.py")
    result = common.run(f'"{sys.executable}" -c "import sys; print(5); sys.exit(3)"', tmp_path, 60, shell=True)
    assert (result["code"], result["stdout"]) == (3, "5\n")


def test_an_analysis_script_runs_under_its_guard(tmp_path):
    common = _load("tasks/discovery/common.py")
    script = tmp_path / "analysis.py"
    script.write_text("import asyncio, random, tempfile\nopen('out.txt', 'w').write('x')\n"
                      "print('caf\\u00e9', random.random() < 2, len(tempfile.gettempdir()) > 0)\n"
                      "open('../outside.txt', 'w')\n", encoding="utf-8")
    result = common.run_guarded(script, tmp_path, 60)
    assert result["stdout"].strip() == "caf\u00e9 True True", result["output"]
    assert result["code"] == 1 and "PermissionError" in result["output"]
    assert (tmp_path / "out.txt").is_file() and not (tmp_path.parent / "outside.txt").exists()


REFUSED = """
import multiprocessing, sys
def refused(name, call):
    try:
        call()
    except PermissionError as error:
        print(name, "refused" if "analysis script" in str(error) else error)
    except BaseException as error:
        print(name, repr(error))
    else:
        print(name, "allowed")
if __name__ == "__main__":
    refused("process", multiprocessing.get_context("spawn").Process(target=print).start)
    for event in ("winreg.SetValue", "winreg.CreateKey", "_winapi.TerminateProcess"):
        refused(event, lambda: sys.audit(event))
    if sys.platform == "win32":
        import _winapi, os, winreg
        outside = os.path.join(os.path.dirname(os.getcwd()), "outside.txt")
        winreg.ConnectRegistry(None, winreg.HKEY_LOCAL_MACHINE).Close()
        refused("another computer's registry", lambda: sys.audit("winreg.ConnectRegistry", "\\\\other", 0))
        refused("startfile", lambda: os.startfile("missing-file"))
        refused("startfile arguments", lambda: os.startfile("missing-file", "open", "x"))
        refused("CreateProcess", lambda: _winapi.CreateProcess(
            None, "missing-program.exe", None, None, False, 0, None, None, None))
        refused("CreateFile", lambda: _winapi.CreateFile(
            outside, _winapi.GENERIC_WRITE, 0, 0, 4, 0, 0))
        pipe = r"\\\\.\\pipe\\..\\%s" % outside
        refused("CreateFile past the pipes", lambda: _winapi.CreateFile(pipe, _winapi.GENERIC_WRITE, 0, 0, 4, 0, 0))
        refused("CreateJunction", lambda: _winapi.CreateJunction(os.getcwd(), outside))
"""


def test_an_analysis_script_starts_no_process(tmp_path):
    common = _load("tasks/discovery/common.py")
    work = tmp_path / "work"
    work.mkdir()
    (work / "analysis.py").write_text(REFUSED, encoding="utf-8")
    result = common.run_guarded(work / "analysis.py", work, 60)
    lines = result["stdout"].splitlines()
    assert result["code"] == 0 and len(lines) == (11 if sys.platform == "win32" else 4), result["output"]
    assert [line for line in lines if not line.endswith(" refused")] == []
    assert [entry.name for entry in tmp_path.iterdir()] == ["work"]


def test_an_analysis_script_uses_the_environment_threads_and_a_home_folder(tmp_path):
    common = _load("tasks/discovery/common.py")
    script = tmp_path / "analysis.py"
    script.write_text("import mimetypes, os\nfrom multiprocessing.pool import ThreadPool\nfrom pathlib import Path\n"
                      "os.environ['OPENBLAS_MAIN_FREE'] = '1'\nmimetypes.init()\n"
                      "with ThreadPool(2) as pool:\n    print(pool.map(abs, [-1, -2]))\n"
                      "print(Path.home().samefile(os.getcwd()))\n", encoding="utf-8")
    result = common.run_guarded(script, tmp_path, 60)
    assert (result["code"], result["stdout"].splitlines()) == (0, ["[1, 2]", "True"]), result["output"]


@pytest.mark.parametrize("library, code, printed", [
    ("numpy", "print(int(numpy.array([1, 2]).sum()))", "3"),
    ("pandas", "print(int(pandas.DataFrame({'a': [1, 2]}).a.sum()))", "3"),
])
def test_an_analysis_script_uses_a_data_library(tmp_path, library, code, printed):
    if importlib.util.find_spec(library) is None:
        pytest.skip(f"{library} is not installed")
    common = _load("tasks/discovery/common.py")
    script = tmp_path / "analysis.py"
    script.write_text(f"import {library}\n{code}\n", encoding="utf-8")
    result = common.run_guarded(script, tmp_path, 120)
    assert (result["code"], result["stdout"].strip()) == (0, printed), result["output"]


def test_reveal_on_windows_passes_the_path_whole(tmp_path, monkeypatch):
    backend = _load("app/backend.py")
    folder = tmp_path / "R&D notes"
    folder.mkdir()
    (folder / "a.pdf").write_bytes(b"")
    monkeypatch.setattr(backend, "project", lambda _context, _value: tmp_path)
    monkeypatch.setattr(sys, "platform", "win32")
    opened, started = [], []
    monkeypatch.setattr(os, "startfile", lambda path: opened.append(Path(path)), raising=False)
    monkeypatch.setattr(subprocess, "Popen", lambda command, **_options: started.append(command))
    value = {"path": "R&D notes/a.pdf"}
    backend.reveal(value, None)
    backend.reveal({**value, "show": True}, None)
    target = (folder / "a.pdf").resolve()
    assert [path.resolve() for path in opened] == [target]
    assert len(started) == 1 and started[0].startswith('explorer /select,"') and started[0].endswith('a.pdf"')


PACKAGES = """
import sys
from pathlib import Path
from types import ModuleType
# The packages without their __init__, which imports every workflow and its libraries.
example = Path(sys.argv[2])
for folder in (example, example / "tasks", *(init.parent for init in (example / "tasks").glob("*/__init__.py"))):
    package = ModuleType(".".join(["auto_research", *folder.relative_to(example).parts]))
    package.__path__ = [str(folder)]
    sys.modules[package.__name__] = package
"""

READS_GIT = PACKAGES + """
from auto_research.tasks.citationcff import gather
from auto_research.tasks.discovery import ablation
from auto_research.tasks.pesto import extension
from auto_research.tasks.provenance import history
from auto_research.tasks.submission import common
repo = Path(sys.argv[1])
text = "# \u7b2c\u4e00 \u00c1\u00dd\\nvalue = 1\\n"
found = {
    "file": ablation.show_file(repo, "HEAD", "train.py") == text,
    "missing": ablation.show_file(repo, "HEAD", "other.py") is None,
    "ablation": ablation.git(repo, "log", "-1", "--format=%s") == "\u00c1\u4e2d",
    "gather": gather.git(repo, "log", "-1", "--format=%s") == "\u00c1\u4e2d",
    "code": extension.code_context(repo) == (
        {name: "1: " + text.splitlines()[0] + "\\n2: value = 1" for name in ("train.py", "\u7b2c\u4e00.py")}, []),
    "history": history.git(repo, "show", "HEAD:train.py") == text,
}
print(sorted(name for name, right in found.items() if not right))
"""


def test_what_git_prints_is_read_as_utf8(tmp_path):
    """In a Python that takes the code page of the system for text, as the application's own does."""
    repo = tmp_path / "paper"
    repo.mkdir()
    for name in ("train.py", "\u7b2c\u4e00.py"):
        (repo / name).write_bytes("# \u7b2c\u4e00 \u00c1\u00dd\nvalue = 1\n".encode())
    message = tmp_path / "message.txt"
    message.write_bytes("\u00c1\u4e2d".encode())
    for arguments in (["init", "-q"], ["add", "train.py"], ["commit", "-q", "-F", str(message)]):
        subprocess.run(["git", "-C", str(repo), *arguments], check=True, env=_environment(), capture_output=True)
    assert _in_the_system_code_page(tmp_path, READS_GIT, repo) == "[]"


def _environment() -> dict:
    """Without the settings of this computer's git, and with an author."""
    environment = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                   "PYTHONPATH": str(EXAMPLE.parents[2])}
    for role in ("AUTHOR", "COMMITTER"):
        environment.update({f"GIT_{role}_NAME": "t", f"GIT_{role}_EMAIL": "t@example.com"})
    environment.pop("PYTHONUTF8", None)
    return environment


def _in_the_system_code_page(tmp_path: Path, code: str, *arguments) -> str:
    script = tmp_path / "script.py"
    script.write_text(code, encoding="utf-8")
    done = subprocess.run([sys.executable, "-X", "utf8=0", str(script), str(arguments[0]), str(EXAMPLE)],
                          capture_output=True, text=True, errors="replace", env=_environment(), timeout=180)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


READS_TOOLS = PACKAGES + """
import shutil, subprocess
from auto_research.tasks.baselinecode import find
from auto_research.tasks.integrity import pdfscan
from auto_research.tasks.revision.steps.prepare import build, pdftext
from auto_research.tasks.submission import check
word = "\u7b2c\u4e00\u00c1"
line = '<line xMin="0" yMin="0" xMax="9" yMax="1"><word xMin="0" yMin="0" xMax="9" yMax="1">%s</word></line>' % word
outputs = {
    "-layout": word, "-bbox-layout": '<page width="9" height="9">' + line + "</page>",
    "gh": '{"name": "%s"}' % word, "latexdiff": word, "pdfinfo": "Title: %s\\nPages: 7" % word,
}
real = subprocess.run
def run(command, **options):
    # Each tool prints UTF-8; pdftotext of Xpdf does so only when -enc asks for it.
    if command[0] == "pdftotext" and command[1:3] != ["-enc", "UTF-8"]:
        text = "no -enc"
    else:
        text = next((outputs[part] for part in command if part in outputs), "")
    options.pop("cwd", None)
    return real([sys.executable, "-c", "import sys; sys.stdout.buffer.write(%r)" % text.encode()], **options)
subprocess.run, shutil.which = run, lambda name, **_options: name
find.gh_ready = lambda: True
check._pypdf = lambda: None
folder = Path(sys.argv[1])
pdf = folder / "paper.pdf"
build.render_diff(folder, folder, "main.tex", folder / "out.pdf")
found = {
    "texts": pdftext.page_texts(pdf) == [word],
    "boxes": [w[4] for page in pdftext.bbox(pdf) for row in page["lines"] for w in row["words"]] == [word],
    "tiny": [piece["text"] for piece in pdfscan.pdftotext_runs(pdf)] == [word],
    "gh": find.github("repos/x/y") == {"name": word},
    "pages": check.count_pages(pdf) == (7, "pdfinfo"),
    "diff": (folder / "_diff.tex").read_bytes() == word.encode(),
}
print(sorted(name for name, right in found.items() if not right))
"""


def test_what_the_pdf_and_latex_tools_and_gh_print_is_read_as_utf8(tmp_path):
    assert _in_the_system_code_page(tmp_path, READS_TOOLS, tmp_path) == "[]"


ABLATES = PACKAGES + """
from auto_research.tasks.discovery import ablation
repo = Path(sys.argv[1])
work = repo.parent / "work"
work.mkdir()
ablation.ablate = lambda *_arguments: {"quote": "    return 2\\n    # two\\n", "replacement": "    return 0\\n"}
ablation.run_metric = lambda *_arguments: {"metric": 1.0, "status": "ok", "seconds": 0}
trail = type("Trail", (), {"step": lambda *_arguments, **_values: None})()
for file in ("lf.py", "crlf.py", "mixed.py"):
    sources = {file: ablation.show_file(repo, "HEAD", file)}
    part = ablation.part(file[:-3], file, 2, 4, sources)
    row = ablation.ablate_one(repo, part, sources, {"commit": "HEAD"}, {"Metric": "m"}, 1, work, repo, set(), trail)
    print(row["branch"], row["note"])
try:
    ablation.show_file(repo, "HEAD", "latin.py")
except ValueError as error:
    print("latin.py is not UTF-8 text" in str(error))
"""


def test_an_ablation_changes_only_its_component(tmp_path):
    lines = ["name = '\u7b2c\u4e00'", "def two():", "    return 2", "    # two", "two()", ""]
    files = {"lf.py": "\n".join(lines).encode(), "crlf.py": "\r\n".join(lines).encode(),
             "mixed.py": "\r\n".join(lines).encode() + b"last = 1\n"}
    repo = tmp_path / "paper"
    repo.mkdir()
    for name, content in {**files, "latin.py": b"# coding: latin-1\nname = 'caf\xe9'\n"}.items():
        (repo / name).write_bytes(content)

    def git(*arguments):
        return subprocess.run(["git", "-C", str(repo), *arguments], check=True, env=_environment(),
                              capture_output=True).stdout

    git("init", "-q")
    git("add", ".")
    git("commit", "-q", "-m", "code")
    printed = _in_the_system_code_page(tmp_path, ABLATES, repo).split()
    assert printed == ["ablate/lf", "ablate/crlf", "ablate/mixed", "True"]
    for name, content in files.items():
        ending = b"\n" if name == "lf.py" else b"\r\n"
        expected = content.replace(b"    return 2" + ending + b"    # two" + ending, b"    return 0" + ending)
        assert git("show", f"ablate/{name[:-3]}:{name}") == expected, name
