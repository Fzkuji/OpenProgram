"""Config schema + loader for MCP servers.

Reads ``<state_dir>/mcp_servers.json`` (state dir resolves through
``openprogram.state.paths.get_state_dir``, so per-profile setups work too).
Returns a list of :class:`MCPServerConfig` for each ``enabled`` server.

Transports:

  * ``local`` — stdio subprocess. Uses ``command`` + ``env``.
  * ``http`` — Streamable HTTP. Uses ``url`` + ``headers`` + ``auth``.
  * ``sse``  — legacy SSE transport. Uses ``url`` + ``headers`` + ``auth``.

File format::

    {
      "servers": {
        "drawio": {
          "type": "local",
          "command": ["npx", "-y", "@drawio/mcp"],
          "env": {},
          "enabled": true,
          "timeout_seconds": 30
        },
        "linear": {
          "type": "http",
          "url": "https://mcp.linear.app/mcp",
          "auth": {"kind": "oauth", "client_name": "OpenProgram"},
          "enabled": true
        },
        "internal": {
          "type": "http",
          "url": "https://mcp.example.com/mcp",
          "headers": {"X-Tenant": "acme"},
          "auth": {"kind": "bearer", "token": "abc..."},
          "enabled": true
        }
      }
    }
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

# Module reference (not ``from ... import get_state_dir``) — tests
# monkeypatch ``openprogram.state.paths.get_state_dir`` to redirect state
# I/O to a tmp dir. A direct import would freeze the original function
# at the moment config.py is loaded; if first import happens while a
# test's monkeypatch is active, the patched function leaks across
# tests. Going through the module ensures every call reads the
# attribute live.
from openprogram.state import paths as _paths

# One mask shape across the whole product, so an MCP env value and an API
# key render identically in the UI.
from openprogram.host.security.credential_mask import mask_credential

_log = logging.getLogger(__name__)


CONFIG_FILENAME = "mcp_servers.json"
#: Signalled when the stored servers changed; ``mcp`` is about the running ones.
CONFIG_TOPIC = "mcp.configuration"

LOCAL = "local"
HTTP = "http"
SSE = "sse"
_KNOWN_TRANSPORTS = (LOCAL, HTTP, SSE)

AUTH_NONE = "none"
AUTH_BEARER = "bearer"
AUTH_OAUTH = "oauth"
_KNOWN_AUTH_KINDS = (AUTH_NONE, AUTH_BEARER, AUTH_OAUTH)

SANDBOX_AUTO = "auto"
SANDBOX_REQUIRED = "required"
SANDBOX_OFF = "off"
_KNOWN_SANDBOX_MODES = (SANDBOX_AUTO, SANDBOX_REQUIRED, SANDBOX_OFF)
_KNOWN_QUOTA_KEYS = (
    "max_memory_mb",
    "max_cpu_seconds",
    "max_processes",
    "max_file_size_mb",
)


#: A tool call without an answer or progress for this long is given up. A
#: person can stop it earlier; a build or a query is not cut at the 30 s a
#: start may take.
DEFAULT_CALL_SECONDS = 300.0

#: A local server that nothing used for this long is stopped, unless its entry
#: says otherwise (``idle_minutes``, ``keep_running``).
DEFAULT_IDLE_MINUTES = 30.0

#: Where a browser sign-in returns to.
LOOPBACK = "127.0.0.1"


@dataclass
class OAuthSettings:
    """Optional knobs for the OAuth 2.1 PKCE flow.

    All fields are optional — defaults work for any MCP server that
    supports dynamic client registration (RFC 7591), which is the
    common case. ``client_id``/``client_secret`` only need to be set
    for servers that pre-register clients.
    """

    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    scope: Optional[str] = None
    client_name: str = "OpenProgram"
    # 0 = pick a free port at runtime. Pin to a specific port only if
    # the server's allowlist requires a fixed redirect_uri.
    redirect_port: int = 0
    # The name of this computer in the redirect address. Some makers accept
    # http only for ``localhost`` (Slack, Microsoft).
    redirect_host: str = LOOPBACK

    def to_storage_dict(self) -> dict:
        """Full values — for the on-disk config file only."""
        out: dict = {
            "client_name": self.client_name,
            "redirect_port": int(self.redirect_port),
        }
        if self.client_id:
            out["client_id"] = self.client_id
        if self.client_secret:
            out["client_secret"] = self.client_secret
        if self.scope:
            out["scope"] = self.scope
        if self.redirect_host != LOOPBACK:
            out["redirect_host"] = self.redirect_host
        return out

    @classmethod
    def from_dict(cls, raw: dict) -> "OAuthSettings":
        return cls(
            client_id=_opt_str(raw.get("client_id")),
            client_secret=_opt_str(raw.get("client_secret")),
            scope=_opt_str(raw.get("scope")),
            client_name=str(raw.get("client_name") or "OpenProgram"),
            redirect_port=int(raw.get("redirect_port") or 0),
            redirect_host="localhost" if raw.get("redirect_host") == "localhost" else LOOPBACK,
        )

    @property
    def redirect_address(self) -> str:
        """The redirect address to register with a client of one's own; ``""``
        while the port is chosen at each sign-in."""
        return f"http://{self.redirect_host}:{self.redirect_port}/callback" if self.redirect_port else ""


@dataclass
class MCPServerConfig:
    """Resolved config for a single MCP server.

    Fields are union-typed: ``command``/``env`` only apply to
    ``type=local``; ``url``/``headers``/``auth_*`` only apply to
    ``type=http`` or ``type=sse``. :func:`parse_entry` enforces this.
    """

    name: str
    type: str = LOCAL
    # local-only ------------------------------------------------------
    command: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    # "" takes the default: off, or auto when the entry sets a limit that only
    # the sandbox enforces (see ``_default_sandbox``).
    sandbox: str = ""
    network_domains: list[str] = field(default_factory=list)
    writable_roots: list[str] = field(default_factory=list)
    resource_quotas: dict[str, int] | None = None
    # remote-only -----------------------------------------------------
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    auth_kind: str = AUTH_NONE
    bearer_token: Optional[str] = None
    oauth: Optional[OAuthSettings] = None
    # shared ----------------------------------------------------------
    enabled: bool = True
    # A start, a list, a resource or prompt read may take this long.
    timeout_seconds: float = 30.0
    # A tool may work longer: how long it may stay silent, a progress
    # notification being a sign of life. None takes ``DEFAULT_CALL_SECONDS``,
    # or ``timeout_seconds`` when that is longer.
    tool_timeout_seconds: Optional[float] = None
    # Catalog provenance — set when the server was installed via
    # ``POST /api/mcp/servers`` carrying ``source_catalog_url``. Used by
    # the update-check path (``/api/mcp/catalog/diff``) to detect when
    # the upstream catalog entry has drifted and surface an "Update
    # available" badge in the UI. Both stay None for servers added
    # by-hand (curl / mcp_servers.json edit) — those never trigger
    # update prompts.
    source_catalog_url: Optional[str] = None
    source_entry_hash: Optional[str] = None
    # When False (default), tools from this server are registered with
    # ``defer=True`` so their full JSON Schemas don't bloat every LLM
    # request — the model discovers them via the deferred-tool catalog
    # in the system prompt and uses ``tool_search`` to load on demand.
    # Flip to True for a server whose tools the model uses every turn
    # (e.g. a focused drawio server with a handful of tools); the full
    # schema then appears in the initial tools array from turn 1.
    #
    # Per-tool ``_meta['anthropic/alwaysLoad'] == true`` overrides
    # server policy for individual tools (matches claude-code semantics).
    always_load: bool = False
    # A local server whose tools are known starts at its first request and is
    # stopped when nothing used it for a while. True starts it with
    # OpenProgram and keeps it running: for one that works on its own or
    # holds state between calls, such as an open browser.
    keep_running: bool = False
    # The projects whose conversations may use it, by id; none stands for
    # every conversation (``scope.py``).
    projects: list[str] = field(default_factory=list)
    # The folder a local server starts in; "" is the worker's own.
    cwd: str = ""
    # How long a local server may stay unused before it is stopped. None takes
    # ``DEFAULT_IDLE_MINUTES`` (:attr:`idle_limit_minutes`).
    idle_minutes: Optional[float] = None

    def __post_init__(self) -> None:
        if not self.sandbox:
            self.sandbox = self._default_sandbox()

    def _default_sandbox(self) -> str:
        """Off: an owner's server runs as an ordinary program. A domain list,
        writable roots or quotas apply only inside the sandbox, so setting one
        of them turns it on."""
        limited = self.network_domains or self.writable_roots or self.resource_quotas
        return SANDBOX_AUTO if limited else SANDBOX_OFF

    @property
    def call_limit_seconds(self) -> float:
        """How long a tool call may go without a sign of the server."""
        if self.tool_timeout_seconds is not None:
            return self.tool_timeout_seconds
        return max(DEFAULT_CALL_SECONDS, self.timeout_seconds)

    @property
    def idle_limit_minutes(self) -> float:
        return self.idle_minutes or DEFAULT_IDLE_MINUTES

    @property
    def is_remote(self) -> bool:
        return self.type in (HTTP, SSE)

    def _common_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "type": self.type,
            "enabled": self.enabled,
            "timeout_seconds": self.timeout_seconds,
            "always_load": self.always_load,
        }
        if self.keep_running:
            out["keep_running"] = True
        if self.idle_minutes is not None:
            out["idle_minutes"] = self.idle_minutes
        if self.projects:
            out["projects"] = list(self.projects)
        if self.tool_timeout_seconds is not None:
            out["tool_timeout_seconds"] = self.tool_timeout_seconds
        if self.source_catalog_url:
            out["source_catalog_url"] = self.source_catalog_url
        if self.source_entry_hash:
            out["source_entry_hash"] = self.source_entry_hash
        if self.type == LOCAL:
            out["command"] = list(self.command)
            if self.cwd:
                out["cwd"] = self.cwd
            # Only a choice is stored; the default stays free to change.
            if self.sandbox != self._default_sandbox():
                out["sandbox"] = self.sandbox
            if self.network_domains:
                out["network_domains"] = list(self.network_domains)
            if self.writable_roots:
                out["writable_roots"] = list(self.writable_roots)
            if self.resource_quotas is not None:
                out["resource_quotas"] = dict(self.resource_quotas)
        else:
            out["url"] = self.url
        return out

    def to_storage_dict(self) -> dict:
        """Full config including every secret — on-disk form only.

        Never hand this to an HTTP response; use
        :meth:`to_response_dict` there.
        """
        out = self._common_dict()
        if self.type == LOCAL:
            out["env"] = dict(self.env)
        else:
            out["headers"] = dict(self.headers)
            auth_obj: dict[str, Any] = {"kind": self.auth_kind}
            if self.auth_kind == AUTH_BEARER and self.bearer_token:
                auth_obj["token"] = self.bearer_token
            if self.auth_kind == AUTH_OAUTH and self.oauth is not None:
                auth_obj.update(self.oauth.to_storage_dict())
            out["auth"] = auth_obj
        return out

    def to_response_dict(self) -> dict:
        """API-safe config: every ``env`` / ``header`` / auth-secret value
        replaced by a mask, so no route hands back a stored secret.

        Values are masked wholesale rather than by name-matching: an MCP
        server's ``env`` is free-form, so ``ENDPOINT`` can hold a signed
        URL just as easily as ``API_KEY`` holds a key. Names stay visible
        (the UI needs them to show what is configured); values never are.
        """
        out = self._common_dict()
        if self.type == LOCAL:
            out["env"] = mask_secret_map(self.env)
        else:
            out["headers"] = mask_secret_map(self.headers)
            auth_obj: dict[str, Any] = {"kind": self.auth_kind}
            if self.auth_kind == AUTH_BEARER:
                auth_obj["has_token"] = bool(self.bearer_token)
                if self.bearer_token:
                    auth_obj["masked_token"] = mask_credential(self.bearer_token)
            if self.auth_kind == AUTH_OAUTH and self.oauth is not None:
                auth_obj["client_name"] = self.oauth.client_name
                auth_obj["redirect_port"] = int(self.oauth.redirect_port)
                if self.oauth.redirect_address:
                    auth_obj["redirect_address"] = self.oauth.redirect_address
                if self.oauth.scope:
                    auth_obj["scope"] = self.oauth.scope
                if self.oauth.client_id:
                    auth_obj["client_id"] = self.oauth.client_id
                auth_obj["has_client_secret"] = bool(self.oauth.client_secret)
                if self.oauth.client_secret:
                    auth_obj["masked_client_secret"] = mask_credential(
                        self.oauth.client_secret
                    )
            out["auth"] = auth_obj
        return out


def mask_secret_map(values: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Render an ``env`` / ``headers`` map for an API response.

    Each name maps to ``{"has_value": bool, "masked": str}`` — presence
    and shape, never the value. The dict-valued shape (rather than a
    masked plain string) makes it impossible for a caller to mistake a
    response map for something it can post straight back.
    """
    return {
        str(k): {"has_value": bool(v), "masked": mask_credential(str(v))}
        for k, v in values.items()
    }


