"""The user's own browsers, with the browser family's actions.

``computer_use(type="browser", app=...)`` reaches the user's browser with
their tabs and sign-ins. Every Chromium browser of the catalog
(``catalog.py``: Chrome and Edge with their channels, Brave, Vivaldi, Opera,
Arc, Chromium) is reached here through Playwright MCP in extension mode: the
server opens a relay and the Playwright Extension in that browser connects
to it, so the user's real tabs are driven with their sign-ins. Safari
(``safari.py``) and Firefox (``firefox.py``) have no such extension; they are
driven through the page-script layer (``script_page.py``). :func:`connect`
gives the one connection of a conversation to any of them; each answers the
same ``tabs``, ``select`` and ``run``. The actions are the browser family's
(``get_state``, ``click``, ``type_text``, ...), the same as in OpenProgram's
own browser.

Each action is translated here into Playwright MCP's tools, from the same
arguments the built-in browser's tab driver reads. An element is named as
there: by its ref (``element``), or by ``role`` and ``name``, which reach
Playwright MCP as the locator ``getByRole(role, { name, exact: true })``;
its ``target`` takes a ref or a locator.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from typing import Any, Mapping

from openprogram.models.providers.shared.image_scaling import scaled_png, sides

from . import catalog
from . import page_actions as pa

_log = logging.getLogger(__name__)

# The Chromium browsers, by name, with the Playwright channel of each ("" for one found by its executable).
BROWSERS = {browser.name: browser.channel for browser in catalog.BROWSERS if browser.engine == "chromium"}
NAMES = {browser.name: browser.label for browser in catalog.BROWSERS}
EXTENSION_ID = "mmlmfjhmonkocbjadbfplnigmagldckm"
# Edge, Brave, Vivaldi, Opera and Arc install it from the Chrome Web Store as well.
STORE_URL = f"https://chromewebstore.google.com/detail/playwright-extension/{EXTENSION_ID}"
# Connecting waits for the user to pick a tab in the extension.
_TIMEOUT = 120.0
# Pinned to an exact version, so a cached copy is already the right one. Without --prefer-offline
# npx revalidates the manifest against the registry on every launch; on a slow or broken network
# that alone outlasts the start timeout and the browser never connects.
_PLAYWRIGHT_MCP = ("npx", "--prefer-offline", "-y", "@playwright/mcp@0.0.79")

# The longest a step may hold a button or rest the pointer.
_ROLE = re.compile(r"[a-z]+")
# What Playwright MCP answers while a file chooser it opened waits for an answer.
_CHOOSER_LEFT_OPEN = "[File chooser]: can be handled by browser_file_upload"

_lock = threading.Lock()
_clients: dict[tuple[str, str], Any] = {}

def label(browser: str) -> str:
    """What people call ``browser``: "Google Chrome", "Brave", "Safari"."""
    return catalog.get(browser).label


def engine(browser: str) -> str:
    """How ``browser`` is reached: ``chromium``, ``safari`` or ``firefox``."""
    return catalog.get(browser).engine


def bundles(browser: str) -> tuple[str, ...]:
    return catalog.get(browser).bundles


def programs(browser: str) -> tuple[str, ...]:
    return catalog.get(browser).programs


def _data_dir(browser: str) -> Path | None:
    return catalog.data_dir(browser)


def _has_extension(browser: str) -> bool:
    """Whether any profile of ``browser`` holds the Playwright Extension folder on disk."""
    root = _data_dir(browser)
    if root is None:
        return False
    return any((profile / "Extensions" / EXTENSION_ID).is_dir() for profile in catalog.profiles(root))


def installed(browser: str) -> bool:
    """Whether ``browser`` can be reached from here: for a Chromium browser, the Playwright Extension is
    installed in one of its profiles (and its executable is found where no channel finds it); Safari on
    macOS and Firefox where their program is.

    A store install unpacks into ``<profile>/Extensions/<id>``, which is what
    Playwright MCP looks for too. Only files are read; the browser is not touched.
    """
    kind = engine(browser)
    if kind == "safari":
        from . import safari
        return safari.installed()
    if kind == "firefox":
        from . import firefox
        return firefox.installed()
    if not _has_extension(browser):
        return False
    return bool(BROWSERS[browser]) or bool(catalog.executable(browser))


def installed_browsers() -> tuple[str, ...]:
    """The user's browsers this module can reach, in the catalog's order."""
    return tuple(browser for browser in catalog.NAMES if installed(browser))


def status() -> list[dict[str, Any]]:
    """The user's browsers found on this computer, and whether each can be reached from here.

    One row per browser that is there: ``ready`` is :func:`installed`; a
    Chromium browser that is not ready lacks the Playwright Extension, and its
    row carries the store page to get it from. A Chromium browser is there
    when its program is: a profile folder outlives the browser it belonged to.
    Only files are read; no browser is started.
    """
    rows: list[dict[str, Any]] = []
    for browser in catalog.BROWSERS:
        chromium = browser.engine == "chromium"
        present = bool(catalog.executable(browser.name)) if chromium else installed(browser.name)
        if not present:
            continue
        ready = installed(browser.name)
        rows.append({"name": browser.name, "label": browser.label, "engine": browser.engine, "ready": ready,
                     "store_url": STORE_URL if chromium and not ready else ""})
    return rows


def connect(session: str, browser: str):
    """The conversation's connection to ``browser``, whatever its engine: ``tabs``, ``select`` and ``run``.
    Reaching it sends nothing to a page."""
    kind = engine(browser)
    if kind == "safari":
        from . import safari
        return safari.SafariBrowser(session, browser)
    if kind == "firefox":
        from . import firefox
        return firefox.FirefoxBrowser(session, browser)
    return ExtensionBrowser(session, browser)


def token() -> str:
    try:
        from openprogram.state.user.config import read_config
        value = (read_config().get("computer_use") or {}).get("chrome_extension_token")
    except Exception:
        return ""
    return str(value or "").strip()


def _scrub_token(text: str) -> str:
    """Remove any configured extension token before text reaches an error message, log or metric."""
    if not text:
        return ""
    cleaned = str(text)
    secret = token()
    if secret:
        cleaned = cleaned.replace(secret, "[redacted]")
    return re.sub(r"(PLAYWRIGHT_MCP_EXTENSION_TOKEN\s*[=:]\s*)(\S+)", r"\1[redacted]", cleaned)


@dataclass(frozen=True)
class Stage:
    """Where connecting to a Chromium browser stopped, and what the user does next."""
    stage: str
    message: str
    missing: str = ""


class _ServerError(RuntimeError):
    """Playwright MCP reported an error before connecting."""

    def __init__(self, server_error: str) -> None:
        self.server_error = server_error
        super().__init__(_scrub_token(server_error) or "Playwright MCP did not start")


def diagnose(browser: str, *, server_error: str = "", error: BaseException | str | None = None,
             client: Any = None) -> Stage:
    """Check what reaching ``browser`` needs, in order, stopping at the first unmet stage.

    Stages: ``node`` -> ``browser`` -> ``extension`` -> ``server`` -> ``confirm`` -> ``connect``.
    Never includes the extension token in its output.
    """
    if browser not in BROWSERS:
        raise ValueError(f"browser is one of {', '.join(BROWSERS)}, not {browser!r}")
    name = NAMES[browser]
    if shutil.which(_PLAYWRIGHT_MCP[0]) is None:
        return Stage(
            "node",
            f"this computer has no Node.js, which reaching your {name} needs",
            missing="Install Node.js (https://nodejs.org), which brings npx, then call again.",
        )
    if not catalog.executable(browser):
        return Stage(
            "browser",
            f"{name} is not installed where OpenProgram looks for it",
            missing=f"Install {name} in its usual place, then call again.",
        )
    if not _has_extension(browser):
        return Stage(
            "extension",
            f"the Playwright Extension is not installed in your {name} ({STORE_URL})",
            missing=f"Install the Playwright Extension in {name}, then call again.",
        )
    raw_server = str(server_error or "").strip()
    if not raw_server and isinstance(error, _ServerError):
        raw_server = str(error.server_error or "").strip()
    if not raw_server and client is not None:
        raw_server = str(
            getattr(client, "error", "")
            or getattr(getattr(client, "_client", None), "error", "")
            or ""
        ).strip()
    if raw_server:
        detail = _scrub_token(raw_server)
        return Stage("server", f"your {name} did not connect: Playwright MCP failed to start ({detail})")
    detail = _scrub_token(str(error)).strip() if error is not None else ""
    suffix = f" ({detail})" if detail else ""
    if not token():
        return Stage(
            "confirm",
            f"your {name} did not connect{suffix}. Approve the connection in {name} and share a tab with "
            "the Playwright Extension, or set a token in Settings > Browser",
        )
    return Stage(
        "connect",
        f"your {name} did not connect{suffix}. Restart {name} and try again, and check that the "
        "Playwright Extension is enabled",
    )


def _command(browser: str) -> list[str]:
    """Playwright MCP in extension mode for ``browser``: by its channel, or by its executable."""
    output = Path(tempfile.gettempdir()) / "openprogram-extension-browser"
    channel = BROWSERS[browser]
    where = (["--browser", channel] if channel else
             ["--browser", "chrome", "--executable-path", catalog.executable(browser)])
    return [*_PLAYWRIGHT_MCP, "--extension", *where, "--caps", "vision", "--output-dir", str(output)]


def _environment(browser: str) -> dict[str, str]:
    """What the server needs besides its command line.

    With an executable and no channel, Playwright MCP 0.0.79 looks for the
    profile that holds the extension only in the folder
    ``PWTEST_EXTENSION_USER_DATA_DIR`` names; it then opens the connect page
    with ``--user-data-dir`` and ``--profile-directory``, which a running
    browser hands to its own window of that profile. Without it the page
    opens in whichever profile the browser used last.
    """
    env = {"PLAYWRIGHT_MCP_EXTENSION_TOKEN": token()} if token() else {}
    root = _data_dir(browser)
    if not BROWSERS[browser] and root is not None:
        env["PWTEST_EXTENSION_USER_DATA_DIR"] = str(root)
    background_tabs = Path(__file__).parent / "playwright_background_tabs.cjs"
    env["NODE_OPTIONS"] = f'--require "{background_tabs}"'
    return env


def _client(session: str, browser: str):
    key = (session, browser)
    with _lock:
        client = _clients.get(key)
        if client is not None and client.is_alive():
            return client
        _clients.pop(key, None)
    client = _Client(_command(browser), timeout=_TIMEOUT, env=_environment(browser))
    with _lock:
        _clients[key] = client
    return client


def connected(session: str, browser: str) -> bool:
    """Whether this conversation already holds a connection to ``browser``."""
    if engine(browser) != "chromium":
        return _script_module(browser).connected(session, browser)
    with _lock:
        client = _clients.get((session, browser))
    return client is not None and client.is_alive()


def _script_module(browser: str):
    from . import firefox, safari
    return safari if engine(browser) == "safari" else firefox


def close_session(session: str, browser: str = "") -> None:
    """End a conversation's connection to ``browser``, or to every browser."""
    if not browser:
        from . import firefox, safari
        for module in (safari, firefox):
            module.close_session(session, "")
    elif engine(browser) != "chromium":
        _script_module(browser).close_session(session, browser)
        return
    with _lock:
        stale = [key for key in _clients if key[0] == session and browser in ("", key[1])]
        clients = [_clients.pop(key) for key in stale]
    for client in clients:
        try:
            client.close()
        except Exception:
            # Teardown: the client's socket or page may already be gone.
            _log.debug("browser extension client close failed session=%s", session, exc_info=True)


