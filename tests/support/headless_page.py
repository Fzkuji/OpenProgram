"""Pages of an installed Chrome or Edge without a window, over its debugging protocol.

They have the part of Playwright's page and element handles that
``programs/applications/browser/secure_fields.py`` uses, so its scripts run in
a real browser on a machine where Playwright is not installed.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from openprogram.host.resources import background_browser


def program() -> str:
    """The installed Chrome or Edge on Windows, macOS and Linux, or an empty string."""
    import os
    import shutil

    name = background_browser.installed_program()
    if not name:
        return ""
    edge = "Edge" in name
    if os.name == "nt":
        parts = ("Microsoft", "Edge", "Application", "msedge.exe") if edge else ("Google", "Chrome", "Application", "chrome.exe")
        places = [Path(os.environ.get(root) or "", *parts) for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
        return str(next(path for path in places if path.is_file()))
    bundle = Path(f"/Applications/{name}.app/Contents/MacOS/{name}")
    if bundle.is_file():
        return str(bundle)
    return next(filter(None, map(shutil.which, ("microsoft-edge",) if edge else ("google-chrome", "google-chrome-stable"))), "")


class Handle:
    def __init__(self, page: "Page", object_id: str, element: bool) -> None:
        self.page, self.object_id, self._element = page, object_id, element

    def _call(self, function: str, argument: Any, by_value: bool) -> dict:
        arguments = [{"objectId": self.object_id}]
        arguments.append({"objectId": argument.object_id} if isinstance(argument, Handle) else {"value": argument})
        answer = self.page.send("Runtime.callFunctionOn", functionDeclaration=function, arguments=arguments,
                                objectId=self.object_id, returnByValue=by_value)
        if "exceptionDetails" in answer:
            raise RuntimeError(answer["exceptionDetails"]["exception"].get("description", "the script failed"))
        return answer["result"]

    def evaluate(self, function: str, argument: Any = None) -> Any:
        return self._call(function, argument, True).get("value")

    def evaluate_handle(self, function: str, argument: Any = None) -> "Handle":
        found = self._call(function, argument, False)
        return Handle(self.page, found.get("objectId", ""), found.get("subtype") == "node")

    def as_element(self) -> "Handle | None":
        return self if self._element else None

    def element_handle(self) -> "Handle":
        return self

    def owner_frame(self) -> Any:
        return None

    def fill(self, text: str) -> None:
        self.evaluate("(e) => { e.focus(); e.select(); }")
        self.page.send("Input.insertText", text=text)


class Page:
    def __init__(self, socket: Any, session: str) -> None:
        self._socket, self._session, self._sent = socket, session, 0

    def send(self, method: str, **params: Any) -> dict:
        self._sent += 1
        self._socket.send(json.dumps({"id": self._sent, "method": method, "params": params, "sessionId": self._session}))
        while True:
            answer = json.loads(self._socket.recv(timeout=20))
            if answer.get("id") == self._sent and answer.get("sessionId") == self._session:
                if "error" in answer:
                    raise RuntimeError(answer["error"]["message"])
                return answer["result"]

    def evaluate(self, expression: str) -> Any:
        return self.send("Runtime.evaluate", expression=expression, returnByValue=True)["result"].get("value")

    def element(self, selector: str) -> Handle:
        found = self.send("Runtime.evaluate", expression=f"document.querySelector({json.dumps(selector)})")["result"]
        return Handle(self, found["objectId"], True)

    @property
    def url(self) -> str:
        return self.evaluate("location.href")

    def title(self) -> str:
        return self.evaluate("document.title")

    def is_closed(self) -> bool:
        return False

    def go(self, url: str) -> None:
        self.send("Page.navigate", url=url)
        deadline = time.monotonic() + 15
        while self.evaluate(f"location.href === {json.dumps(url)} && document.readyState === 'complete'") is not True:
            assert time.monotonic() < deadline, f"{url} did not load"
            time.sleep(0.02)

    def outline_line(self, selector: str) -> str:
        """The field as a line of a page's outline shows it."""
        return f'- textbox "Field" [ref=e1]: {self.element(selector).evaluate("(e) => e.value")}'


def _end(process: subprocess.Popen) -> None:
    """End a browser that did not close, with the processes it started."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False)
    else:
        process.kill()  # Its helpers end with their connection to it.
    process.wait(30)


@contextmanager
def opened(folder: Path) -> Iterator[Page]:
    """One page of a browser started for this, with its profile below ``folder``."""
    from websockets.sync.client import connect

    process = subprocess.Popen(
        [program(), "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={folder / 'profile'}",
         "--no-first-run", "--no-default-browser-check", "--use-mock-keychain", "--disable-extensions",
         "--disable-breakpad", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        told = folder / "profile" / "DevToolsActivePort"
        deadline = time.monotonic() + 40
        while not told.exists() or len(told.read_text().split()) < 2:
            assert process.poll() is None and time.monotonic() < deadline, "the browser did not start"
            time.sleep(0.05)
        port, path = told.read_text().split()[:2]
        with connect(f"ws://127.0.0.1:{port}{path}", max_size=None, proxy=None) as socket:
            browser = Page(socket, "")

            def ask(method: str, **params: Any) -> dict:
                browser._sent += 1
                socket.send(json.dumps({"id": browser._sent, "method": method, "params": params}))
                while True:
                    answer = json.loads(socket.recv(timeout=20))
                    if answer.get("id") == browser._sent:
                        return answer["result"]
            target = ask("Target.createTarget", url="about:blank")["targetId"]
            session = ask("Target.attachToTarget", targetId=target, flatten=True)["sessionId"]
            yield Page(socket, session)
            ask("Browser.close")
        process.wait(60)
    finally:
        if process.poll() is None:
            _end(process)


__all__ = ["Page", "opened", "program"]
