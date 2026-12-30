"""Plugin installer.

``source`` is ``npm``, ``git`` or ``path``; every call returns ``{success,
log}``. A plugin is declarative, so a package whose manifest names code is
refused here — a cloned or npm-installed copy is removed again — with the
message to package it as an application instead.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import (
    is_directory_link, link_directory, make_staging_directory, move_folder, remove_tree, retry_sharing_violation,
)
from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.host._platform.terminal import is_terminal
from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS, keep_long_paths
from . import paths


def _refused(directory: Path) -> str:
    """The refusal for the plugin in ``directory``, ``""`` when declarative."""
    from .manifest import code_refusal, parse_manifest_dir
    manifest = parse_manifest_dir(directory)
    return code_refusal(manifest) if manifest is not None else ""


def _run(cmd: list[str], cwd: str | None = None) -> tuple[bool, str]:
    try:
        r = run_with_deadline(
            cmd, cwd=cwd, text=True, encoding="utf-8", errors="replace",
            timeout=600, terminal=is_terminal(sys.stdin),
        )
        log = (r.stdout or "") + (r.stderr or "")
        return r.returncode == 0, log
    except Exception as e:
        return False, f"exec error: {e}"


#: What an npm batch file may be given: nothing ``cmd.exe`` reads as syntax.
_BATCH_SAFE = re.compile(r"[A-Za-z0-9@/._:~#+=-]*")


def _run_npm(command: str, *options: str, package: str) -> tuple[bool, str]:
    """Run ``npm <command> <options> <package>`` in the plugins directory.

    ``package`` is written by whoever wrote the marketplace entry. On Windows
    ``npm`` is a batch file, and ``cmd.exe`` reads ``&``, ``|``, ``>``, ``^``
    and ``%`` in its arguments as syntax: a name could carry a command, and
    ``^1.2.0`` lost its caret. Node.js runs npm's own script there, so
    ``package`` reaches npm as written and no ``cmd.exe`` reads it.
    """
    npm = shutil.which("npm")
    if npm is None:
        return False, "npm not found in PATH"
    args = [command, *options, "--prefix", str(paths.npm_root()), package]
    if sys.platform != "win32" or not npm.lower().endswith((".cmd", ".bat")):
        return _run([npm, *args])
    beside = Path(npm).parent
    script = beside / "node_modules" / "npm" / "bin" / "npm-cli.js"
    node = beside / "node.exe"
    node_program = str(node) if node.is_file() else shutil.which("node.exe")
    if script.is_file() and node_program:
        return _run([node_program, str(script), *args])
    # A version manager's own batch file, with no npm script beside it.
    if not _BATCH_SAFE.fullmatch(package):
        return False, (f"{npm} is a batch file without npm beside it, and {package!r} has a character "
                       "cmd.exe reads as syntax. Install Node.js from nodejs.org, or name the package "
                       "with letters, digits and @ / . _ - only")
    from openprogram.host._platform.terminal import node_tool_cmd
    return _run(node_tool_cmd(["npm", *args]))


def _remove(directory: Path) -> str:
    """Delete an installed copy. Returns why some of it is still there, ``""`` when it is gone."""
    try:
        retry_sharing_violation(lambda: remove_tree(directory))
    except FileNotFoundError:
        pass
    except OSError as exc:
        return f"{directory} could not be removed: {exc}"
    return ""


def _scan_plugin_dir(
    directory: Path,
    *,
    name: str,
    source: str,
    force: bool = False,
) -> tuple[bool, str, Any]:
    """Run install-time static security content scan on a plugin directory."""
    from openprogram.state.safeguards.skill_scanner import (
        evaluate_scan_policy,
        get_install_scan_policy,
        scan_directory,
    )

    policy = get_install_scan_policy()
    if policy == "off" or not directory.is_dir():
        return True, "", None
    report = scan_directory(directory, trust_tier=f"plugin:{source}")
    allowed, detail = evaluate_scan_policy(
        report,
        kind="plugin",
        subject=name,
        policy=policy,
        force=force,
    )
    return allowed, detail, report


def _record_plugin_scan_override(pin_name: str, digest: str, report: Any, *, force: bool) -> None:
    if force and report is not None and report.verdict == "block":
        from openprogram.state.safeguards.skill_scanner import record_scan_override

        record_scan_override(
            "plugin",
            pin_name,
            digest,
            reason="install_force_override",
            findings=report.blocking_findings,
        )


def install(
    source: str,
    spec: str,
    ref: str | None = None,
    upgrade: bool = False,
    *,
    force: bool = False,
) -> dict[str, Any]:
    source = (source or "").lower().strip()
    spec = (spec or "").strip()
    if not spec:
        return {"success": False, "log": "empty spec"}

    if source == "pip":
        return {"success": False, "log": (
            "pip packages are Python code, and plugins carry no code. Package it as an "
            "application (application.json) and run `openprogram programs install <dir>`.")}
    if source == "npm":
        return _install_npm(spec, force=force)
    if source == "git":
        return _install_git(spec, ref, force=force)
    if source == "path":
        return _install_path(spec, force=force)
    return {"success": False, "log": f"unknown source: {source}"}


def _install_npm(spec: str, *, force: bool = False) -> dict[str, Any]:
    if not isinstance(spec, str) or not spec.strip() or spec.lstrip().startswith("-") or "\x00" in spec:
        return {"success": False, "log": f"invalid npm spec: {spec!r}"}
    if not shutil.which("npm"):
        return {"success": False, "log": "npm not found in PATH"}
    # 第一次安装前确保 package.json 存在
    pj = paths.npm_root() / "package.json"
    if not pj.exists():
        pj.write_text(json.dumps({"name": "openprogram-plugins", "private": True}), encoding="utf-8")
    ok, log = _run_npm("install", "--ignore-scripts", "--no-audit", "--no-fund", package=spec)
    scan_dict: dict[str, Any] | None = None
    if ok:
        name = spec.rsplit("@", 1)[0] if spec.count("@") > (1 if spec.startswith("@") else 0) else spec
        pkg_dir = paths.npm_modules_dir() / name
        refusal = _refused(pkg_dir)
        if refusal:
            _run_npm("uninstall", package=name)
            return {"success": False, "log": log + "\n" + refusal}
        if pkg_dir.is_dir():
            from .manifest import parse_manifest_dir
            from openprogram.state.safeguards.extension_supply_chain import (
                compute_directory_sha256,
                get_extension_supply_chain_store,
            )

            mf = parse_manifest_dir(pkg_dir)
            pin_name = mf.name if mf is not None else name
            allowed, detail, report = _scan_plugin_dir(pkg_dir, name=pin_name, source="npm", force=force)
            if report is not None:
                scan_dict = report.to_dict()
            if not allowed:
                _run_npm("uninstall", package=name)
                return {
                    "success": False,
                    "log": f"{log}\nsecurity scan blocked plugin {pin_name!r}: {detail}".strip(),
                    "scan": scan_dict,
                }
            if detail and report is not None and report.verdict != "clean":
                log = f"{log}\nsecurity scan ({report.verdict}): {detail}".strip()
            try:
                digest = compute_directory_sha256(pkg_dir)
                get_extension_supply_chain_store().record_pin("plugin", pin_name, digest, source="npm")
                _record_plugin_scan_override(pin_name, digest, report, force=force)
            except Exception as exc:
                _run_npm("uninstall", package=name)
                return {"success": False, "log": f"{log}\npin failed: {exc}"}
    out: dict[str, Any] = {"success": ok, "log": log}
    if scan_dict is not None:
        out["scan"] = scan_dict
    return out


def _install_git(url: str, ref: str | None, *, force: bool = False) -> dict[str, Any]:
    if not isinstance(url, str) or not url.strip() or url.lstrip().startswith("-") or "\x00" in url:
        return {"success": False, "log": f"invalid git url: {url!r}"}
    if ref is not None and (not isinstance(ref, str) or not ref.strip() or ref.lstrip().startswith("-") or "\x00" in ref):
        return {"success": False, "log": f"invalid git ref: {ref!r}"}
    if not shutil.which("git"):
        return {"success": False, "log": "git not found in PATH"}
    # 名字取 url 末段
    name = url.rstrip("/").split("/")[-1]
    if name.endswith(".git"):
        name = name[:-4]
    try:
        paths.sanitize_name(name)
    except ValueError:
        return {"success": False, "log": f"derived name invalid: {name}"}
    dest = paths.plugins_dir() / name
    if dest.exists():
        return {"success": False, "log": f"{dest} already exists"}
    # Cloned outside the plugins directory: what an ended process leaves is
    # then neither listed as a plugin nor in the way of the next install.
    staging = make_staging_directory(paths.root(), ".plugin-install-")
    clone = staging / name
    scan_report: Any = None
    try:
        ok, log = _run([
            "git", *LONG_PATH_OPTIONS, "-c", "core.hooksPath=/dev/null",
            "clone", "--no-recurse-submodules", "--", url, str(clone),
        ])
        if ok and ref:
            ok, log2 = _run(["git", *LONG_PATH_OPTIONS, "checkout", ref], cwd=str(clone))
            log += "\n" + log2
        if ok:
            problem = _refused(clone)
            if not problem:
                allowed, detail, scan_report = _scan_plugin_dir(clone, name=name, source="git", force=force)
                if not allowed:
                    problem = f"security scan blocked plugin {name!r}: {detail}"
                elif detail and scan_report is not None and scan_report.verdict != "clean":
                    log = f"{log}\nsecurity scan ({scan_report.verdict}): {detail}".strip()
            if not problem:
                try:
                    move_folder(clone, dest)
                except OSError as exc:
                    problem = f"cannot move the clone to {dest}: {exc}"
            if problem:
                ok, log = False, f"{log}\n{problem}"
    finally:
        # git keeps the clone when only the checkout of its files failed.
        left = _remove(staging)
    if not ok:
        res: dict[str, Any] = {"success": False, "log": "\n".join(filter(None, (log, left)))}
        if scan_report is not None:
            res["scan"] = scan_report.to_dict()
        return res
    if ok and dest.is_dir():
        def answer(*args: str) -> tuple[int, str]:
            done, output = _run(["git", *LONG_PATH_OPTIONS, *args], cwd=str(dest))
            return (0 if done else 1), output

        keep_long_paths(str(dest), answer)
        from .manifest import parse_manifest_dir
        from openprogram.state.safeguards.extension_supply_chain import (
            compute_directory_sha256,
            get_extension_supply_chain_store,
        )

        mf = parse_manifest_dir(dest)
        pin_name = mf.name if mf is not None else name
        try:
            digest = compute_directory_sha256(dest)
            get_extension_supply_chain_store().record_pin("plugin", pin_name, digest, source="git")
            _record_plugin_scan_override(pin_name, digest, scan_report, force=force)
        except Exception as exc:
            return {"success": False,
                    "log": "\n".join(filter(None, (log, f"pin failed: {exc}", _remove(dest))))}
    out = {"success": ok, "log": log}
    if scan_report is not None:
        out["scan"] = scan_report.to_dict()
    return out


def _install_path(abs_path: str, *, force: bool = False) -> dict[str, Any]:
    """Link a plugin directory into the plugins directory.

    The plugin keeps living where its author edits it: the link makes it
    an installed ``link`` plugin, so a reload picks up every change.
    """
    from .manifest import parse_manifest_dir
    p = Path(abs_path).expanduser()
    if not p.is_absolute() or not p.is_dir():
        return {"success": False, "log": f"not an absolute existing directory: {abs_path}"}
    mf = parse_manifest_dir(p)
    if mf is None:
        return {"success": False, "log": f"no plugin manifest in {p}"}
    from .manifest import code_refusal
    if code_refusal(mf):
        return {"success": False, "log": code_refusal(mf)}
    try:
        paths.sanitize_name(mf.name)
    except ValueError as e:
        return {"success": False, "log": str(e)}
    link = paths.plugins_dir() / mf.name
    target = p.resolve()

    allowed, detail, scan_report = _scan_plugin_dir(target, name=mf.name, source="path", force=force)
    if not allowed:
        res: dict[str, Any] = {
            "success": False,
            "log": f"security scan blocked plugin {mf.name!r}: {detail}",
        }
        if scan_report is not None:
            res["scan"] = scan_report.to_dict()
        return res

    def _record_link_pin() -> str | None:
        from openprogram.state.safeguards.extension_supply_chain import (
            compute_directory_sha256,
            get_extension_supply_chain_store,
        )

        try:
            digest = compute_directory_sha256(target)
            get_extension_supply_chain_store().record_pin("plugin", mf.name, digest, source="link")
            _record_plugin_scan_override(mf.name, digest, scan_report, force=force)
            return None
        except Exception as exc:
            return str(exc)

    if is_directory_link(link) and link.resolve() == target:
        pin_err = _record_link_pin()
        if pin_err is not None:
            return {"success": False, "log": f"pin failed: {pin_err}"}
        out: dict[str, Any] = {"success": True, "name": mf.name, "log": f"{link} already links {target}"}
        if scan_report is not None:
            out["scan"] = scan_report.to_dict()
        return out
    if os.path.lexists(link):
        return {"success": False, "log": f"{link} already exists; uninstall {mf.name} first"}
    try:
        link_directory(target, link)
    except OSError as exc:
        return {"success": False, "log": f"cannot link {link} to {target}: {exc}"}
    # The owner pointed at this directory: trust it unless they ruled otherwise.
    from . import trust
    if mf.name not in trust._load():
        trust.set_trust(mf.name, "community")
    pin_err = _record_link_pin()
    if pin_err is not None:
        link.unlink(missing_ok=True)
        return {"success": False, "log": f"pin failed: {pin_err}"}
    log_msg = f"linked {link} -> {target}"
    if detail and scan_report is not None and scan_report.verdict != "clean":
        log_msg = f"{log_msg}\nsecurity scan ({scan_report.verdict}): {detail}"
    out = {"success": True, "name": mf.name, "log": log_msg}
    if scan_report is not None:
        out["scan"] = scan_report.to_dict()
    return out


def uninstall(name: str) -> dict[str, Any]:
    """Remove a plugin and, once it is gone, its supply-chain pin, its trust
    level, its settings and its data folder.

    A plugin that could not be removed keeps them, so enabling what is
    left of it still checks the files against their install. They belong to
    this plugin: another one that takes the name starts without the level, and
    gets neither the settings, which can hold a credential, nor the data.
    """
    from openprogram.state.safeguards.extension_supply_chain import get_extension_supply_chain_store

    from . import trust

    paths.sanitize_name(name)
    result = _uninstall_files(name)
    if result["success"]:
        from openprogram.state.safeguards.skill_scanner import remove_scan_override

        get_extension_supply_chain_store().remove_pin("plugin", name)
        remove_scan_override("plugin", name)
        trust.forget(name)
        kept = [problem for problem in (_delete_settings(name), _set_data_aside(name)) if problem]
        if kept:
            return {"success": False, "log": "\n".join(filter(None, (result["log"], *kept)))}
    return result


def _delete_settings(name: str) -> str:
    """Delete a plugin's settings. Returns why they are still there, ``""`` when they are gone."""
    settings = paths.options_file(name)
    try:
        retry_sharing_violation(lambda: settings.unlink(missing_ok=True))
    except OSError as exc:
        return f"The plugin is removed. Its settings are not: {settings}: {exc}"
    return ""


