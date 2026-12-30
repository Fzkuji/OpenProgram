"""JSON-RPC-over-stdio client for language servers.

Synchronous by design. A language server call is request/response with
one outstanding request at a time from a single tool invocation, so the
reader runs on a background thread that parses ``Content-Length``-framed
messages and hands responses to whoever is waiting, while notifications
(diagnostics, progress) are stored by URI.

Server processes are wrapped by ``backend.local._invocation`` like every
other child this repo starts, so the configured sandbox applies. Under
``sandbox.mode=workspace-write`` that is exactly right: a language
server reads the workspace and writes nothing outside it.
"""
from __future__ import annotations

import atexit
from collections import deque
from collections.abc import Iterator
import json
import logging
import os
import shlex
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
import tempfile
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

from openprogram.host._platform.process_ownership import ProcessTreeOwner

log = logging.getLogger(__name__)

# Enough for pyright to walk a large repo's imports on first open;
# every request also returns early the moment the response arrives.
REQUEST_TIMEOUT = 30.0
# Diagnostics arrive as an unsolicited notification some time after the
# file is opened. Poll for this long before reporting what we have.
DIAGNOSTICS_TIMEOUT = 20.0
# Maximum wait budget honored by ``get_warm_diagnostics``.
MAX_WARM_DIAGNOSTICS_WAIT_S = 1.5
# A server nobody used for this long is stopped.
IDLE_SECONDS = 900.0
# How many servers are kept. Of more, those unused longest are stopped once
# they are at rest: unused for longer than any request takes.
KEPT_MOST = 4
REST_SECONDS = 2 * REQUEST_TIMEOUT
_WORKSPACE_PREWARM_COOLDOWN_S = 120.0
_WORKSPACE_PREWARM_MAX_ENTRIES = 2_000
_SYSTEM_ROOTS_POSIX = frozenset({
    "/System", "/Library", "/Applications", "/usr", "/etc",
    "/bin", "/sbin", "/dev", "/proc", "/sys", "/run", "/boot", "/lib", "/lib64",
})


class ServerUnavailable(RuntimeError):
    """The language server for this file cannot run here."""


@dataclass(frozen=True)
class ServerSpec:
    """How to start one language's server, and what to say when it is missing."""
    language_id: str
    binary: str
    arguments: tuple[str, ...]
    install_hint: str
    extensions: tuple[str, ...]
    #: What to say on Windows, where the ``install_hint`` command does not exist.
    windows_install: str = ""
    #: Ordered fallback ``(binary, arguments)`` pairs tried when ``binary`` is not installed.
    fallbacks: tuple[tuple[str, tuple[str, ...]], ...] = ()

    @property
    def how_to_install(self) -> str:
        """The install instruction for this system."""
        if sys.platform == "win32" and self.windows_install:
            return self.windows_install
        return f"`{self.install_hint}`"


SERVERS: tuple[ServerSpec, ...] = (
    ServerSpec(
        language_id="python",
        binary="pyright-langserver",
        arguments=("--stdio",),
        install_hint="npm install -g pyright",
        extensions=(".py", ".pyi"),
        fallbacks=(
            ("basedpyright-langserver", ("--stdio",)),
            ("ruff", ("server",)),
        ),
    ),
    ServerSpec(
        language_id="typescript",
        binary="typescript-language-server",
        arguments=("--stdio",),
        install_hint="npm install -g typescript-language-server typescript",
        extensions=(".ts", ".tsx", ".js", ".jsx", ".mts", ".cts"),
        fallbacks=(
            ("vtsls", ("--stdio",)),
        ),
    ),
    ServerSpec(
        language_id="go",
        binary="gopls",
        arguments=("serve",),
        install_hint="go install golang.org/x/tools/gopls@latest",
        extensions=(".go",),
    ),
    ServerSpec(
        language_id="rust",
        binary="rust-analyzer",
        arguments=(),
        install_hint="rustup component add rust-analyzer",
        extensions=(".rs",),
    ),
    ServerSpec(
        language_id="cpp",
        binary="clangd",
        arguments=("--background-index=false",),
        install_hint="brew install llvm  # or apt install clangd",
        extensions=(".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hxx"),
        windows_install="`winget install LLVM.LLVM`, then add its bin folder "
                        "(C:\\Program Files\\LLVM\\bin) to PATH",
    ),
    ServerSpec(
        language_id="java",
        binary="jdtls",
        arguments=(),
        install_hint="brew install jdtls",
        extensions=(".java",),
        windows_install="download Eclipse JDT Language Server from "
                        "https://github.com/eclipse-jdtls/eclipse.jdt.ls and add its bin folder to PATH; "
                        "its jdtls script also needs Java and Python on PATH",
    ),
)

_custom_specs: dict[str, ServerSpec] = {}


def _evict_language_servers(language_id: str) -> list[LanguageServer]:
    removed: list[LanguageServer] = []
    for key in [k for k in _servers if k[0] == language_id]:
        removed.append(_servers.pop(key))
    return removed


def register_server_spec(spec: ServerSpec) -> None:
    """Register or override an LSP :class:`ServerSpec` at runtime (thread-safe)."""
    with _servers_lock:
        _custom_specs[spec.language_id] = spec
        evicted = _evict_language_servers(spec.language_id)
    for server in evicted:
        server.stop()


def unregister_server_spec(language_id: str) -> bool:
    """Remove a custom LSP :class:`ServerSpec` override if registered."""
    with _servers_lock:
        removed = _custom_specs.pop(language_id, None) is not None
        evicted = _evict_language_servers(language_id) if removed else []
    for server in evicted:
        server.stop()
    return removed


def list_server_specs() -> tuple[ServerSpec, ...]:
    """Return all active custom and built-in language server specs (custom overrides first)."""
    with _servers_lock:
        custom = tuple(_custom_specs.values())
        builtins = tuple(s for s in SERVERS if s.language_id not in _custom_specs)
        return custom + builtins


