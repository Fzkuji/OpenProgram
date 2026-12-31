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

Each step is one call to Playwright MCP: reading, opening and listing are its
tools, and an action on the page is one piece of Playwright code (``_STEP``),
from the same arguments the built-in browser's tab driver reads. The call
names the tab it is for and is refused, with nothing sent, once that tab is
gone; its answer carries the tabs there are, so no step lists them first.
``playwright_background_tabs.cjs``, loaded into the server, does both and
waits for what an action started. An element is named as in the built-in
browser: by its ref (``element``), or by ``role`` and ``name``.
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

# How long an element is waited for that cannot take an action yet, in ms.
_ACTION_MS = 3000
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
    # Without --codegen none every answer repeats the code of its call.
    return [*_PLAYWRIGHT_MCP, "--extension", *where, "--caps", "vision", "--codegen", "none",
            "--output-dir", str(output)]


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
    # Its own limit is a minute, longer than a call waits for an answer.
    env["PLAYWRIGHT_MCP_TIMEOUT_NAVIGATION"] = "10000"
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

    def call(self, name: str, arguments: dict[str, Any], step: dict[str, Any] | None = None):
        """One tool call; ``step`` is what ``playwright_background_tabs.cjs`` reads about it."""
        return self._submit(self._client.call_tool(name, {**arguments, "_meta": {"openprogram": step or {}}}))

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
    """The element a call names, as Playwright writes it, and how to call it; empty when it names none."""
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


class TabMoved(RuntimeError):
    """The tab a call is for closed or went to another address since it was listed: nothing was sent."""


class _ObservationRequired(Exception):
    """Interrupt all action chains when only a refreshed observation is safe."""

    def __init__(self, text: str, images: list[bytes]):
        self.text, self.images = text, images