def get_config_path() -> Path:
    return _paths.get_state_dir() / CONFIG_FILENAME


# --- Roots (workspace URIs advertised to every MCP server) ----------
#
# MCP's "roots" capability lets the host tell servers "these are the
# directories / URIs you're allowed to operate on". Filesystem-flavoured
# servers (the official @modelcontextprotocol/server-filesystem, plus
# anything else that wants to scope itself to a user's workspace) read
# this list via the standard ``roots/list`` request. Stored alongside
# the ``servers`` dict so one file holds all MCP host state.


def load_roots() -> list[dict[str, str]]:
    """Return the global roots list from ``mcp_servers.json``.

    Shape: ``[{"uri": "file:///abs/path", "name": "label"}, ...]``.
    Missing file / missing key → empty list (server gets an empty
    list, never an error, so a fresh install doesn't break filesystem
    MCP servers — they simply see no allowed paths and can decide
    whether to refuse or fall back).
    """
    path = get_config_path()
    if not path.is_file():
        return []
    try:
        raw = _document(path, path.read_bytes())
    except OSError:
        return []
    items = raw.get("roots")
    if not isinstance(items, list):
        return []
    out: list[dict[str, str]] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        uri = entry.get("uri")
        if not isinstance(uri, str) or not uri.strip():
            continue
        name = entry.get("name") or _name_from_uri(uri)
        out.append({"uri": uri.strip(), "name": str(name)})
    return out


