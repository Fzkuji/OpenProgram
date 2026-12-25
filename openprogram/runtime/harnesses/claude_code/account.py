"""Whether Claude Code has a sign-in of its own, as Claude Code itself says.

Claude Code says how it is signed in in the ``account`` of its ``initialize``
answer (``subscriptionType`` and ``email`` of a claude.ai login,
``tokenSource``, ``apiKeySource``, ``apiProvider``). That answer is the only
source here: the credential itself, which Claude Code keeps in macOS' keychain
or in a file, is never looked for. An answer costs one process, so one is kept
for each config folder (``CLAUDE_CONFIG_DIR``; another folder is another
account) and asked for again only when it can have changed:

* the :func:`mark` of the folder's own files differs from the one the answer
  was read under. Claude Code writes the account of a login into its
  ``.claude.json`` and removes it on a logout, so a sign-in made in a terminal
  is seen at the next status request or turn;
* a sign-in started from OpenProgram ended, a turn failed for authentication,
  or a refresh was asked for;
* it said there is no sign-in, a Model Services key is about to be handed over
  on its word, and it is older than :data:`NONE_SECONDS`.

The key goes to Claude Code only on an answer that it has no sign-in of its
own. A Claude Code that gives none now (it did not start, or took too long)
leaves its last answer standing while its files say the same; with no answer
yet, nothing is handed over: the turn fails for authentication at worst, which
asks again. The folder a turn runs in can sign Claude Code in as well, in its
own ``.claude`` settings (:func:`_project_signs_in`): no key goes there either.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

_log = logging.getLogger(__name__)

#: How long "no sign-in of its own" is good for handing Claude Code a key.
NONE_SECONDS = 300.0
#: How soon a Claude Code that did not answer is asked again.
RETRY_SECONDS = 15.0
#: What signs Claude Code in from the environment, and from its settings, other than a login.
_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN")
_SETTINGS = ("apiKeyHelper", "forceLoginMethod", "forceLoginOrgUUID", "awsAuthRefresh", "awsCredentialExport")


@dataclass(frozen=True)
class Reading:
    """One answer: ``own`` is None when Claude Code never gave one, and its last
    word when it did not answer this time (``silent``)."""

    own: Optional[bool]
    mark: str
    at: float
    silent: bool = False


_readings: dict[str, Reading] = {}
_lock = threading.Lock()
_asking: dict[str, threading.Lock] = {}


def _folder(config_dir: Optional[str]) -> str:
    """The key of ``config_dir``: ``""`` for the folder a plain ``claude`` uses."""
    return os.path.realpath(config_dir) if config_dir else ""


def _files(config_dir: Optional[str]) -> tuple[Path, Path]:
    """The folder's ``.claude.json``, which is beside ``~/.claude`` for the usual one, and the folder."""
    chosen = config_dir or os.environ.get("CLAUDE_CONFIG_DIR")
    if chosen:
        return Path(chosen) / ".claude.json", Path(chosen)
    return Path.home() / ".claude.json", Path.home() / ".claude"


def folder() -> Path:
    """The usual config folder."""
    return _files(None)[1]


_parsed: dict[tuple[str, Any], tuple[tuple[int, int], Any]] = {}


def _json(path: Path, take) -> Any:
    """``take`` of the JSON object in ``path``, read again only when the file changed; None for none.
    One caught while it is being written keeps what it said before."""
    known = _parsed.get((str(path), take))
    try:
        st = path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
        if known is not None and known[0] == stamp:
            return known[1]
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError:
        return None
    except ValueError:
        return known[1] if known is not None else None
    value = take(doc) if isinstance(doc, dict) else None
    _parsed[(str(path), take)] = (stamp, value)
    return value


def _login(doc: dict) -> Optional[list]:
    account = doc.get("oauthAccount")
    if not isinstance(account, dict):
        account = {}
    said = [str(account.get(name) or "") for name in ("accountUuid", "organizationUuid", "emailAddress")]
    key = doc.get("primaryApiKey")
    return [*said, _digest(key) if key else ""] if any(said) or key else None


def _chosen(doc: dict) -> list:
    env = doc.get("env") if isinstance(doc.get("env"), dict) else {}
    # Only the digest is kept: a value can be a key.
    return [_digest([doc.get(name) for name in _SETTINGS]), _digest(sorted(env.items(), key=str))]


def _signs_in(doc: dict) -> bool:
    env = doc.get("env") if isinstance(doc.get("env"), dict) else {}
    return bool(doc.get("apiKeyHelper")) or any(env.get(name) for name in _ENV)


def _project_signs_in(cwd: Optional[str]) -> bool:
    """Whether the settings of the folder a turn runs in name a key or token. The answer kept is
    of no project, and a key handed over would go before the one these name."""
    return cwd is not None and any(_json(Path(cwd) / ".claude" / name, _signs_in)
                                   for name in ("settings.json", "settings.local.json"))


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def mark(config_dir: Optional[str] = None) -> str:
    """What the folder's files say of how Claude Code signs in, as a digest. It decides nothing:
    another one means that an answer read before may no longer hold."""
    state, folder = _files(config_dir)
    return _digest([_json(state, _login), _json(folder / "settings.json", _chosen),
                    (folder / ".credentials.json").exists()])


