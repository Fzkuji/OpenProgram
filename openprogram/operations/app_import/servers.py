"""An MCP server of another app as an entry of ``mcp_servers.json``.

Every app writes the same facts under names of its own: the program and its
arguments, or the address; environment variables and headers; time limits;
whether it is on. :func:`converted` reads all of them.

A value that is or may be a credential is named in ``secrets`` and left out
of ``clean``: a variable, header or option named like one, a value shaped
like a key, an address with user information or a query. An environment
reference (``${GITHUB_TOKEN}``) is resolved from this process's environment
under the same rule, and named in ``missing`` when it has no value here.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from openprogram.extensions.mcp.disclosure import MASK, origin, shown_address
from openprogram.state.secrets.removal import is_secret_field_name, remove_secrets

from .found import SECRET_PLACEHOLDER

#: ``${NAME}``, ``${NAME:-default}`` (Claude Code) and ``${env:NAME}`` (Cursor).
_REFERENCE = re.compile(r"\$\{(?:env:)?([A-Za-z_][\w./]*)(?::-([^}]*))?\}")
#: Letters and digits mixed in one long run, or a UUID: no package name or option has either.
_KEY_SHAPED = re.compile(
    r"[\w+=.\-]*(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z0-9]{16,}[\w+=.\-]*"
    r"|[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_ADDRESS = re.compile(r"(?i)[a-z][a-z0-9+.-]{0,31}://\S+")
_HTTP_ADDRESS = re.compile(r"(?i)https?://")
_SECRET_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})


@dataclass
class Converted:
    entry: dict[str, Any]
    #: The same without a credential, switched off when it lacks one.
    clean: dict[str, Any]
    secrets: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    cwd: str = ""
    #: The server as its app writes it; a change of it is offered as an update.
    written: Any = field(default=None, repr=False)


def looks_secret(text: str) -> bool:
    return bool(
        remove_secrets(text) != text
        or _KEY_SHAPED.fullmatch(text)
        or (_ADDRESS.fullmatch(text) and shown_address(text) != text)
    )


class _Values:
    """Resolves the values of one server and keeps the names of its secrets."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        self.environ = environ
        self.secrets: list[str] = []
        self.missing: list[str] = []

    def secret(self, name: str) -> None:
        if name not in self.secrets:
            self.secrets.append(name)

    def of(self, label: str, text: Any, *, named: bool = False) -> tuple[str, str]:
        """``text`` with its references resolved, and the same without a credential."""
        held = False

        def resolve(match: re.Match[str]) -> str:
            nonlocal held
            name, default = match.group(1), match.group(2)
            if name == "userHome":
                return str(Path.home())
            value = self.environ.get(name) or default
            if value is None:
                if name not in self.missing:
                    self.missing.append(name)
                return match.group()
            if is_secret_field_name(name) or looks_secret(value):
                held = True
                self.secret(name)
            return value

        written = str(text)
        full = _REFERENCE.sub(resolve, written)
        if not held and full and (looks_secret(full) or named and not _REFERENCE.search(full)):
            held = True
            self.secret(label)
        return full, "" if held else full


def _strings(raw: Any) -> dict[str, Any]:
    return {str(k): v for k, v in raw.items() if v is not None} if isinstance(raw, dict) else {}


def _seconds(raw: Any) -> Optional[float]:
    return float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0 else None


def _is_own(name: str, raw: dict[str, Any]) -> bool:
    """A server that is OpenProgram's own, written there by OpenProgram."""
    program = re.split(r"[\\/]", str(raw.get("command") or ""))[-1].lower()
    arguments = raw.get("args") if isinstance(raw.get("args"), list) else []
    return (name.lower().startswith("openprogram") or program in ("openprogram", "openprogram.exe")
            or "openprogram" in arguments
            or any("/gateway/mcp/" in str(raw.get(k) or "") for k in ("url", "serverUrl", "httpUrl")))