def save_roots(
    roots: list[dict[str, str]], *, expected_revision: str | None = None
) -> Path:
    """Persist the roots list, preserving the ``servers`` block."""
    path = get_config_path()
    cleaned: list[dict[str, str]] = []
    for entry in roots:
        if isinstance(entry, str):
            entry = {"uri": entry}
        if not isinstance(entry, dict):
            continue
        uri = (entry.get("uri") or "").strip()
        if not uri:
            continue
        name = entry.get("name") or _name_from_uri(uri)
        cleaned.append({"uri": uri, "name": str(name)})

    def update(raw: bytes | None) -> bytes:
        payload = _document(path, raw)
        payload["roots"] = cleaned
        return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")

    from openprogram.state.files.private import _private_atomic_update

    root = _paths.get_state_dir()
    root.mkdir(parents=True, exist_ok=True)
    _private_atomic_update(path, update, root=root, expected_revision=expected_revision)
    return path


def _name_from_uri(uri: str) -> str:
    """Default label when the user doesn't provide one — the path's
    last component for file:// URIs, the host for http(s)://, the
    full URI otherwise.
    """
    if uri.startswith("file://"):
        from pathlib import PurePosixPath

        return PurePosixPath(uri[len("file://") :]).name or uri
    if uri.startswith(("http://", "https://")):
        from urllib.parse import urlparse

        return urlparse(uri).netloc or uri
    return uri


