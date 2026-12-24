"""A web page whose text changed.

Only the text is compared, line by line, so a new advertisement script or a
changed style starts nothing. The page is read without a browser and without
the user's sign-ins; one that shows its text only with JavaScript is refused
with that reason.
"""
from __future__ import annotations

import difflib
import hashlib
from typing import Any

from . import Item, Reading, SourceError, cut, fits, one_line
from ._html import text_of

CONSUMER = "runtime.event_source.page"
_MOST_TEXT = 200_000
_LEAST_TEXT = 40
_AGENT = "Mozilla/5.0 (compatible; OpenProgram; +https://github.com/Fzkuji/OpenProgram)"


def fetch(url: str, *, accept: str) -> tuple[str, bytes, str]:
    """(content type, body, final address) of a GET, or :class:`SourceError`."""
    import httpx

    from openprogram.host.security.safe_http import safe_client
    from openprogram.host.security.url_policy import URLPolicyError

    try:
        with safe_client(CONSUMER) as client:
            answer = client.get(url, headers={"User-Agent": _AGENT, "Accept": accept}, timeout=30.0)
            answer.raise_for_status()
            return answer.headers.get("content-type", "").lower(), answer.content, str(answer.url)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        raise SourceError(f"The server answered with HTTP {code}.", f"服务器返回 HTTP {code}。") from exc
    except httpx.TimeoutException as exc:
        raise SourceError("The server did not answer in time.", "服务器没有及时响应。") from exc
    except httpx.HTTPError as exc:
        raise SourceError("The server could not be reached.", "无法连接到服务器。") from exc
    except URLPolicyError as exc:
        raise SourceError(f"The address cannot be used ({exc.reason}).", f"无法使用该地址（{exc.reason}）。") from exc


def decoded(kind: str, body: bytes) -> str:
    charset = kind.partition("charset=")[2].split(";")[0].strip(" \"'")
    if not charset and "html" in kind:
        head = body[:2048].lower()
        at = head.find(b"charset=")
        if at >= 0:
            charset = head[at + 8:at + 40].split(b">")[0].strip(b" \"'/;").split(b'"')[0].decode("ascii", "ignore")
    try:
        return body.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _read(event: dict[str, Any]) -> tuple[str, str]:
    kind, body, _final = fetch(event["url"], accept="text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5")
    if not any(word in kind for word in ("html", "text", "json", "xml")) and kind:
        raise SourceError(f"The address leads to a file ({one_line(kind, 40)}), not to a page.",
                          f"该地址是一个文件（{one_line(kind, 40)}），不是网页。")
    text = decoded(kind, body)
    title = ""
    if "html" in kind or text.lstrip()[:1] == "<" and "xml" not in kind:
        title, text = text_of(text)
    if len(text) < _LEAST_TEXT and "html" in kind:
        raise SourceError("The page shows its text only in a browser, so its changes cannot be seen this way.",
                          "该网页只有在浏览器中才会显示文字，因此无法用这种方式看到它的变化。")
    return title or event["url"], text[:_MOST_TEXT]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check(event: dict[str, Any], seen: Any, now: float) -> Reading:
    title, text = _read(event)
    # The number of the change: a page that turns back to an earlier text has changed again.
    number = int(seen.get("number") or 0) if isinstance(seen, dict) else 0
    kept = {"digest": _digest(text), "text": text, "number": number}
    if not isinstance(seen, dict):
        return Reading(seen=kept, note=(f"Compared from now on: {one_line(title, 80)}", f"从现在起比较：{one_line(title, 80)}"))
    if seen.get("digest") == kept["digest"]:
        return Reading(seen=seen)
    kept["number"] = number + 1
    reading = Reading(seen=kept)
    changed = [line for line in difflib.unified_diff(
        str(seen.get("text") or "").splitlines(), text.splitlines(), "previous check", "this check", lineterm="", n=1)
        if not line.startswith(("---", "+++", "@@"))]
    different = [line for line in changed if line[:1] in "+-" and line[1:].strip()]
    if not different:
        return reading
    if not fits(event.get("contains") or "", "\n".join(different)):
        reading.passed_over.append((title, f"no changed line has {event['contains']}", f"变化的行中没有 {event['contains']}"))
        return reading
    reading.items.append(Item(
        key=f"{kept['number']}:{kept['digest']}", title=one_line(f"{title}: {different[0][1:].strip()}"), at=now,
        text=f"Web page: {event['url']}\nTitle: {title}\nWhat changed (- before, + now):\n" + cut("\n".join(changed), 6000)))
    return reading


def newest(event: dict[str, Any], now: float) -> Reading:
    title, text = _read(event)
    return Reading(
        items=[Item(key=_digest(text), title=one_line(title), at=now,
                    text=f"Web page: {event['url']}\nTitle: {title}\nText of the page now:\n" + cut(text, 6000))],
        note=("The page can be read. The task starts when its text changes.", "可以读取该网页。它的文字变化时任务会启动。"))


__all__ = ["CONSUMER", "check", "decoded", "fetch", "newest"]
