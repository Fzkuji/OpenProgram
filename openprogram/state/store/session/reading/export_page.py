"""The HTML page of an exported or shared conversation.

``export.py`` walks the conversation and removes what must not leave it; this
module only draws the turns it is given. The page is one file with its style
inside, and the pictures of an export, and no script: it opens anywhere, follows the reader's light or dark
theme, and prints. Replies are Markdown, drawn with markdown-it-py (raw HTML is
shown as text) and Pygments; what a person wrote stays as typed. A link leaves
the page only for ``http``, ``https`` and ``mailto``; an image from another
site becomes a link to it, so opening the page asks no other server for anything.
"""
from __future__ import annotations

import html
import re
import time
from functools import lru_cache
from typing import Any, Callable
from urllib.parse import unquote

from openprogram.state.messages.call_state import WORDS as STATE_WORDS

#: The address of a file the page has beside it, by the path the conversation names, and the name of an
#: attachment as a second argument; ``""`` when it is left out.
FileAddress = Callable[..., str]

def no_files(_path: str, _name: str = "") -> str:
    """A page with no file beside it."""
    return ""


_OUTSIDE = re.compile(r"(?i)^(https?://|mailto:)")
_PICTURES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".avif", ".svg")
#: A code block above this many characters is shown without colours.
_MAX_COLOURED = 100_000

_WORDS: dict[str, dict[str, str]] = {
    "en": {
        "lang": "en", "user": "You", "assistant": "Assistant", "thinking": "Thinking", "call": "Tool call",
        "arguments": "Arguments", "result": "Result", "messages": "messages",
        "session": "Session", "exported": "exported", "shared": "shared", "image": "Image", "steer": "Added while it worked",
        "compaction summary": "Summary of earlier messages",
    },
    "zh": {
        "lang": "zh-CN", "user": "用户", "assistant": "助手", "thinking": "思考", "call": "工具调用",
        "arguments": "参数", "result": "结果", "messages": "条消息",
        "session": "对话", "exported": "导出于", "shared": "分享于", "image": "图片", "steer": "运行中补充",
        "compaction summary": "较早消息的摘要",
    },
}

_STYLE = """
:root {
  color-scheme: light dark;
  --bg: #ffffff; --fg: #1a1a1a; --muted: #6b7280; --border: #e5e7eb;
  --panel: #f6f7f9; --accent: #2563eb; --error: #b91c1c;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #16181d; --fg: #e6e6e6; --muted: #9aa0aa; --border: #2c3038;
    --panel: #1f232a; --accent: #7aa2f7; --error: #f87171;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0 auto; padding: 2rem 1.25rem; max-width: 52rem;
  background: var(--bg); color: var(--fg); line-height: 1.6; overflow-wrap: anywhere;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial,
               "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif;
}
h1.title { font-size: 1.6rem; margin: 0 0 .5rem; }
.meta { color: var(--muted); font-size: .85rem; margin-bottom: 2rem; }
.meta code { background: var(--panel); padding: .1rem .35rem; border-radius: 4px; }
.turn { border-top: 1px solid var(--border); padding: 1.25rem 0; }
.turn-head { display: flex; gap: .6rem; align-items: baseline; font-size: .8rem; color: var(--muted); margin-bottom: .5rem; }
.role { font-weight: 600; color: var(--accent); }
.typed { white-space: pre-wrap; }
.content > :first-child { margin-top: 0; }
.content > :last-child { margin-bottom: 0; }
.content img { max-width: 100%; height: auto; border-radius: 6px; }
.content a { color: var(--accent); }
.content code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
.content :not(pre) > code { background: var(--panel); padding: .1rem .3rem; border-radius: 4px; font-size: .88em; }
.content pre { background: var(--panel); border: 1px solid var(--border); border-radius: 6px; padding: .75rem; overflow-x: auto; font-size: .82rem; line-height: 1.5; overflow-wrap: normal; }
.content table { border-collapse: collapse; display: block; overflow-x: auto; }
.content th, .content td { border: 1px solid var(--border); padding: .35rem .6rem; text-align: left; }
.content blockquote { margin: 0; padding-left: 1rem; border-left: 3px solid var(--border); color: var(--muted); }
details { margin: .85rem 0; border: 1px solid var(--border); border-radius: 6px; background: var(--panel); padding: .5rem .75rem; }
summary { cursor: pointer; font-size: .82rem; color: var(--muted); }
summary code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; color: var(--fg); }
details[open] > summary { margin-bottom: .4rem; }
details .typed { font-size: .9rem; color: var(--muted); }
details pre {
  margin: .4rem 0 0; padding: .5rem; overflow-x: auto; background: var(--bg); border-radius: 4px;
  font-size: .8rem; white-space: pre-wrap;
}
.failed { color: var(--error); }
.label { font-size: .72rem; color: var(--muted); margin-top: .45rem; }
.files { display: flex; flex-wrap: wrap; gap: .5rem; margin-top: .75rem; }
.files img { max-width: 100%; max-height: 28rem; border-radius: 6px; border: 1px solid var(--border); display: block; }
.file { border: 1px solid var(--border); border-radius: 6px; padding: .25rem .6rem; font-size: .82rem; color: var(--fg); text-decoration: none; background: var(--panel); }
a.file { color: var(--accent); }
@media print {
  body { max-width: none; padding: 0; font-size: 10.5pt; }
  .content pre, details pre { white-space: pre-wrap; overflow-wrap: anywhere; }
  .turn-head { break-after: avoid; }
  .files img, .content img, tr { break-inside: avoid; }
}
"""