def get_tokens_dir() -> Path:
    """Directory holding OAuth token files for remote MCP servers."""
    p = _paths.get_state_dir() / "mcp_tokens"
    p.mkdir(parents=True, exist_ok=True)
    return p


def load_configs(*, include_disabled: bool = False) -> list[MCPServerConfig]:
    """Load server configs from disk.

    By default, returns only enabled servers (matching the original
    worker-startup semantics: disabled ones are skipped). The webui
    management endpoints pass ``include_disabled=True`` so disabled
    entries still appear in the management list.

    Missing file → empty list. Malformed file → the servers of its last
    good copy, else an empty list, and a line in the log (don't crash
    worker startup over a typo).
    """
    configs, _revision_value = load_configs_with_revision(
        include_disabled=include_disabled
    )
    return configs


def load_configs_with_revision(
    *, include_disabled: bool = False
) -> tuple[list[MCPServerConfig], str]:
    """Load configs plus the fingerprint of the exact bytes that were parsed."""
    path = get_config_path()
    root = _paths.get_state_dir()
    root.mkdir(parents=True, exist_ok=True)
    from openprogram.state.files.private import _private_file_lock, _read_private_bytes, _revision

    with _private_file_lock(path, root=root):
        raw_bytes = _read_private_bytes(path, root=root)
        revision = _revision(raw_bytes)
        raw = _document(path, raw_bytes)

    servers_obj = raw.get("servers")
    if not isinstance(servers_obj, dict):
        return [], revision

    out: list[MCPServerConfig] = []
    for name, entry in servers_obj.items():
        if not isinstance(entry, dict):
            continue
        cfg = parse_entry(name, entry)
        if cfg is None:
            continue
        if cfg.enabled or include_disabled:
            out.append(cfg)
    return out, revision


