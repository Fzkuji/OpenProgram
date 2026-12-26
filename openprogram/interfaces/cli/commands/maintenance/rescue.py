"""``openprogram rescue`` — deterministic repair helper.

Crestodian-style "what's broken and how do I fix it?" diagnostic that
works WITHOUT an LLM — every probe is a plain Python check against
local state (config files, ports, binaries, credential pools, build
artefacts). The output is a flat list:

    [OK]   foo                  one-line detail
    [WARN] bar                  one-line detail
                                ↳ fix: openprogram providers setup

Designed to be the first thing a user runs when bare ``openprogram``
errors out, or when something doesn't work and they don't know where
to start. Doesn't change any state by itself — it only suggests
commands the user runs separately. That way an LLM-broken install
(no provider, bad token, etc.) can still walk through the report;
nothing here depends on AI being reachable.

Mirrors openclaw's ``crestodian`` in spirit (configless-safe, plain
planner) but scoped tighter — we only check the few things that
actually break for OpenProgram users on a normal install.
"""
from __future__ import annotations

import shutil
import socket
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import terminal


@dataclass
class Finding:
    """One probe result."""
    level: str  # "OK" | "WARN" | "FAIL"
    label: str
    detail: str
    fix: Optional[str] = None  # exact command the user should run


# ---------------------------------------------------------------------------
# Probes — each returns one Finding. Order matters: dependencies first,
# then config, then state.
# ---------------------------------------------------------------------------

def _probe_python() -> Finding:
    ok = sys.version_info >= (3, 12)
    detail = tr(f"running {sys.version.split()[0]}", f"正在使用 {sys.version.split()[0]}")
    if ok:
        return Finding("OK", "Python ≥ 3.12", detail)
    return Finding(
        "FAIL", "Python ≥ 3.12", detail,
        fix=tr("Install Python 3.12 or newer and reinstall openprogram into it.",
               "安装 Python 3.12 或更高版本，并在其中重新安装 openprogram。"),
    )


def _source_root() -> Path | None:
    """The repository root when this runs from a source checkout, else ``None``.

    Only a checkout has the ``apps/`` workspaces; an installed runtime (a
    terminal release or the App) ships Node.js, the terminal UI and the web
    export itself, so its users are never told to install Node or run npm.
    """
    import openprogram
    root = Path(openprogram.__file__).resolve().parent.parent
    return root if (root / "apps" / "web" / "package.json").is_file() else None


_REINSTALL = "Reinstall the complete OpenProgram release."


def _reinstall() -> str:
    return tr(_REINSTALL, "重新安装完整的 OpenProgram。")


def _probe_node() -> Finding:
    from openprogram.interfaces.cli.ink import packaged_tui
    packaged = packaged_tui()
    if packaged is not None:
        if packaged[1].is_file():
            return Finding("OK", "Node.js", tr(f"bundled: {packaged[1]}", f"随附：{packaged[1]}"))
        return Finding("FAIL", "Node.js", tr(f"bundled runtime missing ({packaged[1]})", f"缺少随附的运行时（{packaged[1]}）"),
                       fix=_reinstall())
    if _source_root() is None:
        return Finding("OK", "Node.js", tr("not needed by this install", "此安装方式不需要"))
    n = shutil.which("node")
    if not n:
        return Finding(
            "WARN", "Node.js", tr("not on PATH", "不在 PATH 中"),
            fix=tr("Install Node.js 22.12 or newer from https://nodejs.org/ "
                   "(this source checkout builds the terminal and web UI with it).",
                   "从 https://nodejs.org/ 安装 Node.js 22.12 或更高版本（这个源码检出用它构建终端界面和 Web 界面）。"),
        )
    return Finding("OK", "Node.js", n)


def _probe_npm() -> Finding | None:
    """Only a source checkout builds anything with npm."""
    if _source_root() is None:
        return None
    n = shutil.which("npm")
    if not n:
        return Finding(
            "WARN", tr("npm on PATH", "PATH 中的 npm"), tr("not found", "未找到"),
            fix=tr("Install Node.js (npm ships with it).", "安装 Node.js（其中包含 npm）。"),
        )
    return Finding("OK", tr("npm on PATH", "PATH 中的 npm"), n)


