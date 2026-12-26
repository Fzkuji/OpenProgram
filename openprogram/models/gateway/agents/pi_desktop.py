"""PI-Desktop (vastsa/pi-desktop, ``net.aiuo.pi-desktop``): a provider row in its ``pi.sqlite``.

After yetone/magpie ``internal/agent/pidesktop.go`` and
``internal/sessions/pidesktop_titles.go`` (``PIDesktopDataIn``,
``PIDesktopAppData``) (MIT License, Copyright (c) yetone). PI-Desktop is an
Electron app on Pi's own library. Its host (host-core, Rust) keeps the
providers its model picker lists in ``pi.sqlite`` in its data folder: one
row of the table ``providers`` each, its models a list in the row's
``config_json``, its key in a file of its own. As v0.23.0's host-core
writes them (``user_version`` 33)::

    providers(id, name, vendor_key 'custom', type/protocol 'openai_compatible',
      api_style 'chat_completions', auth_kind 'api_key_and_base_url',
      base_url <gateway>/v1, enabled 1, secret_ref 'secret:provider:<id>:api_key',
      default_model_id <first>, config_json {"models": [{"id", "alias",
      "contextWindow", "maxTokens", "thinkingLevels", ...}]},
      created_at/updated_at ms, owner_plugin_id NULL)
    secrets_meta(secret_ref, 'provider', <id>, 'api_key', 'file_fallback', ms)
    secrets/<sha256 hex of secret_ref>.bin: base64 of nonce | AES-256-GCM
      ciphertext | tag, under the 32 bytes of secrets/.machine-key

The data folder is ``$PI_DESKTOP_DATA_DIR`` when set (absolute; a relative one
PI-Desktop resolves from where it was started, so it isn't known), else the
data root ``storage-location.json`` in its userData names (Settings ›
Storage moves it there; one PI-Desktop wouldn't start with isn't known
either), else ``~/.pi-desktop``.

The host reads the table on every ``providers.list`` and a row's key when a
turn starts, so a row written beside it is picked up as one PI-Desktop's own
Settings › Providers would have added; but its window lists the providers at
start only, so a running PI-Desktop lists OpenProgram's row once it is
opened again: the row's notice says so, and on macOS its Restart reopens it.
OpenProgram's row is its own, id ``openprogram`` (the host's own ids are
UUIDs, a plugin's ``plugin:…``), on Chat Completions at the gateway's ``/v1``
with PI-Desktop's own key (its requests carry pi-ai's ``pi (…)``
User-Agent, which would read as Pi's), listing the models picked for
PI-Desktop (its Models field, every enabled model unless some are picked).
The row is edited in one immediate transaction that waits on the host's; a
sync keeps the name and on/off the user gave it, every key of its
``config_json`` but ``models`` (headers, limits), and a local proxy's prefix
in front of the gateway's address (:func:`through`); nothing is written when
nothing would change. Disconnecting deletes the row as ``providers.delete``
does: its key's file and ``secrets_meta`` row with it, its cached models by
the table's cascade. A row of that id one of PI-Desktop's plugins declared
is the plugin's, and is never touched.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.language import tr

from ..edit import Explained
from .base import Agent, App, Live, Wiring
from .model_rows import PROVIDER_ID, PROVIDER_NAME, listed, listed_field

#: PI-Desktop's macOS bundle (its electron-builder appId and productName).
APP = App(bundle_id="net.aiuo.pi-desktop", names=("PI-Desktop.app",))
#: The name PI-Desktop keeps OpenProgram's key under (secret_ref_for_provider).
SECRET_REF = f"secret:provider:{PROVIDER_ID}:api_key"
#: The longest model alias PI-Desktop saves (MAX_MODEL_ALIAS_CHARS).
ALIAS_MAX = 60
#: The largest limit PI-Desktop's u32 fields hold.
U32_MAX = (1 << 32) - 1
#: The columns of ``providers`` OpenProgram writes; a database without one of
#: them isn't one OpenProgram knows how to write.
COLUMNS = ("id", "name", "vendor_key", "type", "protocol", "api_style", "auth_kind", "base_url", "enabled",
           "secret_ref", "default_model_id", "config_json", "created_at", "updated_at", "owner_plugin_id")
META_COLUMNS = ("secret_ref", "owner_kind", "owner_id", "kind", "backend", "updated_at")
#: PI-Desktop's main process on each system: the .app's executable, the
#: Windows build's PI-Desktop.exe, the Linux build's pi-desktop; never its
#: helpers or its host-core, which are named apart.
PROCESSES = (r"PI-Desktop\.app/Contents/MacOS/PI-Desktop( |$)", r"(^|[/\\])PI-Desktop\.exe",
             r"^([^ ]*/)?pi-desktop( |$)")
#: Pi's thinking levels, in order (pi-ai's EXTENDED_THINKING_LEVELS).
PI_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")

NO_DB = "PI-Desktop hasn't made its settings yet: open PI-Desktop once, then try again"
NO_DB_ZH = "PI-Desktop 还没有创建设置：请打开一次 PI-Desktop，然后重试"
PLUGIN = f"PI-Desktop's provider \"{PROVIDER_ID}\" belongs to one of its plugins, so OpenProgram leaves it alone"
PLUGIN_ZH = f"PI-Desktop 的服务商“{PROVIDER_ID}”属于它的一个插件，因此 OpenProgram 不作更改"
LAYOUT = "PI-Desktop's settings aren't laid out as OpenProgram knows them, so OpenProgram leaves them alone"
LAYOUT_ZH = "PI-Desktop 的设置结构与 OpenProgram 所知的不同，因此 OpenProgram 不作更改"
NOTICE = ("PI-Desktop reads its providers at start-up — restart PI-Desktop to see OpenProgram's models in its "
          "model picker.")
NOTICE_ZH = "PI-Desktop 在启动时读取服务商；请重启 PI-Desktop，在模型菜单中查看 OpenProgram 的模型。"

#: The system PI-Desktop's folders are looked for on (``darwin``, ``windows``,
#: ``linux``); ``None`` is this one. Tests stand in another.
OS: Optional[str] = None


class Unknown(Explained):
    """PI-Desktop's data folder can't be told, or its settings can't be read."""