def save_configs(
    configs: Iterable[MCPServerConfig], *, expected_revision: str | None = None
) -> Path:
    """Persist a full set of server configs back to disk.

    The file is rewritten as a whole (read-modify-write style).
    Callers are expected to pass the *complete* desired set — adding
    or removing entries is the caller's job.

    Preserves any sibling top-level keys (``roots``) the same way
    :func:`save_roots` preserves ``servers``.
    """
    save_configs_revision(configs, expected_revision=expected_revision)
    return get_config_path()


def save_configs_revision(
    configs: Iterable[MCPServerConfig], *, expected_revision: str | None = None
) -> str:
    """Persist a complete server set and return the published byte revision."""
    path = get_config_path()
    servers = {cfg.name: cfg.to_storage_dict() for cfg in configs}

    def update(raw: bytes | None) -> bytes:
        payload = _document(path, raw)
        payload["servers"] = servers
        return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")

    from openprogram.state.files.private import _private_atomic_update

    root = _paths.get_state_dir()
    root.mkdir(parents=True, exist_ok=True)
    result = _private_atomic_update(
        path, update, root=root, expected_revision=expected_revision
    )
    from openprogram.host._platform import changes

    changes.signal(CONFIG_TOPIC)
    return result.revision


def _document(path: Path, raw: bytes | None) -> dict:
    """The object in ``raw``, the bytes of the file at ``path``.

    A person edits this file, so it may be in the Windows ANSI code page.
    Bytes that are no JSON are kept beside the file and answered by its last
    good copy: a change starts from this object and replaces the file.
    """
    from openprogram.state.files.last_good import load_json
    from openprogram.state.files.text_encoding import decoded

    document = None
    try:
        document = json.loads(raw) if raw is not None else {}
    except UnicodeDecodeError:
        text = decoded(raw)
        if "\ufffd" not in text:  # Every byte has a character.
            try:
                document = json.loads(text)
            except ValueError:
                pass
    except ValueError:
        pass
    if document is None:
        document = load_json(path, raw)
    return document if isinstance(document, dict) else {}


def _write_private_json(path: Path, payload: dict) -> None:
    """Owner-only full replacement used by compatibility callers."""

    from openprogram.state.files.private import _private_atomic_write

    root = _paths.get_state_dir()
    root.mkdir(parents=True, exist_ok=True)
    _private_atomic_write(
        path,
        lambda handle: handle.write(
            json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
        ),
        root=root,
    )