def converted(name: str, raw: Any, environ: Optional[Mapping[str, str]] = None) -> Optional[Converted]:
    """``raw`` as this app's entry, ``None`` when it names no server to bring over."""
    if not isinstance(raw, dict) or _is_own(name, raw):
        return None
    values = _Values(os.environ if environ is None else environ)
    address = next((raw[k] for k in ("url", "serverUrl", "httpUrl") if isinstance(raw.get(k), str) and raw[k]), "")
    entry: dict[str, Any] = {"enabled": raw.get("enabled", True) is not False and raw.get("disabled") is not True}
    for key, limits in (("timeout_seconds", ("startup_timeout_sec", "connect_timeout")),
                        ("tool_timeout_seconds", ("tool_timeout_sec",))):
        seconds = next((s for s in map(_seconds, map(raw.get, limits)) if s), None)
        if seconds:
            entry[key] = seconds
    clean = dict(entry)
    if isinstance(raw.get("command"), str) and raw["command"].strip():
        _local(raw, values, entry, clean)
    elif address:
        _remote(raw, address, values, entry, clean)
    else:
        return None
    if values.missing:
        entry["enabled"] = False
    if values.missing or values.secrets:
        clean["enabled"] = False
    cwd = raw.get("cwd")
    return Converted(entry, clean, values.secrets, values.missing, cwd if isinstance(cwd, str) else "", raw)


def _local(raw: dict[str, Any], values: _Values, entry: dict[str, Any], clean: dict[str, Any]) -> None:
    program = values.of("command", raw["command"].strip())
    command, bare = [program[0]], [program[1] or SECRET_PLACEHOLDER]
    option = ""
    for argument in raw["args"] if isinstance(raw.get("args"), list) else []:
        argument = str(argument)
        flag, equals, value = argument.partition("=")
        if argument.startswith("-") and equals:
            full, shown = values.of(flag, value, named=is_secret_field_name(flag.lstrip("-")))
            command.append(f"{flag}={full}")
            bare.append(f"{flag}={shown or (SECRET_PLACEHOLDER if full else '')}")
        else:
            label = option or f"args[{len(command) - 1}]"
            full, shown = values.of(label, argument, named=bool(option) and is_secret_field_name(option.lstrip("-")))
            command.append(full)
            bare.append(shown or (SECRET_PLACEHOLDER if full else ""))
        option = argument if argument.startswith("-") and not equals else ""
    env, kept = {}, {}
    for name, value in _strings(raw.get("env")).items():
        env[name], kept[name] = values.of(name, value, named=is_secret_field_name(name))
    # Codex names variables it passes on from its own environment.
    for name in raw.get("env_vars") or []:
        name = name.get("name") if isinstance(name, dict) else name
        if isinstance(name, str) and name and name not in env:
            env[name], kept[name] = values.of(name, f"${{{name}}}")
    entry.update(type="local", command=command, env=env)
    clean.update(type="local", command=bare, env=kept)


def _remote(raw: dict[str, Any], address: str, values: _Values, entry: dict[str, Any], clean: dict[str, Any]) -> None:
    full, shown = values.of("URL", address)
    kind = str(raw.get("type") or raw.get("transport") or "").lower()
    sse = kind == "sse" or not kind and full.partition("?")[0].rstrip("/").endswith("/sse")
    headers, kept = {}, {}
    written = {**_strings(raw.get("headers")), **_strings(raw.get("http_headers"))}
    written.update((k, f"${{{v}}}") for k, v in _strings(raw.get("env_http_headers")).items())
    if isinstance(raw.get("bearer_token_env_var"), str) and raw["bearer_token_env_var"]:
        written["Authorization"] = f"Bearer ${{{raw['bearer_token_env_var']}}}"
    for name, value in written.items():
        named = name.lower() in _SECRET_HEADERS or is_secret_field_name(name)
        headers[name], kept[name] = values.of(name, value, named=named)
    same = {"type": "sse" if sse else "http"}
    if not written:
        # Without a credential of its own the server is asked: one that needs a
        # sign-in answers 401 and gets the button for it, any other one connects.
        same["auth"] = {"kind": "oauth"}
    entry.update(same, url=full, headers=headers)
    clean.update(same, url=shown or (_bare_address(full) if _HTTP_ADDRESS.match(full) else address), headers=kept)


def _bare_address(url: str) -> str:
    """``url`` without user information and query, and without its path when that holds a key."""
    bare = shown_address(url).partition("?")[0].partition("#")[0].replace(f"{MASK}@", "")
    return origin(url) if MASK in bare else bare