async def _cancel_pending_tasks(timeout: float = 6.0) -> None:
    current = asyncio.current_task()
    pending = [
        task for task in asyncio.all_tasks()
        if task is not current and not task.done()
    ]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.wait(pending, timeout=timeout)


class _Client:
    """The Playwright MCP server of one connection, its async supervisor kept alive on a private event loop."""

    def __init__(self, command: list[str], *, timeout: float = 30.0,
                 env: dict[str, str] | None = None) -> None:
        self._loop = asyncio.new_event_loop()
        self._client = None
        self._thread = threading.Thread(
            target=self._run, name="browser-extension-mcp", daemon=True,
        )
        self._thread.start()
        try:
            # Imported when a browser is first driven: the MCP SDK takes
            # 0.12 s to import, and every process that loads the Programs
            # (each command, each standalone run) paid it for this module.
            from openprogram.extensions.mcp.client import MCPClient
            from openprogram.extensions.mcp.config import MCPServerConfig

            self._client = MCPClient(MCPServerConfig(
                name="browser-extension",
                command=command,
                env=dict(env or {}),
                timeout_seconds=timeout,
                # It drives the user's own signed-in browser; in the sandbox it
                # waits for a connection that never comes.
                sandbox="off",
            ))
            self._submit(self._client.start(), timeout + 5)
            if self._client.error:
                raise _ServerError(str(self._client.error))
        except _ServerError:
            self.close()
            raise
        except BaseException as exc:
            server_error = str(getattr(self._client, "error", "") or "").strip()
            self.close()
            if server_error:
                raise _ServerError(server_error) from exc
            raise

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _submit(self, awaitable, timeout: float = 35.0):
        future = asyncio.run_coroutine_threadsafe(awaitable, self._loop)
        try:
            return future.result(timeout=timeout)
        except TimeoutError as exc:
            if future.done():  # The call itself raised it, with its own words.
                raise
            raise TimeoutError(f"no answer within {timeout:.0f} s") from exc

    def call(self, name: str, arguments: dict[str, Any]):
        return self._submit(self._client.call_tool(name, arguments))

    def is_alive(self) -> bool:
        """True while the private loop runs and the MCP session is usable.

        A supervisor that gave up (fatal or re-auth), a dropped session that is
        still reconnecting, or a stopped loop all count as dead: the caller
        replaces the client instead of sending a write into it.
        """
        client = self._client
        if client is None or not self._thread.is_alive() or not self._loop.is_running():
            return False
        if getattr(client, "error", None):
            return False
        ready = getattr(client, "is_ready", None)
        return True if ready is None else bool(ready)

    def close(self) -> None:
        client = getattr(self, "_client", None)
        if client is not None and self._loop.is_running():
            try:
                self._submit(client.stop(), 5)
            except Exception:
                # Teardown: the MCP client may already be dead; the loop is stopped below regardless.
                _log.debug("MCP client stop failed", exc_info=True)
        if self._loop.is_running():
            # A start that timed out leaves the supervisor (and its npx child)
            # pending. Cancel and await it on this loop so the stdio transport
            # terminates the child before the loop closes; otherwise the child
            # outlives the loop that owns its pipes.
            try:
                self._submit(_cancel_pending_tasks(), 8)
            except Exception:
                # Teardown: best-effort cancel; the loop is stopped below regardless.
                _log.debug("MCP pending task cancel failed", exc_info=True)
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout=5)
        if not self._thread.is_alive():
            self._loop.close()