def _os() -> str:
    if OS:
        return OS
    if sys.platform == "darwin":
        return "darwin"
    return "windows" if sys.platform == "win32" else "linux"


def _env_abs(name: str) -> str:
    value = (os.environ.get(name) or "").strip()
    return value if value and os.path.isabs(value) else ""


def app_data(goos: str, user: Path) -> Path:
    """Electron's appData folder on ``goos``, the one PI-Desktop's userData is in."""
    if goos == "darwin":
        return user / "Library" / "Application Support"
    if goos == "windows":
        return Path(_env_abs("APPDATA") or user / "AppData" / "Roaming")
    return Path(_env_abs("XDG_CONFIG_HOME") or user / ".config")


def _absolute(goos: str, path: str) -> bool:
    """``path`` is absolute on ``goos``, as Node's isAbsolute there has it."""
    if goos == "windows":
        return (len(path) >= 3 and path[1] == ":" and path[2] in "\\/") or path.startswith(("\\\\", "//"))
    return path.startswith("/")


def data_dir() -> Path:
    """PI-Desktop's data folder on this system; :class:`Unknown` when it can't be told."""
    env = (os.environ.get("PI_DESKTOP_DATA_DIR") or "").strip()
    if env:
        if not os.path.isabs(env):
            raise Unknown(f"PI_DESKTOP_DATA_DIR is a relative folder ({env}), which PI-Desktop resolves "
                          "from where it was started",
                          zh=f"PI_DESKTOP_DATA_DIR 是相对文件夹（{env}），PI-Desktop 从启动它的位置解析它")
        return Path(os.path.normpath(env))
    goos, user = _os(), Path.home()
    default = user / ".pi-desktop"
    location = app_data(goos, user) / "PI-Desktop" / "storage-location.json"
    try:
        text = location.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except OSError as exc:
        raise Unknown(str(exc)) from exc
    try:
        pref = json.loads(text)
    except ValueError:
        pref = None
    roots = pref.get("roots") if isinstance(pref, dict) else None
    data = roots.get("data") if isinstance(roots, dict) else None
    if not isinstance(pref, dict) or pref.get("version") != 1 or not isinstance(data, str) or not _absolute(goos, data):
        raise Unknown(f"{location} isn't a storage location PI-Desktop reads", zh=f"{location} 不是 PI-Desktop 可以读取的存储位置")
    return Path(data)