def _above_zero(name: str, field_name: str, value: Any) -> Optional[float]:
    """The configured amount; None, the default, for one that is no amount."""
    if not value:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        seconds = 0.0
    if 0 < seconds < float("inf"):
        return seconds
    _log.warning("server '%s': %s must be a number above 0, using the default", name, field_name)
    return None


def parse_entry(name: str, entry: dict) -> Optional[MCPServerConfig]:
    """Validate + coerce one dict into a :class:`MCPServerConfig`.

    Returns ``None`` on bad input (logs a warning).
    """
    transport = str(entry.get("type", LOCAL))
    if transport not in _KNOWN_TRANSPORTS:
        _log.warning("skipping server '%s': unknown type '%s' (expected one of %s)",
                     name, transport, _KNOWN_TRANSPORTS)
        return None

    enabled = bool(entry.get("enabled", True))
    timeout = float(entry.get("timeout_seconds", 30.0))
    tool_timeout = _above_zero(name, "tool_timeout_seconds", entry.get("tool_timeout_seconds"))
    idle_minutes = _above_zero(name, "idle_minutes", entry.get("idle_minutes"))
    always_load = bool(entry.get("always_load", False))
    keep_running = bool(entry.get("keep_running", False))
    projects = [p for p in entry.get("projects") or () if isinstance(p, str) and p] \
        if isinstance(entry.get("projects"), list) else []
    source_catalog_url = entry.get("source_catalog_url")
    source_entry_hash = entry.get("source_entry_hash")
    if not isinstance(source_catalog_url, str):
        source_catalog_url = None
    if not isinstance(source_entry_hash, str):
        source_entry_hash = None

    if transport == LOCAL:
        command = entry.get("command")
        if not isinstance(command, list) or not command:
            _log.warning("skipping server '%s': missing/empty command list", name)
            return None
        env_obj = entry.get("env", {})
        if not isinstance(env_obj, dict):
            env_obj = {}
        sb_mode = str(entry.get("sandbox") or "").strip().lower()  # "": the default
        if sb_mode and sb_mode not in _KNOWN_SANDBOX_MODES:
            # Whoever wrote a mode wanted a sandbox.
            _log.warning("server '%s': unknown sandbox mode '%s', using '%s'", name, sb_mode, SANDBOX_AUTO)
            sb_mode = SANDBOX_AUTO
        raw_domains = entry.get("network_domains")
        net_domains: list[str] = []
        if isinstance(raw_domains, list):
            net_domains = [str(d).strip() for d in raw_domains[:64] if isinstance(d, str) and str(d).strip()]
        raw_roots = entry.get("writable_roots")
        w_roots: list[str] = []
        if isinstance(raw_roots, list):
            w_roots = [str(r).strip() for r in raw_roots[:64] if isinstance(r, str) and str(r).strip()]
        raw_quotas = entry.get("resource_quotas")
        quotas_clean: dict[str, int] | None = None
        if isinstance(raw_quotas, dict):
            parsed_q: dict[str, int] = {}
            for qk in _KNOWN_QUOTA_KEYS:
                qv = raw_quotas.get(qk)
                if qv is not None and not isinstance(qv, bool):
                    try:
                        qi = int(qv)
                    except (TypeError, ValueError):
                        continue
                    if qi > 0:
                        parsed_q[qk] = qi
            if parsed_q:
                quotas_clean = parsed_q
        return MCPServerConfig(
            name=name,
            type=transport,
            command=[str(x) for x in command],
            env={str(k): str(v) for k, v in env_obj.items()},
            sandbox=sb_mode,
            network_domains=net_domains,
            writable_roots=w_roots,
            resource_quotas=quotas_clean,
            enabled=enabled,
            timeout_seconds=timeout,
            tool_timeout_seconds=tool_timeout,
            always_load=always_load,
            keep_running=keep_running,
            projects=projects,
            cwd=_opt_str(entry.get("cwd")) or "",
            idle_minutes=idle_minutes,
            source_catalog_url=source_catalog_url,
            source_entry_hash=source_entry_hash,
        )

    # remote (http / sse) --------------------------------------------
    url = entry.get("url")
    if not isinstance(url, str) or not url.strip():
        _log.warning("skipping server '%s': missing 'url' for transport '%s'",
                     name, transport)
        return None

    headers_obj = entry.get("headers", {})
    if not isinstance(headers_obj, dict):
        headers_obj = {}
    headers = {str(k): str(v) for k, v in headers_obj.items()}

    auth_raw = entry.get("auth") or {"kind": AUTH_NONE}
    if not isinstance(auth_raw, dict):
        _log.warning("server '%s': 'auth' must be an object, defaulting to none", name)
        auth_raw = {"kind": AUTH_NONE}
    auth_kind = str(auth_raw.get("kind", AUTH_NONE))
    if auth_kind not in _KNOWN_AUTH_KINDS:
        _log.warning("server '%s': unknown auth kind '%s', defaulting to none",
                     name, auth_kind)
        auth_kind = AUTH_NONE

    bearer_token: Optional[str] = None
    oauth: Optional[OAuthSettings] = None
    if auth_kind == AUTH_BEARER:
        bearer_token = _opt_str(auth_raw.get("token"))
        if not bearer_token:
            _log.warning("server '%s': bearer auth without 'token' — set it via the "
                         "management API", name)
    elif auth_kind == AUTH_OAUTH:
        oauth = OAuthSettings.from_dict(auth_raw)

    return MCPServerConfig(
        name=name,
        type=transport,
        url=url.strip(),
        headers=headers,
        auth_kind=auth_kind,
        bearer_token=bearer_token,
        oauth=oauth,
        enabled=enabled,
        timeout_seconds=timeout,
        tool_timeout_seconds=tool_timeout,
        always_load=always_load,
        keep_running=keep_running,
        projects=projects,
        idle_minutes=idle_minutes,
        source_catalog_url=source_catalog_url,
        source_entry_hash=source_entry_hash,
    )