def spec_for_file(file_path: str) -> ServerSpec | None:
    """Return the server spec covering ``file_path``'s extension."""
    extension = os.path.splitext(file_path)[1].lower()
    if not extension:
        return None
    for spec in list_server_specs():
        if extension in {ext.lower() for ext in spec.extensions}:
            return spec
    return None


def path_to_uri(path: str) -> str:
    return Path(path).resolve().as_uri()


def uri_to_path(uri: str) -> str:
    if not uri.startswith("file:"):
        return uri
    parsed = urlparse(uri)
    encoded_path = f"//{parsed.netloc}{parsed.path}" if parsed.netloc else parsed.path
    return url2pathname(encoded_path)


class LanguageServer:
    """One running language server, spoken to over stdio."""

    def __init__(self, spec: ServerSpec, workspace: str,
                 process: subprocess.Popen, tree: ProcessTreeOwner) -> None:
        self.spec = spec
        self.workspace = workspace
        self.process = process
        self.tree = tree  # The process may be a script, the server its child.
        self._lock = threading.Lock()
        self._next_id = 0
        self._responses: dict[str, dict] = {}
        self._response_arrived = threading.Condition()
        self._diagnostics: dict[str, list[dict]] = {}
        self._diagnostic_versions: dict[str, int | None] = {}
        self._last_diagnostics: dict[str, list[dict]] = {}
        self._server_capabilities: dict[str, Any] = {}
        self._opened: set[str] = set()
        self._versions: dict[str, int] = {}
        self._closed = False
        self._stderr_lines: deque[str] = deque(maxlen=64)
        self._stderr_lock = threading.Lock()
        self.last_used_at: float = time.monotonic()
        self._reader = threading.Thread(
            target=self._read_forever, name=f"lsp-{spec.language_id}",
            daemon=True,
        )
        self._reader.start()
        self._stderr_reader = threading.Thread(
            target=self._drain_stderr, name=f"lsp-err-{spec.language_id}",
            daemon=True,
        )
        self._stderr_reader.start()

    def _drain_stderr(self) -> None:
        stream = self.process.stderr
        if stream is None:
            return
        try:
            for raw_line in iter(stream.readline, b""):
                text = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if text:
                    with self._stderr_lock:
                        self._stderr_lines.append(text[:512])
        except Exception:
            log.debug("lsp stderr drain stopped for %s", self.spec.binary, exc_info=True)

    def recent_stderr(self) -> list[str]:
        """Return bounded recent stderr lines emitted by this language server."""
        with self._stderr_lock:
            return list(self._stderr_lines)

    # -- wire format ----------------------------------------------------

    def _send(self, message: dict) -> None:
        self.touch()
        body = json.dumps(message, ensure_ascii=False).encode("utf-8")
        frame = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body
        stdin = self.process.stdin
        if stdin is None or self.process.poll() is not None:
            raise ServerUnavailable(
                f"{self.spec.binary} exited before the request was sent")
        with self._lock:
            stdin.write(frame)
            stdin.flush()

    def _read_forever(self) -> None:
        stdout = self.process.stdout
        if stdout is None:
            return
        try:
            while True:
                headers: dict[str, str] = {}
                while True:
                    line = stdout.readline()
                    if not line:
                        return
                    line = line.strip()
                    if not line:
                        break
                    name, _, value = line.partition(b":")
                    headers[name.strip().lower().decode("ascii")] = (
                        value.strip().decode("ascii")
                    )
                length = int(headers.get("content-length", 0))
                if length <= 0:
                    continue
                body = stdout.read(length)
                if not body:
                    return
                try:
                    message = json.loads(body.decode("utf-8"))
                except json.JSONDecodeError:
                    continue
                self._dispatch(message)
        except Exception as exc:  # reader death must not kill the process
            log.debug("lsp reader for %s stopped: %s", self.spec.binary, exc)
        finally:
            with self._response_arrived:
                self._closed = True
                self._response_arrived.notify_all()

    def _workspace_configuration_item(self, item: Any) -> dict[str, Any]:
        if getattr(self.spec, "language_id", "") != "python":
            return {}
        python_path = _find_workspace_python(self.workspace)
        if not python_path:
            return {}
        section = str(item.get("section") or "").strip() if isinstance(item, dict) else ""
        if section == "python":
            return {"pythonPath": python_path}
        if section == "":
            return {"python": {"pythonPath": python_path}}
        return {}

    def _dispatch(self, message: dict) -> None:
        if "id" in message and ("result" in message or "error" in message):
            with self._response_arrived:
                self._responses[message["id"]] = message
                self._response_arrived.notify_all()
            return
        if message.get("method") == "textDocument/publishDiagnostics":
            params = message.get("params") or {}
            uri = params.get("uri", "")
            pub_version = params.get("version")
            with self._response_arrived:
                current_version = self._versions.get(uri)
                if (
                    isinstance(pub_version, int)
                    and isinstance(current_version, int)
                    and pub_version < current_version
                ):
                    return
                items = list(params.get("diagnostics") or ())
                self._diagnostics[uri] = items
                last_map = getattr(self, "_last_diagnostics", None)
                if isinstance(last_map, dict):
                    last_map[uri] = items
                ver_map = getattr(self, "_diagnostic_versions", None)
                if isinstance(ver_map, dict):
                    ver_map[uri] = pub_version if isinstance(pub_version, int) else current_version
                self._response_arrived.notify_all()
            return
        # Server-to-client requests we do not implement still need an
        # answer, or servers such as pyright stall waiting for one.
        if "id" in message and "method" in message:
            method = message["method"]
            if method == "workspace/configuration":
                items = (message.get("params") or {}).get("items") or [{}]
                result: Any = [self._workspace_configuration_item(item) for item in items]
            else:
                result = None
            self._send({"jsonrpc": "2.0", "id": message["id"], "result": result})

    def touch(self) -> None:
        self.last_used_at = time.monotonic()

    def request(self, method: str, params: dict,
                timeout: float = REQUEST_TIMEOUT) -> Any:
        # String ids, so ours can never collide with the integer ids the
        # server picks for its own requests. Pyright numbers its
        # ``workspace/configuration`` requests from 0 and exits when a
        # client request reuses one of those ids.
        self.touch()
        with self._response_arrived:
            self._next_id += 1
            request_id = f"op-{self._next_id}"
        self._send({"jsonrpc": "2.0", "id": request_id,
                    "method": method, "params": params})
        deadline = time.monotonic() + timeout
        with self._response_arrived:
            while request_id not in self._responses:
                if self._closed:
                    raise ServerUnavailable(
                        f"{self.spec.binary} exited during {method}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"{method} timed out after {timeout:g}s")
                self._response_arrived.wait(remaining)
            message = self._responses.pop(request_id)
        if "error" in message:
            error = message["error"] or {}
            raise RuntimeError(error.get("message") or str(error))
        return message.get("result")

    def notify(self, method: str, params: dict) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    # -- protocol -------------------------------------------------------

    def initialize(self) -> None:
        init_result = self.request("initialize", {
            "processId": os.getpid(),
            "rootUri": path_to_uri(self.workspace),
            "workspaceFolders": [{
                "uri": path_to_uri(self.workspace),
                "name": os.path.basename(self.workspace) or self.workspace,
            }],
            "capabilities": {
                "textDocument": {
                    "publishDiagnostics": {
                        "relatedInformation": True,
                        "versionSupport": True,
                    },
                    "diagnostic": {
                        "dynamicRegistration": False,
                        "relatedDocumentSupport": False,
                    },
                    "definition": {"linkSupport": True},
                    "implementation": {"linkSupport": True},
                    "hover": {"contentFormat": ["markdown", "plaintext"]},
                    "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                    "callHierarchy": {},
                    "codeAction": {
                        "codeActionLiteralSupport": {
                            "codeActionKind": {
                                "valueSet": [
                                    "",
                                    "quickfix",
                                    "refactor",
                                    "refactor.extract",
                                    "refactor.inline",
                                    "refactor.rewrite",
                                    "source",
                                    "source.organizeImports",
                                    "source.fixAll",
                                ],
                            },
                        },
                        "resolveSupport": {"properties": ["edit"]},
                    },
                    "rename": {"prepareSupport": True},
                    "references": {},
                },
                "workspace": {
                    "workspaceFolders": True,
                    "configuration": True,
                    "symbol": {},
                    "workspaceEdit": {
                        "documentChanges": True,
                        "resourceOperations": ["create", "rename", "delete"],
                    },
                },
            },
        })
        if isinstance(init_result, dict):
            caps = init_result.get("capabilities")
            if isinstance(caps, dict):
                self._server_capabilities = caps
        self.notify("initialized", {})

    def supports_pull_diagnostics(self) -> bool:
        """Whether the server advertised LSP 3.17 ``diagnosticProvider`` pull diagnostics."""
        caps = getattr(self, "_server_capabilities", None)
        if not isinstance(caps, dict):
            return False
        provider = caps.get("diagnosticProvider")
        return bool(provider)

    def pull_diagnostics(
        self,
        uri: str,
        *,
        timeout: float = DIAGNOSTICS_TIMEOUT,
    ) -> list[dict] | None:
        """Request LSP 3.17 ``textDocument/diagnostic`` when advertised; return ``None`` if unsupported."""
        if not self.supports_pull_diagnostics():
            return None
        with self._response_arrived:
            version_before = self._versions.get(uri)
        try:
            res = self.request(
                "textDocument/diagnostic",
                {"textDocument": {"uri": uri}},
                timeout=max(0.05, float(timeout)),
            )
        except RuntimeError as exc:
            log.debug("LSP pull diagnostics rejected by %s for %s: %s", self.spec.binary, uri, exc)
            return None
        items: list[dict] | None = None
        if isinstance(res, dict):
            kind = str(res.get("kind") or "").lower()
            if kind == "unchanged":
                with self._response_arrived:
                    last_map = getattr(self, "_last_diagnostics", None)
                    cached = last_map.get(uri) if isinstance(last_map, dict) else None
                    items = list(cached or ())
            elif kind == "full" or isinstance(res.get("items"), list):
                raw_items = res.get("items")
                items = list(raw_items) if isinstance(raw_items, list) else []
        elif isinstance(res, list):
            items = list(res)
        if items is None:
            return None
        with self._response_arrived:
            if self._versions.get(uri) == version_before:
                self._diagnostics[uri] = list(items)
                last_map = getattr(self, "_last_diagnostics", None)
                if isinstance(last_map, dict):
                    last_map[uri] = list(items)
                ver_map = getattr(self, "_diagnostic_versions", None)
                if isinstance(ver_map, dict):
                    ver_map[uri] = version_before
                self._response_arrived.notify_all()
        return items

    def close_document(self, file_path: str) -> None:
        uri = path_to_uri(file_path)
        with self._response_arrived:
            if uri not in self._opened:
                return
            self._opened.discard(uri)
            self._versions.pop(uri, None)
            self._diagnostics.pop(uri, None)
            ver_map = getattr(self, "_diagnostic_versions", None)
            if isinstance(ver_map, dict):
                ver_map.pop(uri, None)
            last_map = getattr(self, "_last_diagnostics", None)
            if isinstance(last_map, dict):
                last_map.pop(uri, None)
            self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
        self.touch()

    def hover(self, uri: str, pos: dict) -> Any:
        return self.request("textDocument/hover", {"textDocument": {"uri": uri}, "position": pos})

    def document_symbols(self, uri: str) -> list[dict]:
        res = self.request("textDocument/documentSymbol", {"textDocument": {"uri": uri}})
        return list(res) if isinstance(res, list) else []

    def workspace_symbols(self, query: str) -> list[dict]:
        res = self.request("workspace/symbol", {"query": str(query)})
        return list(res) if isinstance(res, list) else []

    def implementation(self, uri: str, pos: dict) -> list[dict]:
        res = self.request("textDocument/implementation", {"textDocument": {"uri": uri}, "position": pos})
        if isinstance(res, dict):
            return [res]
        return list(res) if isinstance(res, list) else []

    def call_hierarchy(
        self,
        uri: str,
        pos: dict,
        *,
        direction: str = "incoming",
        timeout: float | None = None,
    ) -> list[dict]:
        eff_timeout = float(timeout) if timeout is not None else REQUEST_TIMEOUT
        items = self.request(
            "textDocument/prepareCallHierarchy",
            {"textDocument": {"uri": uri}, "position": pos},
            timeout=eff_timeout,
        )
        if not isinstance(items, list) or not items:
            return []
        method = (
            "callHierarchy/outgoingCalls"
            if direction == "outgoing"
            else "callHierarchy/incomingCalls"
        )
        res = self.request(method, {"item": items[0]}, timeout=eff_timeout)
        return list(res) if isinstance(res, list) else []

    def code_actions(
        self,
        uri: str,
        range_dict: dict,
        diagnostics: list[dict] | None = None,
        *,
        only: list[str] | None = None,
    ) -> list[dict]:
        context: dict[str, Any] = {"diagnostics": list(diagnostics or ())}
        if only:
            context["only"] = [str(item) for item in only if str(item).strip()]
        res = self.request(
            "textDocument/codeAction",
            {
                "textDocument": {"uri": uri},
                "range": range_dict,
                "context": context,
            },
        )
        return list(res) if isinstance(res, list) else []

    def supports_code_action_resolve(self) -> bool:
        """Whether the server advertised ``codeActionProvider.resolveProvider``."""
        caps = getattr(self, "_server_capabilities", None)
        if not isinstance(caps, dict):
            return False
        provider = caps.get("codeActionProvider")
        return isinstance(provider, dict) and bool(provider.get("resolveProvider"))

    def resolve_code_action(self, action: dict) -> dict:
        """Resolve a lazy LSP ``CodeAction`` via ``codeAction/resolve``."""
        res = self.request("codeAction/resolve", dict(action))
        return res if isinstance(res, dict) else dict(action)

    def supports_prepare_rename(self) -> bool:
        """Whether the server advertised ``renameProvider.prepareProvider``."""
        caps = getattr(self, "_server_capabilities", None)
        if not isinstance(caps, dict):
            return False
        provider = caps.get("renameProvider")
        return isinstance(provider, dict) and bool(provider.get("prepareProvider"))

    def prepare_rename(self, uri: str, pos: dict) -> dict | None:
        """Call ``textDocument/prepareRename`` when supported.

        Returns the server's prepare result dict, or ``None`` when the server
        does not advertise prepare support or returns null (meaning the symbol
        cannot be renamed; callers should check ``supports_prepare_rename()`` to
        distinguish unsupported vs non-renameable).
        """
        res = self.request(
            "textDocument/prepareRename",
            {"textDocument": {"uri": uri}, "position": pos},
        )
        return res if isinstance(res, dict) else None

    def rename(self, uri: str, pos: dict, new_name: str) -> dict | None:
        """Request a workspace-wide symbol rename (``textDocument/rename``)."""
        res = self.request(
            "textDocument/rename",
            {
                "textDocument": {"uri": uri},
                "position": pos,
                "newName": str(new_name),
            },
        )
        return res if isinstance(res, dict) else None

    def open_file(self, file_path: str) -> str:
        """Send the file's current on-disk text, so answers reflect the
        working tree rather than whatever the server last indexed."""
        self.touch()
        uri = path_to_uri(file_path)
        with open(file_path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
        with self._response_arrived:
            was_open = uri in self._opened
            prev_version = self._versions.get(uri)
            version = (prev_version or 0) + 1
            method = "textDocument/didChange" if was_open else "textDocument/didOpen"
            if method == "textDocument/didOpen":
                params = {"textDocument": {
                    "uri": uri, "languageId": self.spec.language_id,
                    "version": version, "text": text,
                }}
            else:
                params = {
                    "textDocument": {"uri": uri, "version": version},
                    "contentChanges": [{"text": text}],
                }
            self._diagnostics.pop(uri, None)
            ver_map = getattr(self, "_diagnostic_versions", None)
            if isinstance(ver_map, dict):
                ver_map.pop(uri, None)
            self._opened.add(uri)
            self._versions[uri] = version
            try:
                self.notify(method, params)
            except Exception:
                if not was_open:
                    self._opened.discard(uri)
                if prev_version is None:
                    self._versions.pop(uri, None)
                else:
                    self._versions[uri] = prev_version
                raise
        return uri

    def close_file(self, file_path: str) -> bool:
        """Notify the server that an open document was closed or deleted."""
        self.touch()
        uri = path_to_uri(file_path)
        with self._response_arrived:
            was_open = uri in self._opened
            if was_open:
                self.notify("textDocument/didClose", {"textDocument": {"uri": uri}})
            self._opened.discard(uri)
            self._versions.pop(uri, None)
            self._diagnostics.pop(uri, None)
            ver_map = getattr(self, "_diagnostic_versions", None)
            if isinstance(ver_map, dict):
                ver_map.pop(uri, None)
            last_map = getattr(self, "_last_diagnostics", None)
            if isinstance(last_map, dict):
                last_map.pop(uri, None)
        return was_open

    def wait_for_diagnostics(self, uri: str,
                             timeout: float = DIAGNOSTICS_TIMEOUT) -> list[dict]:
        deadline = time.monotonic() + timeout
        with self._response_arrived:
            if uri in self._diagnostics:
                return list(self._diagnostics[uri])
        if self.supports_pull_diagnostics():
            rem = deadline - time.monotonic()
            if rem > 0.0:
                try:
                    pulled = self.pull_diagnostics(uri, timeout=rem)
                except TimeoutError:
                    with self._response_arrived:
                        if uri in self._diagnostics:
                            return list(self._diagnostics[uri])
                    raise TimeoutError(f"diagnostics timed out after {timeout:g}s") from None
                if pulled is not None:
                    return pulled
        with self._response_arrived:
            while uri not in self._diagnostics:
                remaining = deadline - time.monotonic()
                if self._closed:
                    raise ServerUnavailable(
                        f"{self.spec.binary} exited while waiting for diagnostics")
                if remaining <= 0:
                    raise TimeoutError(
                        f"diagnostics timed out after {timeout:g}s")
                self._response_arrived.wait(remaining)
            return list(self._diagnostics[uri])

    def stop(self) -> None:
        try:
            self.request("shutdown", {}, timeout=5.0)
            self.notify("exit", {})
            self.process.wait(timeout=5)
        except Exception:
            log.debug("LSP server did not end by itself", exc_info=True)
        self.tree.terminate()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            log.debug("LSP process kill failed", exc_info=True)
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    log.debug("LSP pipe close failed", exc_info=True)


# ---------------------------------------------------------------------------
# One server per (language, workspace), started on first use or auto-prewarmed
# ---------------------------------------------------------------------------

_servers: dict[tuple[str, str], LanguageServer] = {}
_warming: dict[tuple[str, str], threading.Event] = {}
_failed_starts: dict[tuple[str, str], float] = {}
_prewarmed_workspaces: dict[str, float] = {}
_servers_lock = threading.Lock()
_atexit_registered = False
_PREWARM_FAIL_BACKOFF_S = 120.0

_LANGUAGE_MARKERS: dict[str, tuple[str, ...]] = {
    "typescript": ("tsconfig.json", "jsconfig.json", "package.json"),
    "javascript": ("jsconfig.json", "tsconfig.json", "package.json"),
    "python": ("pyproject.toml", "setup.py", "setup.cfg"),
    "rust": ("Cargo.toml",),
    "go": ("go.mod",),
    "java": ("pom.xml", "build.gradle", "build.gradle.kts"),
    "c": ("compile_commands.json", "CMakeLists.txt"),
    "cpp": ("compile_commands.json", "CMakeLists.txt"),
}
_PACKAGE_MARKERS: tuple[str, ...] = (
    "pyproject.toml", "setup.py", "package.json", "tsconfig.json",
    "go.mod", "Cargo.toml", "pom.xml", "build.gradle",
    "CMakeLists.txt", "compile_commands.json",
)


def find_workspace(file_path: str, *, language_id: str | None = None) -> str:
    """Nearest nested monorepo package marker for *language_id*, else ``.git`` ancestor or file directory."""
    pkg_markers = _LANGUAGE_MARKERS.get(str(language_id or "").lower(), _PACKAGE_MARKERS)
    directory = os.path.dirname(os.path.realpath(file_path))
    current = directory
    while True:
        if any(os.path.exists(os.path.join(current, m)) for m in pkg_markers):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    current = directory
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return directory
        current = parent


def _touch_server(server: Any) -> None:
    touch_fn = getattr(server, "touch", None)
    if callable(touch_fn):
        touch_fn()
    else:
        server.last_used_at = time.monotonic()


def _new_windows_folders() -> list[str]:
    """The folders of the registry's PATH on Windows; empty elsewhere.

    An installer changes that PATH; this process keeps the one it started with.
    """
    if sys.platform != "win32":
        return []
    from openprogram.host._platform.tool_folders import registry_path
    return registry_path()


def _find_program(name: str) -> str | None:
    """The path of the server program ``name``, or None when it is not installed."""
    if sys.platform != "win32":
        return shutil.which(name)
    from openprogram.host._platform.tool_folders import which_windows

    def folders() -> Iterator[str]:
        yield from os.environ.get("PATH", os.defpath).split(os.pathsep)
        yield from _new_windows_folders()
    return which_windows(name, folders())


def _main_checkout_from_gitfile(git_file: Path) -> Path | None:
    if not git_file.is_file():
        return None
    try:
        first_line = git_file.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    prefix = "gitdir:"
    if not first_line.lower().startswith(prefix):
        return None
    raw_dir = first_line[len(prefix):].strip()
    if not raw_dir:
        return None
    git_dir = Path(raw_dir)
    git_dir = (git_file.parent / git_dir).resolve() if not git_dir.is_absolute() else git_dir.resolve()
    if git_dir.parent.name == "worktrees" and git_dir.parent.parent.name == ".git":
        main_root = git_dir.parent.parent.parent
        if main_root.is_dir():
            return main_root
    return None


def _iter_workspace_ancestors(workspace: str | Path, *, max_depth: int = 8) -> Iterator[Path]:
    try:
        cur = Path(workspace).resolve()
    except OSError:
        return
    if cur.is_file():
        cur = cur.parent
    seen: set[Path] = set()
    main_root: Path | None = None
    for _ in range(max_depth):
        if cur not in seen:
            seen.add(cur)
            yield cur
        git_marker = cur / ".git"
        if git_marker.exists():
            main_root = _main_checkout_from_gitfile(git_marker)
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if main_root is not None and main_root not in seen:
        yield main_root


def _venv_bin_file(venv_dir: Path, name: str) -> Path | None:
    if sys.platform == "win32":
        scripts = venv_dir / "Scripts"
        for suffix in (".exe", ".cmd", ".bat", ""):
            cand = scripts / f"{name}{suffix}"
            if cand.is_file():
                return cand
        return None
    bin_dir = venv_dir / "bin"
    cand = bin_dir / name
    if cand.is_file():
        return cand
    if name == "python":
        cand3 = bin_dir / "python3"
        if cand3.is_file():
            return cand3
    return None


def _find_workspace_python(workspace: str | Path | None) -> str | None:
    """Locate the target workspace's virtualenv Python interpreter for LSP configuration."""
    if workspace:
        for ancestor in _iter_workspace_ancestors(workspace):
            for venv_name in (".venv", "venv"):
                py_bin = _venv_bin_file(ancestor / venv_name, "python")
                if py_bin is not None:
                    return str(py_bin)
    venv_env = os.environ.get("VIRTUAL_ENV", "").strip()
    if venv_env:
        py_bin = _venv_bin_file(Path(venv_env), "python")
        if py_bin is not None:
            return str(py_bin)
    return None


def _find_workspace_bin(name: str, workspace: str | Path | None) -> str | None:
    """Locate a language server binary inside workspace-local ``.venv`` or ``node_modules/.bin``."""
    if not workspace or os.path.sep in name or (os.path.altsep and os.path.altsep in name):
        return None
    for ancestor in _iter_workspace_ancestors(workspace):
        for venv_name in (".venv", "venv"):
            found = _venv_bin_file(ancestor / venv_name, name)
            if found is not None:
                return str(found)
        node_bin = ancestor / "node_modules" / ".bin"
        if sys.platform == "win32":
            for suffix in (".cmd", ".exe", ""):
                cand = node_bin / f"{name}{suffix}"
                if cand.is_file():
                    return str(cand)
        else:
            cand = node_bin / name
            if cand.is_file():
                return str(cand)
    return None


def _resolve_server_spec(spec: ServerSpec, workspace: str | None = None) -> ServerSpec | None:
    """Resolve primary or fallback server binary from workspace-local bins or PATH."""
    candidates: list[tuple[str, tuple[str, ...]]] = [(spec.binary, spec.arguments), *spec.fallbacks]
    for binary, arguments in candidates:
        local_bin = _find_workspace_bin(binary, workspace)
        if local_bin is not None:
            return replace(spec, binary=local_bin, arguments=arguments, fallbacks=())
        if _find_program(binary) is not None:
            if binary == spec.binary and arguments == spec.arguments:
                return spec
            return replace(spec, binary=binary, arguments=arguments, fallbacks=())
    return None


def get_server(file_path: str) -> LanguageServer:
    """Return the running server for ``file_path``, starting it if needed.

    Raises ``ServerUnavailable`` when the language is unsupported or the
    server binary is not installed.
    """
    spec = spec_for_file(file_path)
    if spec is None:
        supported = ", ".join(s.language_id for s in list_server_specs())
        raise ServerUnavailable(
            f"no language server configured for {os.path.basename(file_path)} "
            f"— supported: {supported}"
        )
    workspace = find_workspace(file_path, language_id=spec.language_id)
    resolved_spec = _resolve_server_spec(spec, workspace)
    if resolved_spec is None:
        raise ServerUnavailable(
            f"unavailable: install {spec.binary} — {spec.how_to_install}")

    key = (spec.language_id, workspace)
    with _servers_lock:
        server = _servers.get(key)
        if server is not None and server.process.poll() is None:
            _touch_server(server)
            return server

    started = _start(resolved_spec, workspace)
    duplicate_to_stop: LanguageServer | None = None
    with _servers_lock:
        existing = _servers.get(key)
        if existing is not None and existing.process.poll() is None:
            _touch_server(existing)
            duplicate_to_stop = started
            result = existing
        else:
            _servers[key] = started
            _failed_starts.pop(key, None)
            global _atexit_registered
            if not _atexit_registered:
                atexit.register(shutdown_all)
                _atexit_registered = True
            result = started
    if duplicate_to_stop is not None:
        duplicate_to_stop.stop()
    else:
        end_idle()
    return result


def _start(spec: ServerSpec, workspace: str) -> LanguageServer:
    # ``_invocation`` is the same sandbox-wrapping entry the MCP stdio
    # client uses for its child. ``LocalBackend.spawn`` is not usable
    # here: it merges stderr into stdout, and a server's log lines in
    # the middle of a Content-Length frame desynchronize the protocol.
    from openprogram.host import sandbox
    from openprogram.host.backend.local import _invocation

    command = shlex.join([spec.binary, *spec.arguments])
    argv = [spec.binary, *spec.arguments]
    if sys.platform == "win32":
        from openprogram.host._platform.command_shell import resolve_shell
        # Git Bash finds no .bat or .cmd file by its name without the extension.
        argv[0] = (
            spec.binary
            if os.path.isfile(spec.binary)
            else (_find_workspace_bin(spec.binary, workspace) or _find_program(spec.binary) or spec.binary)
        )
        shell = resolve_shell()
        if shell.kind != "wsl-bash":  # a Linux shell finds its own programs by name
            command = shell.program_line(argv)
    tree = ProcessTreeOwner()
    try:
        args, use_shell, env, sandboxed = _invocation(command, cwd=workspace)
        if sys.platform == "win32":
            env = dict(os.environ if env is None else env)
            # The server's script starts node, java or python by name.
            env["PATH"] = os.pathsep.join([env.get("PATH", ""), *_new_windows_folders()])
            if sandboxed and sandbox.limits_writing_only():
                # Without the shell, which would read and write the server's messages as text.
                from openprogram.host._platform.terminal import executable_cmd
                args, variables = sandbox.limit_writes(executable_cmd(argv), workspace, sandbox.resolve_policy())
                env.update(variables)
            if not sandboxed:
                # Git Bash cannot start a batch file with blanks in both its path and an argument.
                from openprogram.host._platform.terminal import executable_cmd
                args, use_shell = executable_cmd(argv), False
        process = tree.popen(
            args,
            shell=use_shell,
            cwd=workspace,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except Exception as exc:
        raise ServerUnavailable(f"could not start {spec.binary}: {exc}") from exc
    server = LanguageServer(spec, workspace, process, tree)
    try:
        server.initialize()
    except Exception as exc:
        err_tail = server.recent_stderr()[-3:]
        server.stop()
        tail_msg = f" (stderr: {' | '.join(err_tail)})" if err_tail else ""
        raise ServerUnavailable(
            f"{spec.binary} failed to initialize: {exc}{tail_msg}") from exc
    return server


def ensure_server_warming(
    file_path: str | Path,
    *,
    sync_file: bool = True,
    auto: bool = False,
) -> bool:
    """Start a cold LSP server asynchronously in a daemon thread so post-edit & turn.stop get warm diagnostics."""
    if os.environ.get("OPENPROGRAM_DISABLE_LSP_PREWARM", "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    target_str = str(file_path)
    spec = spec_for_file(target_str)
    if spec is None:
        return False
    workspace = find_workspace(target_str, language_id=spec.language_id)
    if auto and not _is_auto_prewarm_eligible(Path(workspace)):
        return False
    if _resolve_server_spec(spec, workspace) is None:
        return False
    key = (spec.language_id, workspace)
    now_m = time.monotonic()
    with _servers_lock:
        srv = _servers.get(key)
        if srv is not None and srv.process.poll() is None:
            _touch_server(srv)
            return False
        fail_until = _failed_starts.get(key, 0.0)
        if now_m < fail_until:
            return False
        if key in _warming:
            return True
        ev = threading.Event()
        _warming[key] = ev

    def _bg_warm() -> None:
        try:
            get_server(target_str)
            if sync_file and os.path.isfile(target_str):
                sync_warm_file(target_str, deleted=False)
        except Exception as exc:
            log.debug("background LSP prewarm skipped for %s: %s", target_str, exc)
            with _servers_lock:
                _failed_starts[key] = time.monotonic() + _PREWARM_FAIL_BACKOFF_S
        finally:
            with _servers_lock:
                _warming.pop(key, None)
            ev.set()

    threading.Thread(
        target=_bg_warm,
        name=f"lsp-prewarm-{spec.language_id}",
        daemon=True,
    ).start()
    return True


def wait_for_warming_server(file_path: str | Path, *, wait_s: float = 0.0) -> bool:
    """Wait up to *wait_s* (bounded) for an in-flight LSP prewarm covering *file_path*."""
    target_str = str(file_path)
    spec = spec_for_file(target_str)
    if spec is None:
        return False
    workspace = find_workspace(target_str, language_id=spec.language_id)
    key = (spec.language_id, workspace)
    with _servers_lock:
        ev = _warming.get(key)
        srv = _servers.get(key)
        if ev is None and srv is not None and srv.process.poll() is None:
            return True
    if ev is not None and wait_s > 0.0:
        ev.wait(timeout=min(2.0, max(0.0, float(wait_s))))
    with _servers_lock:
        srv_after = _servers.get(key)
        return srv_after is not None and srv_after.process.poll() is None


def _temp_roots() -> tuple[Path, ...]:
    candidates: list[str] = [tempfile.gettempdir()]
    if os.name == "posix":
        candidates.extend(["/tmp", "/var/tmp"])
    for var in ("TMPDIR", "TEMP", "TMP"):
        val = os.environ.get(var, "").strip()
        if val:
            candidates.append(val)
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in candidates:
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            continue
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return tuple(roots)


def _is_auto_prewarm_eligible(root: Path) -> bool:
    try:
        resolved = root.expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    if resolved == resolved.parent:
        return False
    try:
        home = Path.home().expanduser().resolve()
        if resolved == home or resolved in home.parents:
            return False
    except (OSError, RuntimeError):
        log.debug("home dir check skipped for LSP prewarm eligibility", exc_info=True)
    for tmp_root in _temp_roots():
        if resolved == tmp_root or resolved.is_relative_to(tmp_root):
            return False
    if os.name == "posix":
        for sys_root_str in _SYSTEM_ROOTS_POSIX:
            sys_root = Path(sys_root_str)
            if resolved == sys_root or resolved.is_relative_to(sys_root):
                return False
    try:
        from openprogram.state.paths import get_state_dir

        state_dir = Path(get_state_dir()).expanduser().resolve()
        if resolved == state_dir or resolved.is_relative_to(state_dir):
            return False
    except Exception:
        log.debug("state dir check skipped for LSP prewarm eligibility", exc_info=True)
    return True


def prewarm_workspace(
    workspace_dir: str | Path,
    *,
    max_servers: int = 3,
    auto: bool = False,
) -> list[str]:
    """Scan shallow workspace source files and non-blockingly prewarm up to *max_servers* LSP languages."""
    if os.environ.get("OPENPROGRAM_DISABLE_LSP_PREWARM", "").strip().lower() in {"1", "true", "yes", "on"}:
        return []
    root = Path(workspace_dir)
    if not root.is_dir():
        return []
    if auto:
        if not _is_auto_prewarm_eligible(root):
            return []
        try:
            canon_root = str(root.resolve())
        except OSError:
            return []
        now_m = time.monotonic()
        with _servers_lock:
            last_warm = _prewarmed_workspaces.get(canon_root, 0.0)
            if now_m - last_warm < _WORKSPACE_PREWARM_COOLDOWN_S:
                return []
            _prewarmed_workspaces[canon_root] = now_m
            if len(_prewarmed_workspaces) > 64:
                oldest = min(_prewarmed_workspaces, key=_prewarmed_workspaces.__getitem__)
                _prewarmed_workspaces.pop(oldest, None)
    skip_dirs = frozenset({
        ".git", "node_modules", ".venv", "venv", "__pycache__",
        "dist", "build", "target", ".next", ".tox", ".mypy_cache", ".pytest_cache",
    })
    cap = max(1, min(8, int(max_servers)))
    warmed: list[str] = []
    seen_langs: set[str] = set()
    entries_seen = 0
    try:
        for cur_root, dirs, files in os.walk(root, topdown=True):
            rel_parts = Path(cur_root).relative_to(root).parts
            dirs[:] = sorted(d for d in dirs if d not in skip_dirs and len(rel_parts) < 2)
            for fname in sorted(files):
                entries_seen += 1
                if entries_seen > _WORKSPACE_PREWARM_MAX_ENTRIES:
                    return warmed
                cand = os.path.join(cur_root, fname)
                spec = spec_for_file(cand)
                if spec is None or spec.language_id in seen_langs:
                    continue
                seen_langs.add(spec.language_id)
                if ensure_server_warming(cand, sync_file=False):
                    warmed.append(spec.language_id)
                if len(warmed) >= cap:
                    return warmed
    except OSError:
        log.debug("prewarm_workspace scan stopped early for %s", workspace_dir, exc_info=True)
    return warmed


def get_warm_diagnostics(path: str | Path, *, wait_s: float = 0.0) -> list[dict[str, Any]]:
    """Return cached or freshly pulled LSP diagnostics for ``path`` from already-warm servers (never spawns cold processes)."""
    try:
        uri = Path(path).resolve().as_uri()
    except OSError:
        return []
    with _servers_lock:
        servers = list(_servers.values())
    budget = min(max(0.0, float(wait_s)), MAX_WARM_DIAGNOSTICS_WAIT_S)
    deadline = time.monotonic() + budget if budget > 0.0 else 0.0
    for server in servers:
        proc = getattr(server, "process", None)
        if proc is not None and proc.poll() is not None:
            continue
        cond = getattr(server, "_response_arrived", None)
        lock_ctx = cond if cond is not None else getattr(server, "_lock", _servers_lock)
        is_opened = False
        with lock_ctx:
            diags_map = getattr(server, "_diagnostics", None)
            if isinstance(diags_map, dict) and uri in diags_map:
                return list(diags_map[uri] or ())
            is_opened = (
                not getattr(server, "_closed", False)
                and uri in getattr(server, "_opened", ())
            )
        if budget <= 0.0 or not is_opened:
            continue
        supports_pull = getattr(server, "supports_pull_diagnostics", None)
        pull_fn = getattr(server, "pull_diagnostics", None)
        if callable(supports_pull) and callable(pull_fn) and supports_pull():
            rem = deadline - time.monotonic()
            if rem > 0.0:
                try:
                    pulled = pull_fn(uri, timeout=rem)
                    if isinstance(pulled, list):
                        return list(pulled)
                except (TimeoutError, ServerUnavailable):
                    log.debug("warm LSP pull diagnostics unavailable or timed out for %s", path, exc_info=True)
                except Exception:
                    log.debug("warm LSP pull diagnostics failed for %s", path, exc_info=True)
        if cond is not None:
            with cond:
                diags_map = getattr(server, "_diagnostics", None)
                while (
                    isinstance(diags_map, dict)
                    and uri not in diags_map
                    and not getattr(server, "_closed", False)
                ):
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        break
                    cond.wait(timeout=rem)
                if isinstance(diags_map, dict) and uri in diags_map:
                    return list(diags_map[uri] or ())
    return []


def sync_warm_file(file_path: str | Path, *, deleted: bool = False) -> int:
    """Push ``didOpen``/``didChange`` (or ``didClose`` + watched-file delete) to warm LSP servers only."""
    try:
        resolved = Path(os.path.realpath(file_path))
        ext = resolved.suffix.lower()
        uri = resolved.as_uri()
    except OSError:
        return 0
    if not ext:
        return 0
    with _servers_lock:
        servers = list(_servers.values())
    synced = 0
    for server in servers:
        try:
            proc = getattr(server, "process", None)
            if proc is not None and proc.poll() is not None:
                continue
            spec = getattr(server, "spec", None)
            exts = {e.lower() for e in getattr(spec, "extensions", ())} if spec is not None else set()
            if ext not in exts:
                continue
            ws_raw = getattr(server, "workspace", "")
            if not ws_raw:
                continue
            ws_root = Path(ws_raw).resolve()
            if not (resolved == ws_root or resolved.is_relative_to(ws_root)):
                continue
            if deleted:
                server.close_file(str(resolved))
                server.notify(
                    "workspace/didChangeWatchedFiles",
                    {"changes": [{"uri": uri, "type": 3}]},
                )
            else:
                server.open_file(str(resolved))
            synced += 1
        except Exception as exc:
            log.debug("warm LSP sync failed for %s: %s", file_path, exc)
    return synced


def end_idle(at_most: float | None = None) -> list[tuple[str, str]]:
    """Stop the servers unused for :data:`IDLE_SECONDS`, or ``at_most`` when that is
    shorter, and those at rest beyond :data:`KEPT_MOST`; their keys."""
    longest = IDLE_SECONDS if at_most is None else min(IDLE_SECONDS, at_most)
    now = time.monotonic()
    with _servers_lock:
        oldest_first = sorted(_servers, key=lambda key: _servers[key].last_used_at)
        beyond = len(oldest_first) - KEPT_MOST
        ended = [(key, _servers.pop(key)) for place, key in enumerate(oldest_first)
                 if now - _servers[key].last_used_at >= (min(longest, REST_SECONDS) if place < beyond else longest)]
    for _key, server in ended:
        server.stop()
    return [key for key, _server in ended]


def shutdown_all() -> None:
    """Stop every cached server. Registered at exit; also callable directly."""
    with _servers_lock:
        servers = list(_servers.values())
        _servers.clear()
        _prewarmed_workspaces.clear()
        _failed_starts.clear()
    for server in servers:
        server.stop()