def _target(args: Mapping[str, Any], prefix: str = "") -> tuple[str, str]:
    """The element a call names, as Playwright MCP takes it, and how to call it; empty when it names none."""
    ref = str(args.get(f"{prefix}element") or "").strip().lstrip("@").removeprefix("ref=")
    if ref:
        return ref, ref
    role = str(args.get(f"{prefix}role") or "").strip()
    if not role:
        return "", ""
    if not _ROLE.fullmatch(role):
        raise pa.ActionError("invalid_arguments", f"role is an ARIA role such as button or textbox, not {role!r}")
    name = str(args.get(f"{prefix}name") or "")
    if not name:
        return f"getByRole({json.dumps(role)})", role
    return (f"getByRole({json.dumps(role)}, {{ name: {json.dumps(name, ensure_ascii=False)}, exact: true }})",
            f'{role} "{name}"')


def _explained(result: dict[str, Any], named: list[tuple[str, str]]) -> dict[str, Any]:
    """A role locator that matched no element, or several, fails in Playwright's words; say it as the built-in browser does."""
    located = [(locator, label) for locator, label in named if locator.startswith("getByRole(")]
    said = str(result.get("result") or "")
    if result.get("ok") is not False or not located:
        return result
    for locator, label in located:
        if f'"{locator}" does not match any elements' in said:
            return {**result, "reason_code": "element_gone",
                    "result": f"{label} is not on the page; read the page for the element's ref"}
    several = re.search(r"strict mode violation: (.*?) resolved to (\d+) elements", said, re.S)
    if several:
        # Playwright prints the locator with its own quoting: the name inside tells a drag's two elements apart.
        label = next((label for _, label in located if label.partition(" ")[2].strip('"') in several.group(1)),
                     located[0][1])
        return {**result, "reason_code": "ambiguous_element", "result": f"{several.group(2)} elements are {label}; use a ref"}
    return result