def _opt_str(v: Any) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


# --- Catalog-entry hashing -----------------------------------------
#
# To detect "the upstream catalog changed this server's config", we
# hash only the *config-relevant* keys — everything else (UI hints
# like description / tags / homepage, plus the user-local toggles
# ``enabled`` / ``always_load`` / ``keep_running`` / ``idle_minutes`` / ``source_*``) is excluded so a
# user enabling/disabling a local copy never makes it look outdated.

_CATALOG_HASHED_KEYS: tuple[str, ...] = (
    "type",
    "command",
    "env",
    "sandbox",
    "network_domains",
    "writable_roots",
    "resource_quotas",
    "url",
    "headers",
    "auth",
    "timeout_seconds",
    "tool_timeout_seconds",
)


def catalog_entry_hash(entry: dict) -> str:
    """Stable SHA-256 over the parts of a catalog entry that define
    how the server connects + authenticates. Field order doesn't
    matter (we sort), missing fields collapse to empty. Same hash on
    both the catalog (upstream) side and the local server side ⇒
    server is up-to-date.
    """
    import hashlib
    import json as _json

    canonical = {k: entry.get(k) for k in _CATALOG_HASHED_KEYS if k in entry}
    blob = _json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def config_to_catalog_dict(cfg: "MCPServerConfig") -> dict:
    """Render a local config in the same shape catalogs use, so
    :func:`catalog_entry_hash` produces the same digest on both
    sides. Drops local-only state (enabled / always_load / keep_running /
    idle_minutes / source_*) — they aren't part of the catalog identity.

    Hashes the *storage* form: the digest has to change when a secret
    changes, and it never leaves the process (only the hex digest is
    returned to callers).
    """
    out = cfg.to_storage_dict()
    out.pop("enabled", None)
    out.pop("always_load", None)
    out.pop("keep_running", None)
    out.pop("idle_minutes", None)
    out.pop("projects", None)
    out.pop("source_catalog_url", None)
    out.pop("source_entry_hash", None)
    return out