def _probe_git() -> Finding:
    n = shutil.which("git")
    if not n:
        return Finding(
            "WARN", tr("git on PATH", "PATH 中的 git"), tr("not found", "未找到"),
            fix=tr("Install git — needed for session persistence "
                   "(every conversation is a tiny git repo).",
                   "安装 git：保存对话需要它（每个对话都是一个很小的 git 仓库）。"),
        )
    return Finding("OK", tr("git on PATH", "PATH 中的 git"), n)


def _probe_tui_bundle() -> Finding:
    """The Ink terminal UI the ``openprogram`` command launches."""
    from openprogram.interfaces.cli.ink import packaged_tui
    label = tr("Terminal UI (Ink)", "终端界面 (Ink)")
    packaged = packaged_tui()
    if packaged is not None:
        if packaged[0].is_file():
            return Finding("OK", label, str(packaged[0]))
        return Finding("FAIL", label, tr(f"missing ({packaged[0]})", f"不存在（{packaged[0]}）"), fix=_reinstall())
    root = _source_root()
    if root is None:
        return Finding("FAIL", label, tr("this install has none", "此安装中没有"), fix=_reinstall())
    bundle = root / "apps" / "cli" / "dist" / "index.js"
    if bundle.exists():
        return Finding("OK", label, str(bundle))
    # The first `openprogram` launch builds it, so missing is not fatal.
    return Finding(
        "WARN", label, tr(f"not built yet ({bundle})", f"尚未构建（{bundle}）"),
        fix=tr("Built on the first `openprogram` launch. "
               f"Or build it now in {root}:", f"首次运行 `openprogram` 时会构建。也可以现在在 {root} 中构建：")
            + "\nnpm install\nnpm run build --workspace apps/cli",
    )


def _probe_web_bundle() -> Finding:
    """The web export the worker serves (the same file it checks)."""
    from openprogram.interfaces.server.frontend import out_dir, packaged_out_dir
    label = tr("Web UI", "Web 界面")
    marker = out_dir() / "index.html"
    if marker.is_file():
        return Finding("OK", label, str(marker.parent))
    root = _source_root()
    if root is None:
        # Name the export the install ships, not the source-checkout path
        # out_dir() falls back to when it is missing.
        return Finding("FAIL", label, tr(f"missing ({packaged_out_dir()})", f"不存在（{packaged_out_dir()}）"), fix=_reinstall())
    return Finding(
        "WARN", label, tr(f"not built yet ({marker.parent})", f"尚未构建（{marker.parent}）"),
        fix=tr("Built when the worker starts. "
               f"Or build it now in {root}:", f"Worker 启动时会构建。也可以现在在 {root} 中构建：")
            + "\nnpm install\nnpm run build --workspace apps/web",
    )


def _probe_providers() -> Finding:
    """Any credentials in the auth store?"""
    label = tr("Provider credentials", "服务商凭据")
    try:
        from openprogram.models.auth.store import get_store
        pools = get_store().list_pools()
    except Exception as e:  # noqa: BLE001
        return Finding("FAIL", label, tr(f"auth store error: {e}", f"凭据存储出错：{e}"), fix=None)
    if not pools:
        return Finding(
            "FAIL", label, tr("0 configured", "没有配置"),
            fix="openprogram providers setup    " + tr("# (or: providers keys <name> add)", "# （或：providers keys <名称> add）"),
        )
    names = sorted({p.provider_id for p in pools if p.credentials})
    return Finding("OK", label, tr(f"{len(names)} configured: {', '.join(names[:5])}",
                                   f"已配置 {len(names)} 个：{'、'.join(names[:5])}"))


def _probe_default_agent() -> Finding:
    """Does a default agent exist with a pinned model?"""
    label = tr("Default agent", "默认 Agent")
    try:
        from openprogram.runtime.agent_registry import manager as _A
        agent = _A.get_default()
    except Exception as e:  # noqa: BLE001
        return Finding("FAIL", label, tr(f"agents manager error: {e}", f"Agent 管理器出错：{e}"), fix=None)
    if agent is None:
        return Finding(
            "WARN", label, tr("none — will be auto-created on chat", "没有，开始对话时会自动创建"),
            fix=None,
        )
    if not (agent.model and (agent.model.provider or "").strip()):
        return Finding(
            "WARN", label, tr(f"{agent.id} (no provider pinned)", f"{agent.id}（未指定服务商）"),
            fix=f"openprogram agents add {agent.id} --provider <name> --model <id>",
        )
    return Finding(
        "OK", label,
        f"{agent.id} → {agent.model.provider}/{agent.model.id}",
    )