def _text(result: Any) -> str:
    return "\n".join(str(getattr(item, "text", "")) for item in getattr(result, "content", None) or []
                     if getattr(item, "type", "") == "text").strip()


def _images(result: Any) -> list[bytes]:
    return [base64.b64decode(item.data) for item in getattr(result, "content", None) or []
            if getattr(item, "type", "") == "image" and getattr(item, "data", None)]


def _failed(result: Any) -> bool:
    return bool(getattr(result, "isError", False))


class Unavailable(RuntimeError):
    """The browser could not be reached; nothing was sent. ``missing`` names what this computer lacks;
    ``permission`` says where the user turns on what the browser refused (a setting, an operating-system
    permission); ``stage`` names where connecting stopped."""

    def __init__(self, message: str, missing: str = "", permission: str = "", stage: str = "") -> None:
        super().__init__(message)
        self.missing = missing
        self.permission = permission
        self.stage = stage


class Lost(RuntimeError):
    """The connection broke during a call: what was sent may or may not have taken effect."""


class _ObservationRequired(Exception):
    """Interrupt all action chains when only a refreshed observation is safe."""

    def __init__(self, text: str, images: list[bytes]):
        self.text, self.images = text, images


# Lists the tabs the extension attached, in Playwright MCP's order, with the one its tools act on. A
# tab carries a key stamped on its page object, which lasts as long as the connection does.
_LIST_TABS = r"""async (page) => {
  const rows = [];
  for (const p of page.context().pages()) {
    if (!p.__openprogramTab) p.__openprogramTab = Date.now().toString(36) + "-" + Math.random().toString(36).slice(2);
    let title = "";
    try { title = await p.title(); } catch (e) {}
    rows.push({key: p.__openprogramTab, url: p.url(), title, current: p === page});
  }
  return rows;
}"""