def _set_data_aside(name: str) -> str:
    """Move a plugin's data folder to ``plugin-data/.removed/``, a name no
    plugin can have. The user can take files out of it. Returns why the folder
    is still in place, ``""`` when it is not."""
    data = paths.data_dir(name)
    if not data.is_dir():
        return ""
    aside = data.parent / ".removed" / f"{name}-{time.time_ns()}"
    try:
        aside.parent.mkdir(exist_ok=True)
        move_folder(data, aside)
    except OSError as exc:
        return f"The plugin is removed. Its data folder is still in place: {data}: {exc}"
    return ""


def _uninstall_files(name: str) -> dict[str, Any]:
    """按 plugin 当前来源决定卸载方式。"""
    from .loader import get_plugin  # 延迟导入

    p = get_plugin(name)
    if not p:
        return {"success": False, "log": f"unknown plugin: {name}"}
    src = p.manifest.source_kind
    if src == "npm":
        try:
            package = paths.npm_package(p.manifest.root)
        except LookupError as exc:
            return {"success": False, "log": str(exc)}
        ok, log = _run_npm("uninstall", package=package)
        folder = paths.npm_modules_dir() / package
        if ok and os.path.lexists(folder):
            # npm ends without an error for a package that package.json does
            # not name, and keeps one that another package depends on.
            return {"success": False, "log": "\n".join(filter(None, (log, f"{folder} is still there")))}
        return {"success": ok, "log": log}
    if src == "link":
        for child in paths.plugins_dir().iterdir():
            if is_directory_link(child) and child.resolve() == Path(p.manifest.root).resolve():
                child.unlink()
                return {"success": True, "log": f"removed link {child}; {p.manifest.root} is untouched"}
        return {"success": False, "log": f"no link to {p.manifest.root} in {paths.plugins_dir()}"}
    if src == "path":
        d = Path(p.manifest.root)
        # 真正的包含判断：<plugins>-backup/ 也以 <plugins> 开头，不能被 rmtree
        if d.is_dir() and d.resolve().is_relative_to(paths.plugins_dir().resolve()):
            still_there = _remove(d)
            return {"success": not still_there, "log": still_there or f"removed {d}"}
        return {"success": False, "log": f"refusing to remove path outside plugins dir: {d}"}
    if src == "project":
        pin = paths.project_pins()
        if not pin.exists():
            return {"success": False, "log": "no project pin file"}
        try:
            data = json.loads(pin.read_text(encoding="utf-8"))
        except Exception as e:
            return {"success": False, "log": f"parse pin: {e}"}
        entries = data.get("plugins", []) if isinstance(data, dict) else []
        kept = [e for e in entries if isinstance(e, dict) and Path(e.get("path", "")).resolve() != Path(p.manifest.root).resolve()]
        if isinstance(data, dict):
            data["plugins"] = kept
        else:
            data = {"plugins": kept}
        pin.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return {"success": True, "log": "removed from project pins"}
    return {"success": False, "log": f"unknown source_kind: {src}"}