def _dir_or_default() -> Path:
    try:
        return data_dir()
    except Unknown:
        return Path.home() / ".pi-desktop"


def db_path() -> Path:
    return _dir_or_default() / "pi.sqlite"


# The models

def supported(entry: dict[str, Any]) -> list[str]:
    """The thinking levels Pi offers for a model entry of its ``models.json``
    (magpie ``piSupported``): off alone for one that doesn't reason; else
    each of its levels its map doesn't hide, xhigh and max only when named."""
    if not entry.get("reasoning"):
        return ["off"]
    levels = entry.get("thinkingLevelMap") if isinstance(entry.get("thinkingLevelMap"), dict) else {}
    out = []
    for level in PI_LEVELS:
        if level in levels:
            if levels[level] is None:
                continue
        elif level in ("xhigh", "max"):
            continue
        out.append(level)
    return out


def u32(n: Any) -> int:
    """``n`` as PI-Desktop's u32 limits take it: 0 (its default) for none."""
    value = int(n) if isinstance(n, (int, float)) else 0
    return 0 if value <= 0 else min(value, U32_MAX)


def alias(text: str) -> str:
    """``text`` cut to the characters PI-Desktop keeps in an alias."""
    text = text.strip()
    return text if len(text) <= ALIAS_MAX else text[:ALIAS_MAX].strip()


def models_for(at: Wiring) -> list[dict[str, Any]]:
    """OpenProgram's models as PI-Desktop's ModelBinding serializes them, each
    once: windows, output limits, thinking levels (Pi's names, as Pi is
    offered them, at medium by default where the model has it) and image input."""
    from .pi_like import max_tokens, model_entry
    out, seen = [], set()
    for row in listed(at.values, at.models):
        model_id = str(row.get("id") or "")
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        levels = supported(model_entry(row, at, native=False, on="openai-completions"))
        entry: dict[str, Any] = {"id": model_id}
        label = str(row.get("name") or "")
        if label and label != model_id:
            entry["alias"] = alias(label)
        entry["contextWindow"] = u32(row.get("context_window"))
        entry["maxTokens"] = u32(max_tokens(row))
        entry["thinkingLevels"] = levels
        entry["defaultThinkingLevel"] = "medium" if "medium" in levels else levels[0]
        if row.get("vision"):
            entry["supportsImages"] = True
        out.append(entry)
    return out


# The key

def secret_path(folder: Path, ref: str) -> Path:
    """The file PI-Desktop keeps the secret ``ref`` in."""
    return folder / "secrets" / (hashlib.sha256(ref.encode("utf-8")).hexdigest() + ".bin")


def _gcm(key: bytes) -> Any:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(key)


def read_secret(folder: Path, key: bytes, ref: str) -> str:
    """The secret ``ref`` under PI-Desktop's machine key, ``""`` with no file."""
    from cryptography.exceptions import InvalidTag
    try:
        raw = secret_path(folder, ref).read_bytes()
    except FileNotFoundError:
        return ""
    try:
        blob = base64.b64decode(raw.strip(), validate=True)
    except ValueError:
        blob = b""
    if len(blob) < 13:
        raise Unknown(f"PI-Desktop's key for {PROVIDER_NAME} isn't one it reads", zh=f"PI-Desktop 无法读取它保存的 {PROVIDER_NAME} 密钥")
    try:
        return _gcm(key).decrypt(blob[:12], blob[12:], None).decode("utf-8")
    except (InvalidTag, UnicodeDecodeError) as exc:
        raise Unknown(f"PI-Desktop's key for {PROVIDER_NAME} isn't one it reads",
                      zh=f"PI-Desktop 无法读取它保存的 {PROVIDER_NAME} 密钥") from exc