class ExtensionBrowser:
    """One conversation's connection to one of the user's Chromium browsers.

    Actions take the browser family's names and arguments, already checked;
    each acts on the tab Playwright MCP has selected, which :meth:`select`
    sets. Keys arrive in xdotool's spelling.
    """

    def __init__(self, session: str, browser: str) -> None:
        if browser not in BROWSERS:
            raise ValueError(f"browser is one of {', '.join(BROWSERS)}, not {browser!r}")
        self.browser = browser
        #: The id of the selected tab, where the caller keeps ids: a screenshot's scale is its tab's.
        self.tab = ""
        with _lock:
            existing = _clients.get((session, browser))
            if existing is not None and existing.is_alive():
                self.client = existing
                return
        pre = diagnose(browser)
        if pre.stage in ("node", "browser", "extension"):
            raise Unavailable(pre.message, missing=pre.missing, stage=pre.stage)
        try:
            self.client = _client(session, browser)
        except Exception as exc:
            found = diagnose(browser, error=exc)
            raise Unavailable(found.message, missing=found.missing, stage=found.stage) from exc

    def _call(self, name: str, arguments: dict[str, Any]) -> tuple[str, list[bytes], bool]:
        try:
            result = self.client.call(name, arguments)
        except Exception as exc:
            detail = _scrub_token(str(exc))
            raise Lost(f"the connection to your {NAMES[self.browser]} broke ({detail}). If it did not connect again, "
                       "check that a tab is shared with the Playwright Extension") from exc
        text, images, failed = _text(result), _images(result), _failed(result)
        if failed and name != "browser_file_upload" and _CHOOSER_LEFT_OPEN in text:
            # A file chooser nobody answered (an upload click that reported a timeout) holds the page: every
            # call is refused until it closes. Close it, unanswered, and send this call again.
            closed = self.client.call("browser_file_upload", {})
            if not _failed(closed):
                result = self.client.call(name, arguments)
                text, images, failed = _text(result), _images(result), _failed(result)
                text = "A file chooser left open by an earlier click was closed with no file chosen.\n" + text
        if not failed and "No open tabs. Navigate to a URL to create one." in text and (name != "browser_tabs" or arguments.get("action") in ("new", "select")):
            # Detach/reattach can leave response rendering with no tab. Retry
            # observation only; the original action may already have happened.
            expected = str(arguments.get("url") or getattr(self.client, "last_page_url", ""))
            for _ in range(3):
                time.sleep(0.15)
                try:
                    observed = self.client.call("browser_snapshot", {})
                except Exception:
                    break
                fresh = _text(observed)
                if not _failed(observed) and expected and self._page_url(fresh) == expected:
                    raise _ObservationRequired(
                        text + "\nPage connection refreshed. Check the fresh state before continuing; "
                        "the original action was not replayed.\n" + fresh, _images(observed))
            raise _ObservationRequired(
                text + "\nThe page is no longer attached. Reconnect and inspect it before continuing; do not replay the action.", images)
        return text, images, failed

    def _evaluate(self, function: str, ref: str = "") -> tuple[str, bool]:
        text, _, failed = self._call("browser_evaluate", {**({"target": ref} if ref else {}), "function": function})
        return text, failed

    def _hidden(self) -> bool:
        text, failed = self._evaluate("() => document.visibilityState")
        return not failed and "hidden" in _evaluated(text)

    # -- tabs -------------------------------------------------------------------

    def tabs(self) -> list[dict[str, Any]]:
        """The attached tabs in the order Playwright MCP numbers them: key, url, title and whether it is selected."""
        try:
            text, _, failed = self._call("browser_run_code_unsafe", {"code": _LIST_TABS})
        except _ObservationRequired as exc:
            # Listing changes no page; a connection left with no attached tab is a broken one to its callers.
            raise Lost(f"your {NAMES[self.browser]} lost its attached tab while listing tabs; check that a tab "
                       "is shared with the Playwright Extension") from exc
        if failed:
            if "No open tabs" in text:
                return []
            raise Lost(f"your {NAMES[self.browser]} did not list its tabs: {text}")
        try:
            rows = json.loads(_evaluated(text))
        except ValueError:
            raise Lost(f"your {NAMES[self.browser]} listed its tabs in a form this version does not read") from None
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def select(self, index: int, url: str) -> bool:
        """Make the tab at ``index`` the one actions go to; False when the tab there is not at ``url`` any more."""
        try:
            text, _, failed = self._call("browser_tabs", {"action": "select", "index": index})
        except _ObservationRequired as exc:
            raise Lost(f"your {NAMES[self.browser]} lost its attached tab while selecting tab {index}; check "
                       "that a tab is shared with the Playwright Extension") from exc
        if failed:
            return False
        current = re.search(r"^- \d+: \(current\) \[.*\]\((.*)\)", text, re.M)
        return current is None or current.group(1) == url

    # -- actions ----------------------------------------------------------------

    def run(self, action: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """One action on the selected tab; ``index`` names the tab for ``close_tab``."""
        try:
            return self._run(action, dict(arguments))
        except _ObservationRequired as observation:
            return self._result(observation.text, observation.images, False, status="observation_required",
                                observe_required=True, action_outcome="unknown")

    def _run(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if action == "create_tab":
            try:
                url = pa.user_browser_url(args.get("url"), "create_tab")
            except pa.ActionError as exc:
                return exc.result()
            # The extension's connection page is not an attached web page: open a working tab beside it.
            return self._result(*self._call("browser_tabs", {"action": "new", "url": url}))
        if action == "close_tab":
            return self._result(*self._call("browser_tabs", {"action": "close", "index": int(args["index"])}))
        if action == "get_state":
            return self._state(str(args.get("include") or "tree"))
        if action == "find":
            text, role = str(args.get("text") or ""), str(args.get("role") or "")
            if not text.strip() and not role.strip():
                return pa.ActionError("text_required", "find needs text, role or both").result()
            said, _, failed = self._call("browser_snapshot", {})
            if failed:
                return self._result(said, [], True)
            return {**self._result(said, [], False), "found": pa.find_lines(said, text, role)}
        return self._act(action, args)

    def _state(self, include: str) -> dict[str, Any]:
        text, images, failed = ("", [], False)
        if include in ("tree", "all"):
            text, images, failed = self._call("browser_snapshot", {})
        if include in ("screenshot", "all") and not failed:
            said, shot, failed = self._call("browser_take_screenshot", {"type": "png"})
            text, images = (text or said), [*images, *(self._shown(image) for image in shot)]
        return self._result(text, images, failed)

    def _shown(self, image: bytes) -> bytes:
        """The screenshot the model sees, and its scale kept for :meth:`_on_page`. Playwright MCP returns one
        smaller than the page when that has more than 1.15 megapixels, without saying so; its width tells."""
        image, _ = scaled_png(image)
        across, _ = sides(lambda count: image[:count])
        said, failed = self._evaluate("() => innerWidth") if across else ("", True)
        try:
            width = 0.0 if failed else float(_evaluated(said))
        except ValueError:
            width = 0.0
        # Pixels of the screenshot per CSS pixel, by tab, for as long as the connection keeps the tabs' ids.
        self.client.shot_scales = {**getattr(self.client, "shot_scales", {}),
                                   self.tab: across / width if width > 0 else 1.0}
        return image

    def _on_page(self, args: dict[str, Any]) -> dict[str, Any]:
        """``args`` with its points, pixels of the tab's last screenshot, in CSS pixels, which is what the page
        and Playwright MCP take."""
        scale = getattr(self.client, "shot_scales", {}).get(getattr(self, "tab", ""), 1.0)
        if scale == 1.0:
            return args
        try:
            return {**args, **{key: float(args[key]) / scale for key in ("x", "y", "to_x", "to_y")
                               if args.get(key) is not None}}
        except (TypeError, ValueError):
            raise pa.ActionError("invalid_point", "x and y are numbers") from None

    def _result(self, text: str, images: list[bytes], failed: bool, **extra: Any) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": not failed, "browser": self.browser, "result": text, **extra}
        if failed:
            out["observe_required"] = True
        if not failed:
            url = self._page_url(text)
            if url:
                self.client.last_page_url = url
        if images:
            out["_images"] = images
        return out

    @staticmethod
    def _page_url(text: str) -> str:
        match = re.search(r"^[- ]*Page URL: (\S+)", text, re.M)
        return match.group(1) if match else ""

    @staticmethod
    def page_title(text: str) -> str:
        match = re.search(r"^[- ]*Page Title: (.*)$", text, re.M)
        return match.group(1).strip() if match else ""

    page_url = _page_url

    def _recover_action(self, result: dict[str, Any], expected_url: str) -> dict[str, Any]:
        """Observe after a stale ref or a lost connection, never replay input."""
        if result.get("ok") is not False:
            return result
        error = str(result.get("result") or "")
        stale = bool(re.search(r"Ref \S+ not found in the current page snapshot", error))
        closed = "Target page, context or browser has been closed" in error
        if not (stale or closed) or not expected_url:
            return result
        text, images, failed = self._call("browser_snapshot", {})
        # A reconnect may expose a different tab or only the connection page.
        # Do not call that recovery of the page this action was targeting.
        if failed or self._page_url(text) != expected_url:
            return result
        outcome = "not_dispatched" if stale else "unknown"
        note = ("The element is no longer on the page; this action was not dispatched." if stale else
                "The browser connection was interrupted; whether this action took effect is unknown.")
        return self._result(note + " Do not replay earlier steps. Inspect this fresh state before continuing.\n\n" + text,
                            images, False, status="observation_required", action_outcome=outcome)

    def _act(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            ref, label = _target(args)
            to_ref, to_label = _target(args, "to_")
            args = self._on_page(args)
        except pa.ActionError as exc:
            return exc.result()
        pointed = args.get("x") is not None and args.get("y") is not None
        if not ref and (action == "set_value" or action == "drag" and to_ref
                        or action in ("click", "hover") and not pointed):
            return {"ok": False, "reason_code": "target_required",
                    "message": f"{action} needs an element: name it by its ref (or role and name)"
                               + ("" if action in ("set_value", "drag") else ", or give x and y")}
        expected_url = getattr(self.client, "last_page_url", "")
        result = _explained(self._send(action, args, ref, to_ref), [(ref, label), (to_ref, to_label)])
        return self._recover_action(result, expected_url)

    def _send(self, action: str, args: dict[str, Any], ref: str, to_ref: str) -> dict[str, Any]:
        try:
            return self._translated(action, args, ref, to_ref)
        except pa.ActionError as exc:
            return exc.result()

    def _translated(self, action: str, args: dict[str, Any], ref: str, to_ref: str) -> dict[str, Any]:
        """One action as Playwright MCP calls; ``ActionError`` for arguments it cannot take."""
        call, on = self._call, ({"target": ref} if ref else {})
        if action == "wait":
            return self._wait(args)
        if action == "upload_file":
            return self._upload(args, ref)
        if action == pa.EVALUATE_ACTION:
            return self._result(*call("browser_evaluate", {**on, "function": pa.evaluate_source(args)}))
        # Playwright MCP filters the console by level only and the requests by pattern only.
        if action == "read_console_messages":
            if args.get("pattern") or args.get("limit") is not None:
                raise pa.ActionError("unsupported_option", f"read_console_messages takes only only_errors in "
                                     f"{NAMES[self.browser]}")
            return self._result(*call("browser_console_messages", {"level": "error" if args.get("only_errors") else "info"}))
        if action == "read_network_requests":
            if args.get("only_errors") or args.get("limit") is not None:
                raise pa.ActionError("unsupported_option", f"read_network_requests takes only pattern in "
                                     f"{NAMES[self.browser]}")
            return self._result(*call("browser_network_requests",
                                      {"filter": str(args["pattern"])} if args.get("pattern") else {}))
        if action == "navigate":
            url = pa.user_browser_url(args.get("url"), "navigate")
            return self._result(*call("browser_navigate", {"url": url}))
        if action == "back":
            return self._result(*call("browser_navigate_back", {}))
        if action in ("forward", "reload"):
            return self._result(*call("browser_evaluate", {
                "function": "() => history.forward()" if action == "forward" else "() => location.reload()"}))
        if action == "click":
            return self._click(args, ref)
        if action == "hover":
            return self._hover(args, ref)
        if action == "type_text":
            return self._type(args, ref)
        if action == "paste":
            script = pa.bound_call(pa.PASTE_SCRIPT, pa.paste_payload(args), with_element=bool(ref), require="ok")
            return self._result(*call("browser_evaluate", {**on, "function": script}))
        if action == "set_value":
            return self._set_value(args, ref)
        if action == "press_key":
            if pa.hold_seconds(args.get("seconds")):
                raise pa.ActionError("unsupported_option", f"holding a key is not available in {NAMES[self.browser]}; "
                                     "press_key without seconds")
            written = str(args.get("key") or "").strip()
            if not written:
                raise pa.ActionError("key_required", "press_key needs key, such as Return or ctrl+a")
            if ref:
                text, images, failed = call("browser_evaluate", {**on, "function": "(element) => element.focus()"})
                if failed:
                    return self._result(text, images, failed)
            return self._result(*call("browser_press_key", {"key": _playwright_key(written)}))
        if action == "scroll":
            return self._scroll(args, ref)
        if action == "drag":
            if pa.hold_seconds(args.get("seconds")):
                raise pa.ActionError("unsupported_option", f"a drag that holds is not available in {NAMES[self.browser]}")
            if not (ref and to_ref) and any(args.get(key) is None for key in ("x", "y", "to_x", "to_y")):
                raise pa.ActionError("unsupported_option", f"in {NAMES[self.browser]} a drag goes from element to "
                                     "to_element, or from x,y to to_x,to_y")
            if self._hidden():
                return self._page_drag(args, ref, to_ref)
            if ref and to_ref:
                return self._result(*call("browser_drag", {"startTarget": ref, "endTarget": to_ref}))
            return self._result(*call("browser_mouse_drag_xy", {"startX": args["x"], "startY": args["y"],
                                                                "endX": args["to_x"], "endY": args["to_y"]}))
        return {"ok": False, "reason_code": "unsupported_action",
                "message": f"{action} is not available in {NAMES[self.browser]}"}

    def _upload(self, args: dict[str, Any], ref: str) -> dict[str, Any]:
        """The file put into the page's file field from inside the page.

        Clicking the upload button opens the browser's own file chooser, which holds the extension
        until it is answered, and Chrome refuses the extension's answer (``DOM.setFileInputFiles``:
        "Not allowed") unless the user gave it access to file URLs. So no click: the file is read
        here and set on the field by a page script, which fires the change the page listens for.
        """
        from .file_inputs import file_payload
        payload, problem = file_payload(args.get("path"))
        if problem:
            return {**problem, "browser": self.browser}
        number = None
        if args.get("field") is not None:
            try:
                number = int(args["field"])
            except (TypeError, ValueError):
                raise pa.ActionError("invalid_arguments", "field is the number of a file field the page lists") from None
        options = {"field": number, "name": payload["name"], "type": payload["mimeType"],
                   "data": base64.b64encode(payload["buffer"]).decode("ascii")}
        script = pa.bound_call(pa.FILE_DROP_SCRIPT, options, with_element=bool(ref))
        text, images, failed = self._call("browser_evaluate", {**({"target": ref} if ref else {}), "function": script})
        if failed:
            return self._result(text, images, True)
        try:
            answer = json.loads(_evaluated(text))
        except ValueError:
            answer = {}
        page = text[text.find("\n### ") + 1:] if "\n### " in text else ""
        if answer.get("ok"):
            field = answer.get("field") or {}
            named = f"#{field['id']}" if field.get("id") else (f"name={field['name']}" if field.get("name") else
                                                               f"file field {answer.get('number')}")
            return self._result(f"put {payload['name']} into {named}"
                                + (f" (near {field['near']!r})" if field.get("near") else "") + "\n" + page, [], False)
        fields = answer.get("fields") or []
        if answer.get("reason_code") == "file_not_taken":
            message = "the file field did not take the file"
        elif not fields:
            message = "the page has no file field it could take. If the page is stuck in an earlier upload, reload it or remove that file first"
        else:
            which = ("there is no such field" if number is not None else
                     "the element is not a file field and has no single file field around it" if ref else
                     "the page has more than one file field")
            rows = [f"  field {n}: " + ", ".join(fact for fact in (
                        f"#{f['id']}" if f.get("id") else "", f"name={f['name']}" if f.get("name") else "",
                        f"accept={f['accept']}" if f.get("accept") else "", "multiple" if f.get("multiple") else "",
                        f"near {f['near']!r}" if f.get("near") else "") if fact)
                    for n, f in enumerate(fields, 1)]
            message = (f"{which}; put the file into the one it belongs to with upload_file(field=n, path):\n"
                       + "\n".join(rows))
        return {**self._result(message, [], True), "reason_code": "no_file_field"}

    def _click(self, args: dict[str, Any], ref: str) -> dict[str, Any]:
        click = pa.click_options(args)
        hold = pa.hold_seconds(args.get("seconds"))
        if hold:
            if ref or click["modifiers"] or click["count"] != 1:
                raise pa.ActionError("unsupported_option", f"a long press in {NAMES[self.browser]} is a single click "
                                     "by x,y with seconds")
            if self._hidden():
                script = pa.bound_call(pa.HOLD_SCRIPT, {"x": args["x"], "y": args["y"], "button": click["button"],
                                                        "seconds": hold}, at_point=True)
                return self._result(*self._call("browser_evaluate", {"function": script}))
            text, images, failed = self._call("browser_mouse_move_xy", {"x": args["x"], "y": args["y"]})
            if failed:
                return self._result(text, images, failed)
            self._call("browser_mouse_down", {"button": click["button"]})
            time.sleep(hold)
            return self._result(*self._call("browser_mouse_up", {"button": click["button"]}))
        if not ref:
            if click["modifiers"]:
                raise pa.ActionError("unsupported_option", f"a click by x,y with modifiers is not available in "
                                     f"{NAMES[self.browser]}; name the element")
            return self._result(*self._call("browser_mouse_click_xy", {
                "x": args.get("x"), "y": args.get("y"), "button": click["button"], "clickCount": click["count"]}))
        # Playwright MCP clicks once or twice. A triple click, and any click on a tab behind others (Chrome stops
        # drawing it, and a real click waits for frames that never come), is sent as events in the page.
        if click["count"] == 3 or self._hidden():
            script = pa.bound_call(pa.POINTER_SCRIPT, {
                "button": click["button"], "count": click["count"], "flags": click["flags"]})
            return self._result(*self._call("browser_evaluate", {"target": ref, "function": script}))
        # Only what differs from a plain click, so a plain one stays the minimal call.
        return self._result(*self._call("browser_click", {
            "target": ref,
            **({"doubleClick": True} if click["count"] == 2 else {}),
            **({"button": click["button"]} if click["button"] != "left" else {}),
            **({"modifiers": click["modifiers"]} if click["modifiers"] else {})}))

    def _hover(self, args: dict[str, Any], ref: str) -> dict[str, Any]:
        rest = pa.hold_seconds(args.get("seconds"), 0.8)
        if not ref and self._hidden():
            # Moving the real pointer over a tab nobody is looking at waits for frames that never come.
            script = pa.bound_call(pa.HOVER_SCRIPT, {"x": args["x"], "y": args["y"]}, at_point=True)
            result = self._result(*self._call("browser_evaluate", {"function": script}))
        elif not ref:
            result = self._result(*self._call("browser_mouse_move_xy", {"x": args["x"], "y": args["y"]}))
        elif self._hidden():
            # Chrome stops drawing a tab nobody is looking at, and a real hover waits for its frames.
            result = self._result(*self._call("browser_evaluate", {"target": ref, "function": pa.HOVER_SCRIPT}))
        else:
            result = self._result(*self._call("browser_hover", {"target": ref}))
        if result.get("ok") and rest:
            time.sleep(rest)
        return result

    def _scroll(self, args: dict[str, Any], ref: str) -> dict[str, Any]:
        size = (0.0, 0.0)
        if args.get("pixels") in (None, ""):
            measured, failed = self._evaluate("(e) => [e.clientWidth, e.clientHeight]" if ref else
                                              "() => [innerWidth, innerHeight]", ref)
            try:
                width, height = json.loads(_evaluated(measured)) if not failed else (0, 0)
                size = (float(width or 0), float(height or 0))
            except (TypeError, ValueError):
                size = (0.0, 0.0)
        dx, dy = pa.scroll_delta(args, size)
        if ref:
            script = pa.bound_call(pa.SCROLL_SCRIPT, {"dx": dx, "dy": dy}, require="moved")
            return self._result(*self._call("browser_evaluate", {"target": ref, "function": script}))
        if self._hidden():
            # A wheel over a tab behind others waits for frames that never come: scroll in the page instead,
            # from the element at the point, or the page.
            x, y = args.get("x"), args.get("y")
            point = {"x": x, "y": y} if x is not None and y is not None else {"x": 0, "y": 0}
            script = pa.bound_call(pa.SCROLL_SCRIPT, {**point, "dx": dx, "dy": dy}, require="moved", at_point=True)
            return self._result(*self._call("browser_evaluate", {"function": script}))
        if args.get("x") is not None and args.get("y") is not None:
            text, images, failed = self._call("browser_mouse_move_xy", {"x": args["x"], "y": args["y"]})
            if failed:
                return self._result(text, images, failed)
        return self._result(*self._call("browser_mouse_wheel", {"deltaX": dx, "deltaY": dy}))

    def _type(self, args: dict[str, Any], ref: str) -> dict[str, Any]:
        text = args.get("text")
        if not isinstance(text, str):
            raise pa.ActionError("text_required", "type_text needs text")
        if ref and args.get("clear"):
            result = self._call("browser_type", {"target": ref, "text": text})
        else:
            # Into the focused element, or at the caret of the named one: the text is inserted, not filled.
            if args.get("clear"):
                self._call("browser_press_key", {"key": "ControlOrMeta+a"})
            script = pa.bound_call(pa.INSERT_TEXT_SCRIPT, {"text": text}, with_element=bool(ref), require="ok")
            result = self._call("browser_evaluate", {**({"target": ref} if ref else {}), "function": script})
        if args.get("submit") and not result[2]:
            result = self._call("browser_press_key", {"key": "Enter"})
        return self._result(*result)

    def _set_value(self, args: dict[str, Any], ref: str) -> dict[str, Any]:
        said, failed = self._evaluate(pa.FIELD_KIND_SCRIPT, ref)
        if failed:
            return self._result(said, [], True)
        kind = _evaluated(said).strip('"')
        if kind == "select":
            return self._result(*self._call("browser_select_option", {"target": ref, "values": pa.option_values(args)}))
        if kind == "check" and self._hidden():
            # Playwright waits for the box to hold still over two frames, which a tab behind others never draws.
            script = pa.bound_call(pa.CHECK_SCRIPT, {"on": pa.checked(args)}, require="ok")
            return self._result(*self._call("browser_evaluate", {"target": ref, "function": script}))
        if kind == "check":
            on = "true" if pa.checked(args) else "false"
            return self._result(*self._call("browser_fill_form", {"fields": [
                {"name": ref, "type": "checkbox", "target": ref, "value": on}]}))
        value = args.get("value")
        return self._result(*self._call("browser_type", {"target": ref, "text": "" if value is None else str(value)}))

    def _page_drag(self, args: dict[str, Any], ref: str, to_ref: str) -> dict[str, Any]:
        """A drag as page events, for a tab behind others: Chrome draws it no frames, and real pointer
        moves and Playwright's own drag wait for them."""
        if to_ref:
            said, failed = self._evaluate(pa.CENTER_SCRIPT, to_ref)
            if failed:
                return self._result(said, [], True)
            try:
                end = json.loads(_evaluated(said))
                to = {"x": float(end[0]), "y": float(end[1])}
            except (TypeError, ValueError, IndexError):
                return self._result(said, [], True)
        else:
            to = {"x": float(args["to_x"]), "y": float(args["to_y"])}
        if ref:
            script = pa.bound_call(pa.DRAG_SCRIPT, {"to": to}, require="ok")
            return self._result(*self._call("browser_evaluate", {"target": ref, "function": script}))
        options = {"from": {"x": float(args["x"]), "y": float(args["y"])}, "to": to}
        script = pa.bound_call(pa.DRAG_SCRIPT, options, with_element=False, require="ok")
        return self._result(*self._call("browser_evaluate", {"function": script}))

    def _wait(self, args: dict[str, Any]) -> dict[str, Any]:
        """Until a text is on the page, or for some seconds; the same limits as the built-in browser."""
        text = str(args.get("text") or "")
        try:
            seconds = max(0.0, min(float(args.get("seconds") or (10 if text else 1)), 30.0))
        except (TypeError, ValueError) as exc:
            raise pa.ActionError("invalid_seconds", "seconds must be a number") from exc
        if not text:
            return self._result(*self._call("browser_wait_for", {"time": seconds}))
        shows = f"() => !!document.body && document.body.innerText.includes({json.dumps(text, ensure_ascii=False)})"
        deadline = time.monotonic() + seconds
        while True:
            found, failed = self._evaluate(shows)
            if failed:
                return self._result(found, [], True)
            if _evaluated(found) == "true":
                return self._result(f"{text!r} is on the page", [], False)
            if time.monotonic() >= deadline:
                return {**self._result(f"{text!r} did not appear within {seconds:g}s", [], True),
                        "reason_code": "text_not_found"}
            time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))


def _playwright_key(chord: str) -> str:
    from openprogram.programs.tools.computer_use.computer_use.actions.keynames import playwright
    return playwright(chord)


def _evaluated(text: str) -> str:
    """The value part of a browser_evaluate reply, without its markdown sections."""
    match = re.search(r"### Result\s*\n(.*?)(?:\n### |\Z)", text, re.S)
    return (match.group(1) if match else text).strip()


__all__ = ["BROWSERS", "ExtensionBrowser", "Lost", "NAMES", "STORE_URL", "Stage", "Unavailable", "bundles",
           "close_session", "connect", "connected", "diagnose", "engine", "installed", "installed_browsers", "label",
           "programs", "status", "token"]