def _probe_worker_port() -> Finding:
    """Worker port — listening, free, or held by someone unrelated?"""
    from openprogram.operations.worker.lifecycle import resolve_worker_port
    port = resolve_worker_port()
    label = tr(f"Worker on :{port}", f":{port} 上的 Worker")
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        s.connect(("127.0.0.1", port))
        # Something's listening — check if it's our webui
        try:
            from openprogram.operations.worker.lifecycle import find_running_webui
            _, _, source = find_running_webui()
        except Exception:  # noqa: BLE001
            source = "unknown"
        if source == "managed":
            return Finding("OK", label, tr("managed (lock file present)", "受管理（锁文件存在）"))
        if source == "unmanaged":
            return Finding(
                "WARN", label, tr("running but unmanaged", "正在运行，但不受管理"),
                fix="openprogram worker restart    "
                    + tr("# converts to managed; preserves session state", "# 转为受管理，并保留对话状态"),
            )
        return Finding(
            "WARN", tr(f"Port :{port}", f"端口 :{port}"), tr("in use by an unknown process", "被未知进程占用"),
            fix=tr(f"Stop whatever owns :{port}, or change "
                   "OPENPROGRAM_WEB_PORT.", f"停止占用 :{port} 的进程，或更改 OPENPROGRAM_WEB_PORT。"),
        )
    except OSError:
        return Finding(
            "OK", label, tr("free (start with `openprogram worker start`)", "空闲（用 `openprogram worker start` 启动）"),
        )
    finally:
        try:
            s.close()
        except OSError:
            pass


def _probe_credential_freshness() -> Finding:
    """OAuth credentials with refresh registered and time left?"""
    label = tr("OAuth freshness", "OAuth 有效期")
    try:
        from openprogram.models.auth.store import get_store
        from openprogram.models.auth.credential_provider import get_provider_config
        import time as _time
        pools = get_store().list_pools()
    except Exception as e:  # noqa: BLE001
        return Finding("OK", label, tr(f"(skipped: {e})", f"（已跳过：{e}）"), fix=None)

    expiring: list[str] = []
    no_refresh: list[str] = []
    for pool in pools:
        cfg = get_provider_config(pool.provider_id)
        has_refresh = bool(cfg.refresh or cfg.async_refresh)
        for c in pool.credentials:
            if c.kind != "oauth":
                continue
            if not has_refresh and not c.read_only:
                no_refresh.append(pool.provider_id)
            payload = c.payload
            expires_at_ms = payload.data.get("expires_at_ms") if payload.kind == "oauth" else None
            if expires_at_ms:
                left_s = expires_at_ms / 1000 - _time.time()
                if 0 < left_s < 7 * 86400:  # < 1 week
                    expiring.append(tr(f"{pool.provider_id} ({int(left_s // 86400)}d)",
                                       f"{pool.provider_id}（{int(left_s // 86400)} 天）"))

    if not expiring and not no_refresh:
        return Finding("OK", label, tr("all tokens healthy", "所有令牌均有效"))
    bits = []
    if expiring:
        bits.append(tr(f"expiring soon: {', '.join(expiring)}", f"即将过期：{'、'.join(expiring)}"))
    if no_refresh:
        bits.append(tr(f"no refresh callback: {', '.join(no_refresh)}", f"没有刷新回调：{'、'.join(no_refresh)}"))
    return Finding(
        "WARN", label, tr("; ", "；").join(bits),
        fix=tr("For expiring: openprogram providers login <name> (re-auth). "
               "For no-refresh: usually a code wiring issue — file an issue.",
               "即将过期的：运行 openprogram providers login <名称> 重新登录。没有刷新回调的：通常是代码问题，请提交 issue。"),
    )


