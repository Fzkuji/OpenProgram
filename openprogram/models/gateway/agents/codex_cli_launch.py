"""Run native Codex with terminal model defaults and its original login and history.

This file is started with python -I directly by shell profiles. Keep its
startup independent of the Worker.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib


def _message(en: str, zh: str) -> str:
    # Shell profiles run this file directly. Load language preferences only
    # for a diagnostic, even while the installed package is being updated.
    from openprogram.host._platform.language import from_environment, system_language, told

    return zh if (told() or from_environment() or system_language()) == "zh" else en


def _read(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}


def _joined(url) -> bool:
    url = str(url or "").rstrip("/")
    return "/gateway/agent/" in url and url.endswith("/backend-api/codex")


def _native_catalog(binary: str, native: Path, private: Path) -> tuple[Path, list[dict]]:
    # Codex's cached catalog includes the models actually offered to this
    # account. The vendor binary supplies its own bundled offline fallback.
    cached = native / "models_cache.json"
    try:
        entries = json.loads(cached.read_bytes())["models"]
        if entries:
            return cached, entries
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        pass
    stat = Path(binary).resolve().stat()
    path = private / f"native-models-{stat.st_mtime_ns}.json"
    if path.is_file():
        return path, json.loads(path.read_bytes())["models"]
    from openprogram.host._platform.process_ownership import run_with_deadline
    result = run_with_deadline([binary, "debug", "models", "--bundled"], timeout=15)
    if result.returncode:
        raise ValueError(_message("This Codex version could not provide its bundled model catalog", "这个 Codex 版本不能提供它内置的模型目录"))
    entries = json.loads(result.stdout)["models"]
    if not entries:
        raise ValueError(_message("Codex returned an empty bundled model catalog", "Codex 返回的内置模型目录为空"))
    with tempfile.NamedTemporaryFile(dir=private, delete=False) as tmp:
        tmp.write(result.stdout)
    try:
        from openprogram.host._platform.filesystem import replace_file
        replace_file(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return path, entries


def _openai_url(binary: str, native: dict) -> str:
    if os.environ.get("OPENAI_BASE_URL"):
        return os.environ["OPENAI_BASE_URL"]
    # Ask the binary that owns the credentials. No keychain or auth.json
    # secrets are ever read, copied or passed to the launcher.
    from openprogram.host._platform.process_ownership import run_with_deadline
    reply = run_with_deadline([binary, "login", "status"], timeout=15)
    status = (reply.stderr + reply.stdout).decode(errors="replace").casefold()
    if "chatgpt" in status:
        base = str(native.get("chatgpt_base_url") or "https://chatgpt.com/backend-api").rstrip("/")
        return base + "/codex"
    if "api key" in status or "not logged in" in status:
        return "https://api.openai.com/v1"
    raise ValueError(_message("Codex could not identify its native login for this model route", "Codex 无法为这个模型的线路识别它自己的登录"))


def _explicit_profile(native: Path, args: list[str]) -> dict:
    for i, arg in enumerate(args):
        if arg == "--":
            break
        if arg in ("-p", "--profile") and i + 1 < len(args):
            value = args[i + 1]
        elif arg.startswith("--profile="):
            value = arg.partition("=")[2]
        elif arg.startswith("-p") and len(arg) > 2:
            value = arg[2:].removeprefix("=")
        else:
            continue
        if Path(value).name == value:
            return _read(native / (value + ".config.toml"))
    return {}


def _launch_defaults(binary: str, native: Path, args: list[str], env: dict) -> dict:
    private = native / "openprogram-cli"
    app = _read(native / "config.toml")
    cli = _read(private / "config.toml")
    explicit = _explicit_profile(native, args)
    managed = (private / ".cli-connected").is_file()
    desktop = (private / ".app-connected").is_file()
    overrides: dict = {}
    if managed:
        table = (cli.get("model_providers") or {}).get("openprogram") or {}
        key = table.get("experimental_bearer_token")
        if not key or not table.get("base_url"):
            raise ValueError(_message("Codex CLI's gateway configuration is incomplete", "Codex CLI 的网关配置不完整"))
        # A separate provider ID prevents desktop-only provider options from
        # being merged back by the native layered config loader.
        provider = "openprogram_cli"
        env["OPENPROGRAM_CODEX_CLI_TOKEN"] = key
        overrides.update({"model": cli["model"], "model_provider": provider,
                          f"model_providers.{provider}.name": "OpenProgram",
                          f"model_providers.{provider}.base_url": table["base_url"],
                          f"model_providers.{provider}.wire_api": "responses",
                          f"model_providers.{provider}.env_key": "OPENPROGRAM_CODEX_CLI_TOKEN"})
        if "model_catalog_json" in cli:
            overrides["model_catalog_json"] = cli["model_catalog_json"]
    elif desktop:
        if app.get("model_provider") == "openprogram":
            overrides["model_provider"] = cli.get("model_provider") or "openai"
        if _joined(app.get("openai_base_url")):
            # Only the built-in OpenAI provider consumes this override.
            if cli.get("model_provider", "openai") == "openai":
                overrides["openai_base_url"] = cli.get("openai_base_url") or _openai_url(binary, cli)
        if cli.get("model"):
            overrides["model"] = cli["model"]
        catalog = cli.get("model_catalog_json")
        if catalog:
            overrides["model_catalog_json"] = str(native / catalog)
        if (not catalog and app.get("model_catalog_json")) or "model" not in overrides:
            path, entries = _native_catalog(binary, native, private)
            if not catalog and app.get("model_catalog_json"):
                overrides["model_catalog_json"] = str(path)
            if "model" not in overrides:
                listed = [m for m in entries if m.get("visibility") == "list" and m.get("slug")]
                if not listed:
                    raise ValueError(_message("Codex's native catalog does not identify a default model", "Codex 自己的模型目录没有指定默认模型"))
                overrides["model"] = min(listed, key=lambda m: m.get("priority", 9999))["slug"]

    # A server injected into the desktop's global file must not be present
    # in the CLI unless enabled for the CLI. User-owned servers are inherited.
    for name, server in (app.get("mcp_servers") or {}).items():
        if _managed_mcp(name, server):
            overrides[f"mcp_servers.{name}.enabled"] = False
    if managed:
        for name, server in (cli.get("mcp_servers") or {}).items():
            if _managed_mcp(name, server):
                name = name + "_cli"
                overrides[f"mcp_servers.{name}.url"] = server["url"]
                overrides[f"mcp_servers.{name}.bearer_token_env_var"] = "OPENPROGRAM_CODEX_CLI_TOKEN"
    # An explicitly selected native profile keeps its own model and source.
    for key in ("model", "model_provider", "openai_base_url", "model_catalog_json"):
        if key in explicit:
            overrides.pop(key, None)
    return overrides


def _managed_mcp(name: str, server: dict) -> bool:
    return (isinstance(server, dict) and re.fullmatch(r"openprogram-[a-zA-Z0-9_-]+", name) is not None
            and "/gateway/mcp/openprogram/" in str(server.get("url") or ""))


def main(argv: list[str]) -> int:
    source, *args = argv
    native = Path(source)
    binary = shutil.which("codex")
    if not binary:
        raise ValueError(_message("Codex CLI is not on PATH", "在 PATH 中找不到 Codex CLI"))
    env = dict(os.environ)
    active = native / "openprogram-cli" / ".active"
    skip = {"app", "login", "logout", "update", "completion", "help", "--help", "--version", "-V", "-h"}
    if active.is_file() and (not args or args[0] not in skip) and Path(env.get("CODEX_HOME") or native) == native:
        overrides = _launch_defaults(binary, native, args, env)
        prefix = []
        for key, value in overrides.items():
            prefix.extend(("-c", key + "=" + json.dumps(value, ensure_ascii=False)))
        args = prefix + args
    if os.name == "nt":
        # npm installs codex.cmd, which cmd.exe would read the arguments for:
        # a prompt would end at its first line break, and % and & act in it
        from openprogram.host._platform.terminal import executable_cmd
        return subprocess.call(executable_cmd([binary, *args]), env=env)
    os.execve(binary, [binary, *args], env)
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        sys.exit(f"Codex CLI: {exc}")