def words(language: str) -> dict[str, str]:
    language = "zh" if str(language or "").lower().startswith("zh") else "en"
    return {**_WORDS[language], **STATE_WORDS[language]}


@lru_cache(maxsize=1)
def _code_style() -> str:
    from pygments.formatters import HtmlFormatter

    light = HtmlFormatter(style="default").get_style_defs(".content pre")
    dark = HtmlFormatter(style="github-dark").get_style_defs(".content pre")

    def tokens(rules: str) -> str:
        # The block's own colours are the page's; only the tokens' are taken.
        return "\n".join(line for line in rules.splitlines() if re.match(r"\.content pre \.\w+ \{", line))

    return f"{tokens(light)}\n@media (prefers-color-scheme: dark) {{\n{tokens(dark)}\n}}\n"


def _coloured(code: str, language: str, _attributes: str) -> str:
    """The inside of a code block; ``""`` makes the renderer write it as it is."""
    name = (language or "").strip().lower()
    if not name or len(code) > _MAX_COLOURED:
        return ""
    from pygments import highlight
    from pygments.formatters import HtmlFormatter
    from pygments.lexers import get_lexer_by_name
    from pygments.util import ClassNotFound

    try:
        lexer = get_lexer_by_name(name, stripnl=False)
    except ClassNotFound:
        return ""
    return highlight(code, lexer, HtmlFormatter(nowrap=True))


@lru_cache(maxsize=1)
def _markdown():
    from markdown_it import MarkdownIt

    parser = MarkdownIt("commonmark", {"html": False, "breaks": True, "highlight": _coloured}).enable(["table", "strikethrough"])
    # Every address is kept here and judged in _inline, which knows the files of the page.
    parser.validateLink = lambda _url: True  # type: ignore[method-assign]
    return parser


def _local(address: str, file_address: FileAddress) -> str:
    """A path of the computer the conversation ran on, as an address of the page."""
    path = unquote(address.partition("#")[0])
    if path.lower().startswith("file://"):
        path = path[7:]
        if re.match(r"^/[A-Za-z]:[/\\]", path):
            path = path[1:]
    return file_address(path) or file_address(re.sub(r":\d+(?::\d+)?$", "", path))


def _inline(children: list, file_address: FileAddress, image_word: str) -> list:
    from markdown_it.token import Token

    out: list = []
    dropped: list[bool] = []
    for token in children:
        if token.type == "link_open":
            address = str(token.attrGet("href") or "")
            target = address if _OUTSIDE.match(address) else _local(address, file_address)
            if target.startswith("data:"):
                target = ""  # a browser opens no such address from a link
            dropped.append(not target)
            if target:
                token.attrSet("href", target)
                token.attrSet("target", "_blank")
                token.attrSet("rel", "noopener noreferrer")
                out.append(token)
        elif token.type == "link_close":
            if not (dropped and dropped.pop()):
                out.append(token)
        elif token.type == "image":
            address = str(token.attrGet("src") or "")
            inside = "" if _OUTSIDE.match(address) else _local(address, file_address)
            if inside:
                token.attrSet("src", inside)
                out.append(token)
                continue
            text = Token("text", "", 0, content=f"[{image_word}: {token.content or address.rpartition('/')[2]}]")
            if _OUTSIDE.match(address) and not dropped:
                opened = Token("link_open", "a", 1, attrs={"href": address, "target": "_blank", "rel": "noopener noreferrer"})
                out.extend([opened, text, Token("link_close", "a", -1)])
            else:
                out.append(text)
        else:
            out.append(token)
    return out