def _probe_disk_state_dir() -> Finding:
    """Can we write to the state dir (~/.openprogram)?"""
    label = tr("State dir writable", "状态目录可写")
    try:
        from openprogram.state.paths import get_state_dir
        p = get_state_dir()
    except Exception:
        p = Path.home() / ".openprogram"
    try:
        p.mkdir(parents=True, exist_ok=True)
        test = p / ".write-test"
        test.write_text("ok", encoding="utf-8")
        test.unlink()
    except OSError as e:
        return Finding(
            "FAIL", label, tr(f"{p} — {e}", f"{p}：{e}"),
            fix=tr(f"Fix permissions on {p}, or set OPENPROGRAM_STATE_DIR "
                   "to a writable path.", f"修正 {p} 的权限，或把 OPENPROGRAM_STATE_DIR 设为可写的路径。"),
        )
    return Finding("OK", label, str(p))


def _probe_proxy_env() -> Finding:
    """Outbound proxy: report what will be used; fail on socks w/o socksio."""
    label = tr("Outbound proxy", "出站代理")
    try:
        from openprogram.host.security.http_proxy import get_proxy_mounts
        mounts = get_proxy_mounts()
    except Exception as e:  # noqa: BLE001
        return Finding("WARN", label, tr(f"resolution failed: {e}", f"无法读取代理设置：{e}"))
    if not mounts:
        return Finding("OK", label, tr("none configured (direct)", "未设置（直接连接）"))
    proxies = sorted({u for u in mounts.values() if u})
    detail = ", ".join(proxies) or tr("bypass-only NO_PROXY entries", "只有 NO_PROXY 的例外项")
    if any(u.startswith("socks") for u in proxies):
        try:
            import socksio  # noqa: F401
        except ImportError:
            return Finding(
                "FAIL", label,
                tr(f"{detail} — socks proxy configured but 'socksio' is missing; "
                   "every HTTP provider call will fail at client construction",
                   f"{detail}：设置了 SOCKS 代理，但缺少 'socksio'；对服务商的所有 HTTP 调用都会在创建客户端时失败"),
                fix=tr("reinstall the complete OpenProgram release", "重新安装完整的 OpenProgram"),
            )
    return Finding("OK", label, detail)


PROBES = (
    _probe_python,
    _probe_node,
    _probe_npm,
    _probe_git,
    _probe_proxy_env,
    _probe_disk_state_dir,
    _probe_providers,
    _probe_default_agent,
    _probe_credential_freshness,
    _probe_worker_port,
    _probe_tui_bundle,
    _probe_web_bundle,
)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _cmd_rescue() -> int:
    findings: list[Finding] = []
    for probe in PROBES:
        try:
            finding = probe()
            if finding is not None:
                findings.append(finding)
        except Exception as e:  # noqa: BLE001 — probe must never throw
            findings.append(Finding(
                "FAIL", probe.__name__,
                tr(f"probe crashed: {type(e).__name__}: {e}", f"探测出错：{type(e).__name__}: {e}"),
                fix=None,
            ))

    width = max(terminal.cells(f.label) for f in findings) + 2
    levels = {"OK": "正常", "WARN": "警告", "FAIL": "失败"}

    fix_count = sum(1 for f in findings if f.fix)
    fail_count = sum(1 for f in findings if f.level == "FAIL")
    warn_count = sum(1 for f in findings if f.level == "WARN")

    print()
    print(tr("openprogram rescue — what's broken, how to fix", "openprogram rescue：有什么问题，如何修复"))
    print("=" * 70)
    for f in findings:
        print(f"  [{tr(f'{f.level:<4}', levels[f.level])}] {terminal.fit(f.label, width)}{f.detail}")
        if f.fix:
            for line in f.fix.splitlines():
                print(f"          ↳ {line}")
    print("=" * 70)
    if fail_count == 0 and warn_count == 0:
        print(tr("All probes passed. Everything looks healthy.", "所有探测均通过，一切正常。"))
        return 0
    summary = []
    if fail_count:
        summary.append(tr(f"{fail_count} fail(s)", f"{fail_count} 项失败"))
    if warn_count:
        summary.append(tr(f"{warn_count} warning(s)", f"{warn_count} 项警告"))
    print(tr(f"{', '.join(summary)} — {fix_count} fix command(s) above.", f"{'，'.join(summary)}。上面有 {fix_count} 条修复方法。"))
    return 1 if fail_count else 0


__all__ = ["_cmd_rescue"]