def says_own(answer: dict, config_dir: Optional[str] = None) -> bool:
    """Whether the ``initialize`` answer reports a sign-in of Claude Code's own: a login, an API
    key or token it was given, or a cloud provider. A claude.ai login has no ``tokenSource``,
    only its subscription and account. A Claude Code too old to report an account is taken at
    the word of its ``.claude.json``."""
    account = answer.get("account")
    if not isinstance(account, dict):
        return _json(_files(config_dir)[0], _login) is not None
    return (any(account.get(name) for name in ("subscriptionType", "email", "organization"))
            or any(str(account.get(name) or "none") != "none" for name in ("tokenSource", "apiKeySource"))
            or str(account.get("apiProvider") or "firstParty") != "firstParty")


def keep(config_dir: Optional[str], answer: Optional[dict], marked: str) -> Reading:
    """Keep an ``initialize`` answer read while the folder's files had ``marked``, taken before
    Claude Code was started; None for one that did not come, which leaves the last one standing."""
    said = None if answer is None else says_own(answer, config_dir)
    with _lock:
        last = _readings.get(_folder(config_dir))
        if answer is None and last is not None and last.mark == marked:
            said = last.own
        reading = Reading(said, marked, time.monotonic(), silent=answer is None)
        _readings[_folder(config_dir)] = reading
    return reading


def kept(config_dir: Optional[str] = None) -> Optional[Reading]:
    """The answer kept for the folder, None when there is none or its files changed since."""
    with _lock:
        reading = _readings.get(_folder(config_dir))
    return reading if reading is not None and reading.mark == mark(config_dir) else None


def restore(own: bool, marked: str) -> None:
    """Take up the usual folder's answer of the Worker before this one, unless one was read
    since. It is as old as an answer can be: "no sign-in" hands over no key before Claude
    Code is asked again."""
    with _lock:
        _readings.setdefault("", Reading(own, marked, float("-inf")))


def expire(config_dir: Optional[str] = None) -> None:
    """Drop the folder's answer: whoever needs one next asks again."""
    with _lock:
        _readings.pop(_folder(config_dir), None)


def forget() -> None:
    with _lock:
        _readings.clear()


def _ask(config_dir: Optional[str]) -> Reading:
    """Ask Claude Code on the folder: one process."""
    from openprogram.runtime.harnesses.claude_code import client
    marked = mark(config_dir)
    binary = client.binary_path()
    answer = None
    if binary is not None:
        try:
            answer = client.read_listing(binary, config_dir)
        except (client.ClaudeError, OSError) as exc:
            _log.info("Claude Code did not say how it is signed in: %s", exc)
    return keep(config_dir, answer, marked)


def read(config_dir: Optional[str] = None) -> Reading:
    """The folder's answer, asked for now; callers at once share one. The usual folder's comes
    with the listing the Harness menu shows, so one process serves both."""
    folder = _folder(config_dir)
    asked = time.monotonic()
    with _lock:
        asking = _asking.setdefault(folder, threading.Lock())
    with asking:
        reading = kept(config_dir)
        if reading is not None and reading.at >= asked:
            return reading  # another caller asked while this one waited
        if not folder:
            from openprogram.runtime.harnesses.models import read_listing_again
            read_listing_again("claude-code")
            reading = kept(config_dir)
            if reading is not None and reading.at >= asked:
                return reading
        return _ask(config_dir)


def _holds(reading: Optional[Reading]) -> bool:
    if reading is None:
        return False
    age = time.monotonic() - reading.at
    return reading.own is True or age < (RETRY_SECONDS if reading.silent else NONE_SECONDS)


def own(config_dir: Optional[str] = None) -> Optional[bool]:
    """Whether Claude Code run on the folder has a sign-in of its own; None when it isn't known."""
    reading = kept(config_dir)
    if not _holds(reading):
        reading = read(config_dir)
    return reading.own


def key_env(config_dir: Optional[str] = None, cwd: Optional[str] = None) -> Optional[dict[str, str]]:
    """``ANTHROPIC_API_KEY`` from Model Services when Claude Code, run on the config folder in
    ``cwd``, has no sign-in of its own, else None: its own sign-in is left in charge."""
    from openprogram.runtime.harnesses.claude_code import client
    key = client.settings_key()  # with none to hand over nothing has to be asked
    if not key or _project_signs_in(cwd) or own(config_dir) is not False:
        return None
    return {"ANTHROPIC_API_KEY": key}


def key_env_there(machine: Any, cwd: str) -> Optional[dict[str, str]]:
    """:func:`key_env` for the Claude Code of a WSL distribution, which is this computer; None for
    one on an SSH host, where no key of this computer goes."""
    from openprogram.runtime.harnesses.claude_code import client
    if machine.method != "wsl" or not (key := client.settings_key()):
        return None
    from openprogram.runtime.harnesses.models import read_harness
    if read_harness("claude-code", machine=machine).get("ownSignIn") is not False:
        return None
    from openprogram.host.machines.remote import RemoteFS
    fs = RemoteFS(machine)
    for name in ("settings.json", "settings.local.json"):
        try:
            doc = json.loads(fs.read_bytes(f"{cwd.rstrip('/')}/.claude/{name}"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and _signs_in(doc):
            return None
    return {"ANTHROPIC_API_KEY": key}


def read_again_there(machine: Any) -> None:
    """:func:`read_again` for the Claude Code of another machine."""
    from openprogram.runtime.harnesses.models import read_harness
    threading.Thread(target=read_harness, args=("claude-code",), kwargs={"refresh": True, "machine": machine},
                     daemon=True, name="claude-code-account").start()


def read_again(config_dir: Optional[str] = None) -> None:
    """Ask again in the background; a turn that begins meanwhile waits for that answer."""
    expire(config_dir)
    threading.Thread(target=read, args=(config_dir,), daemon=True, name="claude-code-account").start()