# One action on the page, as Playwright code: ``o`` is what :meth:`ExtensionBrowser._step` made of its
# arguments. Chrome draws no frames of a tab behind others, and real pointer input waits for them, so there
# the action is sent as events in the page. A field that was only filled needs no wait for the page.
_STEP = r"""async (page, o) => {
  const made = (source) => eval(`(${source})`);
  const late = (ms) => page.waitForTimeout(ms).then(() => "");
  // A page whose script never yields answers nothing and takes no input.
  const state = o.travel ? "" : await Promise.race([page.evaluate(() => document.visibilityState), late(o.limit)]);
  if (!state && !o.travel) throw new Error("the page does not answer: a script of its own keeps it busy. Nothing was sent");
  const hidden = state === "hidden", limit = {timeout: o.limit};
  const find = async (e) => {
    if (!e) return null;
    const on = e.role ? page.getByRole(e.role, e.name ? {name: e.name, exact: true} : {}) : page.locator("aria-ref=" + e.target);
    const count = await on.count().catch((error) => { if (e.role) throw error; return 0; });
    if (count > 1) throw new Error(`strict mode violation: ${e.target} resolved to ${count} elements`);
    if (!count) throw new Error(e.role ? `"${e.target}" does not match any elements.`
      : `Ref ${e.target} not found in the current page snapshot.`);
    return on;
  };
  const on = await find(o.on), to = await find(o.to_on);
  // A page script on the element, else on the one at the point, else on none.
  const inPage = async (script, options, required) => {
    const at = options.x == null ? "null" : o.at_point;
    const done = on ? await on.evaluate(made(script), options)
      : await page.evaluate(made(`(o) => (${script})(${at}, o)`), options);
    if (required && !done?.[required]) throw new Error(done?.reason_code || required + "_failed");
  };
  const press = async (seconds, end) => {
    await page.mouse.move(o.x, o.y);
    await page.mouse.down({button: o.button});
    if (seconds) await late(seconds * 1000);
    if (end) await page.mouse.move(end.x, end.y);
    await page.mouse.up({button: o.button});
  };
  if (o.action === "click" && o.seconds) {
    if (hidden) await inPage(o.script, {x: o.x, y: o.y, button: o.button, seconds: o.seconds});
    else await press(o.seconds);
  } else if (o.action === "click" && !on) {
    await page.mouse.click(o.x, o.y, {button: o.button, clickCount: o.count});
  } else if (o.action === "click" && (o.count === 3 || hidden)) {
    await inPage(o.script, {button: o.button, count: o.count, flags: o.flags});
  } else if (o.action === "click") {
    const click = {button: o.button, clickCount: o.count, modifiers: o.modifiers};
    const refused = (timeout) => on.click({...click, trial: true, timeout}).then(() => "", (error) => error);
    // An element that never stops moving is clicked where it is.
    let why = await refused(1000);
    const force = /not stable/.test(why) && !/not enabled|not visible|intercepts/.test(why);
    if (why && !force) why = await refused(o.limit - 1000);
    if (why && !force) throw why;
    // Done once the input is delivered: what it starts, a page kept busy by it too, is waited for afterwards.
    await on.click({...click, force, noWaitAfter: true, ...limit}).catch((error) => {
      if (!String(error).includes("performing click action")) throw error;
    });
  } else if (o.action === "hover") {
    if (hidden) await inPage(o.script, {x: o.x, y: o.y});
    else await (on ? on.hover(limit) : page.mouse.move(o.x, o.y));
    if (o.seconds) await late(o.seconds * 1000);
  } else if (o.action === "type_text") {
    if (on && o.clear) await on.fill(o.text, limit);
    else {
      if (o.clear) await page.keyboard.press("ControlOrMeta+a");
      await inPage(o.script, {text: o.text}, "ok");
    }
    if (o.submit) await page.keyboard.press("Enter");
  } else if (o.action === "paste") {
    await inPage(o.script, o.payload, "ok");
  } else if (o.action === "press_key") {
    if (on) await on.evaluate((e) => e.focus());
    await page.keyboard.press(o.key);
  } else if (o.action === "scroll") {
    let {dx, dy} = o;
    if (o.pages) {
      const [width, height] = on ? await on.evaluate((e) => [e.clientWidth, e.clientHeight])
        : await page.evaluate(() => [innerWidth, innerHeight]);
      dx = Math.round(dx * (width || 800));
      dy = Math.round(dy * (height || 800));
    }
    if (on) await inPage(o.script, {dx, dy}, "moved");
    else if (hidden) await inPage(o.script, {x: o.x ?? 0, y: o.y ?? 0, dx, dy}, "moved");
    else {
      if (o.x != null) await page.mouse.move(o.x, o.y);
      await page.mouse.wheel(dx, dy);
    }
  } else if (o.action === "drag") {
    if (hidden) {
      const [x, y] = to ? await to.evaluate(made(o.center)) : [o.to_x, o.to_y];
      await inPage(o.script, {from: on ? undefined : {x: o.x, y: o.y}, to: {x, y}}, "ok");
    } else if (on && to) await on.dragTo(to, limit);
    else await press(0, {x: o.to_x, y: o.to_y});
  } else if (o.action === "set_value") {
    const kind = await on.evaluate(made(o.kind));
    if (o[kind] == null) throw new Error("no value for " + kind);
    if (kind === "select") await on.selectOption(o.select, limit);
    else if (kind === "text") {
      await on.fill(o.text, limit);
      page.__openprogramStill = true;
    } else if (hidden) await inPage(o.script, {on: o.check}, "ok");
    else await on.setChecked(o.check, limit);
  } else if (o.action === "wait") {
    const seen = () => page.evaluate((text) => !!document.body && document.body.innerText.includes(text), o.text);
    for (const end = Date.now() + o.seconds * 1000; ;) {
      // A page on its way to another document cannot be asked: it is asked again.
      if (await Promise.race([seen().catch(() => false), late(1000)])) return "found";
      if (Date.now() >= end) return "missing";
      await late(100);
    }
  } else {
    // back, forward, reload
    await page[o.action]({waitUntil: "commit"});
  }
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
        # The key of the selected tab, and the address it must be at ("" for any).
        self.key = self.url = ""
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

    def _call(self, name: str, arguments: dict[str, Any], **about: Any) -> tuple[str, list[bytes], bool]:
        """One call for the selected tab: its text, its images and whether it failed. ``about`` says to
        ``playwright_background_tabs.cjs`` how the call differs from an action: ``wait``, the ms in which what
        it does shows (0 for a read), ``show``, whether the page comes with the answer where the tool would
        do otherwise, and ``leaves`` for one that may leave a document that is still loading."""
        step = {**{key: value for key, value in (("tab", self.key), ("url", self.url)) if value}, **about}
        try:
            result = self._sent(name, arguments, step)
        except TabMoved:
            raise
        except Exception as exc:
            detail = _scrub_token(str(exc))
            raise Lost(f"the connection to your {NAMES[self.browser]} broke ({detail}). If it did not connect again, "
                       "check that a tab is shared with the Playwright Extension") from exc
        text, images, failed = _text(result), _images(result), _failed(result)
        if failed and name != "browser_file_upload" and _CHOOSER_LEFT_OPEN in text:
            # A file chooser nobody answered (an upload click that reported a timeout) holds the page: every
            # call is refused until it closes. Close it, unanswered, and send this call again.
            closed = self._sent("browser_file_upload", {}, step)
            if not _failed(closed):
                result = self._sent(name, arguments, step)
                text, images, failed = _text(result), _images(result), _failed(result)
                text = "A file chooser left open by an earlier click was closed with no file chosen.\n" + text
        if not failed and "No open tabs. Navigate to a URL to create one." in text and (name != "browser_tabs" or arguments.get("action") == "new"):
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

    def _sent(self, name: str, arguments: dict[str, Any], step: dict[str, Any]) -> Any:
        result = self.client.call(name, arguments, step)
        said = (getattr(result, "meta", None) or {}).get("openprogram") or {}
        self.client.known_tabs = said.get("tabs")
        self._width = said.get("width") or 0
        if said.get("refused"):
            raise TabMoved("the tab closed or went to another address")
        return result

    # -- tabs -------------------------------------------------------------------

    @property
    def known(self) -> list[dict[str, Any]] | None:
        """The attached tabs as the last answer told them; ``None`` before there is one."""
        return getattr(self.client, "known_tabs", None)

    def tabs(self) -> list[dict[str, Any]]:
        """The attached tabs in the order Playwright MCP numbers them: key, url, title and whether it is selected."""
        self.key = self.url = ""
        try:
            # Every answer tells the tabs; this call does nothing else.
            text, _, failed = self._call("browser_run_code_unsafe", {"code": "async () => {}"}, wait=0)
        except _ObservationRequired as exc:
            # Listing changes no page; a connection left with no attached tab is a broken one to its callers.
            raise Lost(f"your {NAMES[self.browser]} lost its attached tab while listing tabs; check that a tab "
                       "is shared with the Playwright Extension") from exc
        if failed:
            if "No open tabs" in text:
                return []
            raise Lost(f"your {NAMES[self.browser]} did not list its tabs: {text}")
        return list(self.known or [])

    def select(self, row: Mapping[str, Any], *, at_url: bool = True) -> bool:
        """The tab the next actions go to, which each call names; with ``at_url`` they are refused
        (:class:`TabMoved`) once it is at another address than ``row`` says."""
        self.key, self.url = str(row.get("key") or ""), str(row.get("url") or "") if at_url else ""
        return True

    # -- actions ----------------------------------------------------------------

    def run(self, action: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """One action on the selected tab; ``key`` names the tab for ``close_tab``."""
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
            self.key = self.url = ""
            return self._result(*self._call("browser_tabs", {"action": "new", "url": url}))
        if action == "close_tab":
            self.key, self.url = str(args["key"]), ""
            return self._result(*self._call("browser_tabs", {"action": "close"}, wait=0, leaves=True))
        if action == "get_state":
            return self._state(str(args.get("include") or "tree"))
        if action == "find":
            text, role = str(args.get("text") or ""), str(args.get("role") or "")
            if not text.strip() and not role.strip():
                return pa.ActionError("text_required", "find needs text, role or both").result()
            said, _, failed = self._call("browser_snapshot", {}, wait=0)
            if failed:
                return self._result(said, [], True)
            return {**self._result(said, [], False), "found": pa.find_lines(said, text, role)}
        return self._act(action, args)

    def _state(self, include: str) -> dict[str, Any]:
        text, images, failed = ("", [], False)
        if include in ("tree", "all"):
            text, images, failed = self._call("browser_snapshot", {}, wait=0)
        if include in ("screenshot", "all") and not failed:
            said, shot, failed = self._call("browser_take_screenshot", {"type": "png"}, wait=0)
            text, images = (text or said), [*images, *(self._shown(image, self._width) for image in shot)]
        return self._result(text, images, failed)

    def _shown(self, image: bytes, width: float) -> bytes:
        """The screenshot the model sees, and its scale kept for :meth:`_on_page`. Playwright MCP returns one
        smaller than the page when that has more than 1.15 megapixels, without saying so; the page's ``width``
        tells."""
        image, _ = scaled_png(image)
        across, _ = sides(lambda count: image[:count])
        # Pixels of the screenshot per CSS pixel, by tab, for as long as the connection keeps the tabs' ids.
        self.client.shot_scales = {**getattr(self.client, "shot_scales", {}),
                                   self.tab: across / width if across and width > 0 else 1.0}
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
        self.url = ""
        text, images, failed = self._call("browser_snapshot", {}, wait=0)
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
            pointed = args.get("x") is not None and args.get("y") is not None
            if not ref and (action == "set_value" or action == "drag" and to_ref
                            or action in ("click", "hover") and not pointed):
                return {"ok": False, "reason_code": "target_required",
                        "message": f"{action} needs an element: name it by its ref (or role and name)"
                                   + ("" if action in ("set_value", "drag") else ", or give x and y")}
            expected_url = getattr(self.client, "last_page_url", "")
            result = _explained(self._translated(action, args, ref, to_ref), [(ref, label), (to_ref, to_label)])
        except pa.ActionError as exc:
            return exc.result()
        return self._recover_action(result, expected_url)

    def _step(self, action: str, args: Mapping[str, Any], ref: str = "", to_ref: str = "", *,
              wait: int = 300, **options: Any) -> dict[str, Any]:
        """``action`` on the page in one call, with what its part of ``_STEP`` reads. What a click or a key
        does may take a moment to show (a menu that opens): ``wait`` ms are given to the first change."""
        def element(target: str, prefix: str = "") -> dict[str, str] | None:
            if not target:
                return None
            by_role = target.startswith("getByRole(")
            return {"target": target, **({key: str(args.get(f"{prefix}{key}") or "") for key in ("role", "name")}
                                         if by_role else {})}
        payload = {"action": action, "limit": _ACTION_MS, "at_point": pa.AT_POINT, "on": element(ref),
                   "to_on": element(to_ref, "to_"), "x": args.get("x"), "y": args.get("y"), **options}
        code = f"async (page) => ({_STEP})(page, {json.dumps(payload, ensure_ascii=False)})"
        text, images, failed = self._call("browser_run_code_unsafe", {"code": code}, wait=wait,
                                          show=action != "wait", leaves="travel" in options)
        return self._result(pa.failure_text(text) if failed else text, images, failed)

    def _translated(self, action: str, args: dict[str, Any], ref: str, to_ref: str) -> dict[str, Any]:
        """One action as one Playwright MCP call; ``ActionError`` for arguments it cannot take."""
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
            return self._result(*call("browser_console_messages", {"level": "error" if args.get("only_errors") else "info"},
                                      wait=0, leaves=True))
        if action == "read_network_requests":
            if args.get("only_errors") or args.get("limit") is not None:
                raise pa.ActionError("unsupported_option", f"read_network_requests takes only pattern in "
                                     f"{NAMES[self.browser]}")
            return self._result(*call("browser_network_requests",
                                      {"filter": str(args["pattern"])} if args.get("pattern") else {}, wait=0, leaves=True))
        if action == "navigate":
            url = pa.user_browser_url(args.get("url"), "navigate")
            return self._result(*call("browser_navigate", {"url": url}, leaves=True))
        if action in ("back", "forward", "reload"):
            return self._step({"back": "goBack", "forward": "goForward"}.get(action, action), {}, travel=True)
        if action == "click":
            return self._click(args, ref)
        if action == "hover":
            return self._hover(args, ref)
        if action == "type_text":
            return self._type(args, ref)
        if action == "paste":
            return self._step(action, args, ref, script=pa.PASTE_SCRIPT, payload=pa.paste_payload(args), wait=100)
        if action == "set_value":
            return self._set_value(args, ref)
        if action == "press_key":
            if pa.hold_seconds(args.get("seconds")):
                raise pa.ActionError("unsupported_option", f"holding a key is not available in {NAMES[self.browser]}; "
                                     "press_key without seconds")
            written = str(args.get("key") or "").strip()
            if not written:
                raise pa.ActionError("key_required", "press_key needs key, such as Return or ctrl+a")
            return self._step(action, args, ref, key=_playwright_key(written))
        if action == "scroll":
            return self._scroll(args, ref)
        if action == "drag":
            if pa.hold_seconds(args.get("seconds")):
                raise pa.ActionError("unsupported_option", f"a drag that holds is not available in {NAMES[self.browser]}")
            if not (ref and to_ref) and any(args.get(key) is None for key in ("x", "y", "to_x", "to_y")):
                raise pa.ActionError("unsupported_option", f"in {NAMES[self.browser]} a drag goes from element to "
                                     "to_element, or from x,y to to_x,to_y")
            return self._step(action, args, ref, to_ref, script=pa.DRAG_SCRIPT, center=pa.CENTER_SCRIPT,
                              button="left", to_x=args.get("to_x"), to_y=args.get("to_y"))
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
        text, images, failed = self._call("browser_evaluate", {**({"target": ref} if ref else {}), "function": script}, show=True)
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
        if hold and (ref or click["modifiers"] or click["count"] != 1):
            raise pa.ActionError("unsupported_option", f"a long press in {NAMES[self.browser]} is a single click "
                                 "by x,y with seconds")
        if not ref and click["modifiers"]:
            raise pa.ActionError("unsupported_option", f"a click by x,y with modifiers is not available in "
                                 f"{NAMES[self.browser]}; name the element")
        return self._step("click", args, ref, script=pa.HOLD_SCRIPT if hold else pa.POINTER_SCRIPT, seconds=hold, **click)

    def _hover(self, args: dict[str, Any], ref: str) -> dict[str, Any]:
        return self._step("hover", args, ref, script=pa.HOVER_SCRIPT, wait=100,
                          seconds=pa.hold_seconds(args.get("seconds"), 0.8))

    def _scroll(self, args: dict[str, Any], ref: str) -> dict[str, Any]:
        # Without pixels the step measures what it scrolls: dx and dy are shares of its size.
        pages = args.get("pixels") in (None, "")
        dx, dy = pa.scroll_delta(args, (1000, 1000))
        return self._step("scroll", args, ref, script=pa.SCROLL_SCRIPT, pages=pages, wait=100,
                          dx=dx / 1000 if pages else dx, dy=dy / 1000 if pages else dy)

    def _type(self, args: dict[str, Any], ref: str) -> dict[str, Any]:
        text = args.get("text")
        if not isinstance(text, str):
            raise pa.ActionError("text_required", "type_text needs text")
        # Into the focused element, or at the caret of the named one: the text is inserted, not filled.
        return self._step("type_text", args, ref, script=pa.INSERT_TEXT_SCRIPT, text=text, wait=300 if args.get("submit") else 0,
                          clear=bool(args.get("clear")), submit=bool(args.get("submit")))

    def _set_value(self, args: dict[str, Any], ref: str) -> dict[str, Any]:
        def as_kind(read) -> tuple[Any, pa.ActionError | None]:
            try:
                return read(args), None
            except pa.ActionError as exc:
                return None, exc
        # Which of them it takes shows only on the page.
        (select, no_select), (check, no_check) = as_kind(pa.option_values), as_kind(pa.checked)
        value = args.get("value")
        result = self._step("set_value", args, ref, script=pa.CHECK_SCRIPT, kind=pa.FIELD_KIND_SCRIPT, select=select,
                            check=check, text="" if value is None else str(value))
        for kind, refused in (("select", no_select), ("check", no_check)):
            if refused and not result["ok"] and f"no value for {kind}" in result["result"]:
                raise refused
        return result

    def _wait(self, args: dict[str, Any]) -> dict[str, Any]:
        """Until a text is on the page, or for some seconds; the same limits as the built-in browser."""
        text = str(args.get("text") or "")
        try:
            seconds = max(0.0, min(float(args.get("seconds") or (10 if text else 1)), 30.0))
        except (TypeError, ValueError) as exc:
            raise pa.ActionError("invalid_seconds", "seconds must be a number") from exc
        if not text:
            return self._result(*self._call("browser_wait_for", {"time": seconds}, wait=0, leaves=True))
        result = self._step("wait", {}, travel=True, wait=0, text=text, seconds=seconds)
        if not result["ok"]:
            return result
        if "found" in _evaluated(result["result"]):
            return self._result(f"{text!r} is on the page", [], False)
        return {**self._result(f"{text!r} did not appear within {seconds:g}s", [], True), "reason_code": "text_not_found"}


def _playwright_key(chord: str) -> str:
    from openprogram.programs.tools.computer_use.computer_use.actions.keynames import playwright
    return playwright(chord)


def _evaluated(text: str) -> str:
    """The value part of a browser_evaluate reply, without its markdown sections."""
    match = re.search(r"### Result\s*\n(.*?)(?:\n### |\Z)", text, re.S)
    return (match.group(1) if match else text).strip()


__all__ = ["BROWSERS", "ExtensionBrowser", "Lost", "NAMES", "STORE_URL", "Stage", "TabMoved", "Unavailable", "bundles",
           "close_session", "connect", "connected", "diagnose", "engine", "installed", "installed_browsers", "label",
           "programs", "status", "token"]