def markdown_html(source: str, file_address: FileAddress = no_files, image_word: str = "Image") -> str:
    """A reply's Markdown as HTML that names no other server and runs nothing."""
    parser = _markdown()
    tokens = parser.parse(source)
    for token in tokens:
        if token.type == "inline" and token.children:
            token.children = _inline(token.children, file_address, image_word)
    return parser.renderer.render(tokens, parser.options, {})


def _call(call: dict[str, str], say: dict[str, str], opened: str) -> str:
    esc = html.escape
    parts = [f'<details class="call"{opened}><summary>{esc(say["call"])} <code>{esc(call["name"])}</code> · '
             f'<span{" class=\"failed\"" if call["status"] == "failed" else ""}>{esc(say[call["status"]])}</span></summary>']
    if call["args"]:
        parts.append(f'<div class="label">{esc(say["arguments"])}</div><pre>{esc(call["args"])}</pre>')
    if call["result"]:
        parts.append(f'<div class="label">{esc(say["result"])}</div><pre>{esc(call["result"])}</pre>')
    parts.append("</details>")
    return "".join(parts)


def _files(files: list[dict[str, str]]) -> str:
    esc = html.escape
    out = []
    for file in files:
        name, address = esc(file["name"]), esc(file.get("address") or "", quote=True)
        if address.startswith("data:"):
            out.append(f'<img src="{address}" alt="{name}">')
        elif address and file["name"].lower().endswith(_PICTURES):
            out.append(f'<a href="{address}" target="_blank" rel="noopener"><img src="{address}" alt="{name}"></a>')
        elif address:
            out.append(f'<a class="file" href="{address}" target="_blank" rel="noopener">{name}</a>')
        else:
            out.append(f'<span class="file">{name}</span>')
    return f'<div class="files">{"".join(out)}</div>' if out else ""


def render_page(
    title: str,
    turns: list[dict[str, Any]],
    *,
    session_id: str = "",
    language: str = "en",
    opened: bool = False,
    file_address: FileAddress = no_files,
) -> str:
    """The turns of ``export.collect_turns`` as one HTML document.

    ``session_id`` is named under the title when it is given. ``opened`` shows
    the insides of tool calls and thinking at once, for paper.
    """
    esc, say = html.escape, words(language)
    now = esc(time.strftime("%Y-%m-%d %H:%M"))
    about = f"{len(turns)} {esc(say['messages'])} · {esc(say['exported' if session_id else 'shared'])} {now}"
    if session_id:
        about = f"{esc(say['session'])} <code>{esc(session_id)}</code> · {about}"
    fold = " open" if opened else ""
    body: list[str] = []
    for turn in turns:
        speaker = say.get(turn["role"], turn["role"])
        stamp = f'<span class="time">{esc(turn["timestamp"])}</span>' if turn["timestamp"] else ""
        body.append(f'<section class="turn" id="m{turn["index"]}"><div class="turn-head"><span class="role">{esc(speaker)}</span>'
                    f'<span>#{turn["index"]}</span>{stamp}</div>')
        for part in turn["parts"]:
            if part["kind"] == "text":
                body.append('<div class="content">'
                            f'{markdown_html(part["text"], file_address, say["image"])}</div>')
            elif part["kind"] == "typed":
                body.append(f'<div class="typed">{esc(part["text"])}</div>')
            elif part["kind"] == "thinking":
                body.append(f'<details class="thinking"{fold}><summary>{esc(say["thinking"])}</summary>'
                            f'<div class="typed">{esc(part["text"])}</div></details>')
            elif part["kind"] == "steer":
                body.append(f'<blockquote class="typed"><span class="label">{esc(say["steer"])}</span>\n{esc(part["text"])}</blockquote>')
            else:
                body.append(_call(part["call"], say, fold))
        body.append(_files(turn["files"]))
        body.append("</section>")
    drawn = "\n".join(piece for piece in body if piece)
    code = _code_style() if '<pre><code class="language-' in drawn else ""
    return "\n".join([
        "<!DOCTYPE html>", f'<html lang="{say["lang"]}">', "<head>", '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">', '<meta name="robots" content="noindex">',
        f"<title>{esc(title or session_id)}</title>", f"<style>{_STYLE}{code}</style>", "</head>", "<body>",
        f'<h1 class="title">{esc(title or session_id)}</h1>', f'<div class="meta">{about}</div>', drawn, "</body>", "</html>", "",
    ])


__all__ = ["FileAddress", "markdown_html", "no_files", "render_page", "words"]