def put_key(folder: Path, key: bytes, value: str) -> bool:
    """Write the key of OpenProgram's row as PI-Desktop's SecretStore.set does,
    through a temp file renamed over the old one; whether it changed. One that
    decrypts to it already is left alone; one that doesn't decrypt is written
    over: it is OpenProgram's row's."""
    try:
        if read_secret(folder, key, SECRET_REF) == value:
            return False
    except Unknown:
        pass
    from openprogram.host._platform.filesystem import replace_file
    nonce = os.urandom(12)
    blob = nonce + _gcm(key).encrypt(nonce, value.encode("utf-8"), None)
    path = secret_path(folder, SECRET_REF)
    fd, tmp = tempfile.mkstemp(prefix=".openprogram-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(base64.b64encode(blob))
            handle.flush()
            os.fsync(handle.fileno())
        replace_file(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return True


# The database

class _Tx:
    """An edit of PI-Desktop's database, with its data folder and machine key."""

    def __init__(self, conn: sqlite3.Connection, folder: Path, key: bytes):
        self.conn, self.folder, self.key = conn, folder, key


Row = dict[str, Any]
Edit = Callable[[_Tx, Optional[Row], Optional[str]], None]


def _schema(conn: sqlite3.Connection) -> None:
    columns = {row[0] for row in conn.execute("SELECT name FROM pragma_table_info('providers')")}
    meta = conn.execute("SELECT count(*) FROM pragma_table_info('secrets_meta') WHERE name IN (?, ?, ?, ?, ?, ?)",
                        META_COLUMNS).fetchone()[0]
    if not all(column in columns for column in COLUMNS) or meta != len(META_COLUMNS):
        raise Unknown(LAYOUT, zh=LAYOUT_ZH)


def edit(folder: Path, change: Edit) -> None:
    """Run ``change`` on PI-Desktop's database in ``folder``, in one immediate
    transaction that waits on the host's own writes. A database or key that
    isn't there yet, or one without the columns OpenProgram writes, is left alone."""
    path = folder / "pi.sqlite"
    if not path.exists():
        raise Unknown(NO_DB, zh=NO_DB_ZH)
    try:
        key = (folder / "secrets" / ".machine-key").read_bytes()
    except FileNotFoundError as exc:
        raise Unknown(NO_DB, zh=NO_DB_ZH) from exc
    except OSError as exc:
        raise Unknown(f"PI-Desktop's key: {exc}", zh=f"PI-Desktop 的密钥：{exc}") from exc
    if len(key) != 32:
        raise Unknown("PI-Desktop's key isn't one it reads, so OpenProgram leaves its settings alone",
                      zh="PI-Desktop 无法读取自己的密钥，因此 OpenProgram 不更改它的设置")
    try:
        conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
    except sqlite3.Error as exc:
        raise Unknown(f"PI-Desktop's settings: {exc}", zh=f"PI-Desktop 的设置：{exc}") from exc
    try:
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        _schema(conn)
        conn.execute("BEGIN IMMEDIATE")
        try:
            found = conn.execute(
                "SELECT base_url, secret_ref, default_model_id, api_style, auth_kind, config_json, owner_plugin_id "
                "FROM providers WHERE id = ?", (PROVIDER_ID,)).fetchone()
            cur = None if found is None else dict(zip(
                ("base_url", "secret_ref", "default_model_id", "api_style", "auth_kind", "config_json"), found[:6]))
            change(_Tx(conn, folder, key), cur, None if found is None else found[6])
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    except sqlite3.Error as exc:
        raise Unknown(f"PI-Desktop's settings: {exc}", zh=f"PI-Desktop 的设置：{exc}") from exc
    finally:
        conn.close()


def prefix_of(value: Any, base: str) -> str:
    """The prefix the address ``value`` reaches ``base``, the gateway's ``/v1``,
    behind: a local proxy's route on loopback before it, or billion-context's
    lane before the gateway where it was before its port moved; ``""`` when
    ``value`` is the gateway itself or anywhere else (magpie ``piDesktopPrefix``)."""
    from .reach import bili_to_gateway, loopback_with_path
    text = str(value or "").strip().rstrip("/")
    if text.endswith(base):
        head = text[:-len(base)]
        if head and loopback_with_path(head.rstrip("/")):
            return head
    return bili_to_gateway(text)


def wire(base_url: str, key: str, models: list[dict[str, Any]], keep_prefix: bool = True) -> Edit:
    """The edit that puts OpenProgram's row in: a new one, or the one there with
    the gateway's address, key and models over it, its name, on/off and the
    rest of its ``config_json`` kept. Nothing is written when nothing would change."""

    def change(tx: _Tx, cur: Optional[Row], owner: Optional[str]) -> None:
        if owner is not None:
            raise Unknown(PLUGIN, zh=PLUGIN_ZH)
        url = base_url
        if cur is not None and keep_prefix:
            url = prefix_of(cur["base_url"], base_url) + base_url
        first = models[0]["id"] if models else None
        config = json.dumps({"models": models}, ensure_ascii=False, separators=(",", ":"))
        if cur is not None:
            try:
                had = json.loads(cur["config_json"] or "")
            except ValueError:
                had = None
            if not isinstance(had, dict):
                raise Unknown(f"PI-Desktop's settings for {PROVIDER_NAME} aren't JSON it reads, "
                              "so OpenProgram leaves them alone",
                              zh=f"PI-Desktop 中 {PROVIDER_NAME} 的设置不是它可以读取的 JSON，因此 OpenProgram 不作更改")
            if had.get("models") == models:
                config = cur["config_json"]
            else:
                had["models"] = models
                config = json.dumps(had, ensure_ascii=False, separators=(",", ":"))
        changed_key = put_key(tx.folder, tx.key, key)
        now = int(time.time() * 1000)
        if cur is None:
            tx.conn.execute(
                "INSERT INTO providers (id, name, vendor_key, type, protocol, enabled, base_url, auth_kind, secret_ref, "
                "api_style, default_model_id, config_json, created_at, updated_at) VALUES (?, ?, 'custom', "
                "'openai_compatible', 'openai_compatible', 1, ?, 'api_key_and_base_url', ?, 'chat_completions', ?, ?, ?, ?)",
                (PROVIDER_ID, PROVIDER_NAME, url, SECRET_REF, first, config, now, now))
        elif (changed_key or cur["base_url"] != url or cur["secret_ref"] != SECRET_REF
              or cur["default_model_id"] != first or cur["api_style"] != "chat_completions"
              or cur["auth_kind"] != "api_key_and_base_url" or config != cur["config_json"]):
            tx.conn.execute(
                "UPDATE providers SET base_url = ?, auth_kind = 'api_key_and_base_url', secret_ref = ?, "
                "api_style = 'chat_completions', default_model_id = ?, config_json = ?, updated_at = ? WHERE id = ?",
                (url, SECRET_REF, first, config, now, PROVIDER_ID))
        if changed_key or cur is None:
            tx.conn.execute(
                "INSERT INTO secrets_meta (secret_ref, owner_kind, owner_id, kind, backend, updated_at) "
                "VALUES (?, 'provider', ?, 'api_key', 'file_fallback', ?) "
                "ON CONFLICT(secret_ref) DO UPDATE SET updated_at = excluded.updated_at, backend = excluded.backend",
                (SECRET_REF, PROVIDER_ID, now))
    return change


def unwire(tx: _Tx, cur: Optional[Row], owner: Optional[str]) -> None:
    """The edit that takes OpenProgram's row out, as ``providers.delete`` does:
    its key's file and its ``secrets_meta`` row with it."""
    if cur is None:
        return
    if owner is not None:
        raise Unknown(PLUGIN, zh=PLUGIN_ZH)
    tx.conn.execute("DELETE FROM secrets_meta WHERE secret_ref = ?", (SECRET_REF,))
    tx.conn.execute("DELETE FROM providers WHERE id = ?", (PROVIDER_ID,))
    try:
        secret_path(tx.folder, SECRET_REF).unlink()
    except FileNotFoundError:
        pass


def _read(folder: Path, sql: str) -> Optional[tuple]:
    """A row of OpenProgram's in PI-Desktop's database, read without writing a
    byte beside it; ``None`` with none, or none to be read."""
    from ..edit.text import open_untouched
    path = folder / "pi.sqlite"
    if not path.is_file():
        return None
    try:
        with open_untouched(path) as conn:
            return conn.execute(sql, (PROVIDER_ID,)).fetchone()
    except sqlite3.Error:
        return None


def wired(folder: Path) -> bool:
    """PI-Desktop's database in ``folder`` has OpenProgram's row (a plugin's isn't)."""
    found = _read(folder, "SELECT owner_plugin_id FROM providers WHERE id = ?")
    return found is not None and found[0] is None


def part(folder: Path) -> str:
    """What of OpenProgram's row a running PI-Desktop holds since it started
    (its model picker's list): the row's address, default model and models;
    ``""`` with no row, or none to be read. What PI-Desktop itself changes
    (its name, on/off) is left out, so only OpenProgram's change asks for a
    restart."""
    found = _read(folder, "SELECT base_url, default_model_id, coalesce(config_json, '') FROM providers "
                          "WHERE id = ? AND owner_plugin_id IS NULL")
    if found is None:
        return ""
    try:
        models = json.loads(found[2]).get("models")
    except (ValueError, AttributeError):
        models = None
    text = json.dumps([found[0], found[1], models], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def url_of(folder: Optional[Path] = None) -> str:
    """The ``base_url`` of OpenProgram's row, ``""`` without one (magpie ``PIDesktopURL``)."""
    found = _read(folder or _dir_or_default(),
                  "SELECT base_url FROM providers WHERE id = ? AND owner_plugin_id IS NULL")
    return str(found[0] or "") if found is not None else ""


# The agent

def _error(exc: Exception) -> Exception:
    from .engine import AgentConfigError
    return AgentConfigError(str(exc))


def _write(at: Wiring, keep_prefix: bool = True, base_url: str = "") -> dict[str, Any]:
    try:
        folder = data_dir()
        edit(folder, wire(base_url or at.base("openai-chat"), at.key, models_for(at), keep_prefix))
    except Unknown as exc:
        raise _error(exc) from exc
    return {"part": part(folder)}


def _connect(at: Wiring, kept: dict[str, Any]) -> dict[str, Any]:
    return _write(at)


def _sync(at: Wiring, kept: dict[str, Any]) -> dict[str, Any]:
    try:
        folder = data_dir()
    except Unknown:
        return kept
    if not wired(folder):
        return kept
    return _write(at)


def _disconnect(kept: dict[str, Any]) -> None:
    try:
        edit(data_dir(), unwire)
    except Unknown as exc:
        raise _error(exc) from exc


def _check(at: Wiring, kept: dict[str, Any]) -> list[str]:
    try:
        folder = data_dir()
    except Unknown as exc:
        raise _error(exc) from exc
    return [] if wired(folder) else [f"providers.{PROVIDER_ID}"]


def through(prefix: str) -> None:
    """Point OpenProgram's row at the gateway through ``prefix``, the address a
    local proxy takes the gateway's after (billion-context's
    ``http://127.0.0.1:8787/bili/``), ``""`` for the gateway itself (magpie
    ``PIDesktopThrough``). PI-Desktop must be connected already; a sync keeps
    the prefix."""
    from .. import stash
    from .engine import AgentConfigError, wiring
    try:
        folder = data_dir()
    except Unknown as exc:
        raise _error(exc) from exc
    if not wired(folder):
        raise AgentConfigError("PI-Desktop isn't on OpenProgram", zh="PI-Desktop 没有使用 OpenProgram")
    record = stash.entry("pi_desktop") or {}
    at = wiring(agent(), dict(record.get("values") or {}))
    kept = _write(at, keep_prefix=False, base_url=prefix + at.base("openai-chat"))
    if record:
        stash.update("pi_desktop", live=kept)


def _detect() -> bool:
    try:
        folder = data_dir()
    except Unknown:
        folder = None
    from .desktop_apps import installed
    return (folder is not None and folder.is_dir()) or installed(APP)


def _notice() -> str:
    from .running import any_running
    try:
        on = wired(data_dir())
    except Unknown:
        on = False
    return tr(NOTICE, NOTICE_ZH) if on and any_running(*PROCESSES) else ""


def agent() -> Agent:
    return Agent(
        id="pi_desktop", name="PI-Desktop", icon="pi-desktop", aliases=("pi-desktop", "pidesktop"), kind="app",
        protocol="openai-chat", dir=_dir_or_default, path=db_path, fields=[listed_field()],
        # pi-ai says "pi (…)"; a User-Agent of its own given in the row's
        # headers ("pi-desktop/0.1.0") names it apart from Pi
        ua=("pi-desktop",), app=APP, detect=_detect, detect_only=True, wire=lambda at: [], notice=_notice,
        live=Live(connect=_connect, disconnect=_disconnect, sync=_sync, check=_check),
    )
