"""A research report as a web page, a Word document, a PDF and Markdown.

Every form is made from the marked text ``report.analyse`` stores: the same
numbers, the same marks behind statements without a source, the same list of
sources. The page is drawn by the renderer of exported conversations
(``state/store/session/reading/export_page.py``), the Word document by the
scripts of the built-in ``office-files`` skill, and the PDF is the page printed
by an installed browser (``host/resources/page_pdf.py``).
"""
from __future__ import annotations

import html
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from . import ledger
from .report import CITE_CLOSE, CITE_OPEN, FIGURE, MARKS, NO_SOURCE, OWN, parser, shown_text

FORMATS = {
    "md": "text/markdown; charset=utf-8",
    "html": "text/html; charset=utf-8",
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

_WORDS = {
    "en": {
        "lang": "en", "contents": "Contents", "sources": "Sources", "others": "Read, but not cited",
        NO_SOURCE: "no source", OWN: "own conclusion", FIGURE: "figure not in the source",
        "tip" + NO_SOURCE: "The report names no source for this statement that was read.",
        "tip" + OWN: "The agent drew this conclusion itself; no source states it.",
        "tip" + FIGURE: "A figure of this statement stands in none of the sources it cites.",
        "page": "read", "file": "file", "excerpt": "read as an excerpt by the provider's search",
        "opened": "opened by the agent; its text is not known here",
        "about": "Sources cited: {sources}, read: {read}. Statements checked: {statements}, without a source: {missing}, "
                 "own conclusions: {own}, with a figure that is not in the source: {figures}.",
        "partial": "Written before the research was complete: {reason}.", "question": "Question",
    },
    "zh": {
        "lang": "zh-CN", "contents": "目录", "sources": "来源", "others": "已阅读但未引用",
        NO_SOURCE: "无来源", OWN: "自行推断", FIGURE: "来源中没有此数字",
        "tip" + NO_SOURCE: "报告没有为这句陈述给出已阅读的来源。",
        "tip" + OWN: "这是 Agent 自己得出的结论，没有来源这样表述。",
        "tip" + FIGURE: "这句陈述中的某个数字，在它引用的来源里都找不到。",
        "page": "已阅读", "file": "文件", "excerpt": "由模型服务商的搜索以摘录方式阅读",
        "opened": "Agent 打开过；这里没有它的正文",
        "about": "引用 {sources} 个来源，共阅读 {read} 个。检查了 {statements} 句陈述：{missing} 句无来源，{own} 句为自行推断，"
                 "{figures} 句含有来源中没有的数字。",
        "partial": "研究尚未完成时写成：{reason}。", "question": "问题",
    },
}
#: Why a report was written before the research was complete, by the research's ``finish``.
REASONS = {
    "person": ("the person asked for the report", "用户要求直接写报告"),
    "minutes": ("the time limit was reached", "达到时间上限"),
    "cost_usd": ("the cost limit was reached", "达到费用上限"),
    "sources": ("the limit of sources was reached", "达到来源数量上限"),
}

_STYLE = """
nav.contents { border: 1px solid var(--border); border-radius: 6px; background: var(--panel); padding: .75rem 1rem; margin-bottom: 2rem; }
nav.contents ol { list-style: none; margin: .4rem 0 0; padding: 0; }
nav.contents a { color: var(--fg); text-decoration: none; }
nav.contents .l3 { padding-left: 1.2rem; } nav.contents .l4, nav.contents .l5, nav.contents .l6 { padding-left: 2.4rem; }
a.research-cite { color: var(--accent); text-decoration: none; font-size: .8em; vertical-align: super; }
.research-mark { font-size: .72em; border: 1px solid var(--border); border-radius: 4px; padding: 0 .3rem; margin-left: .25rem; color: var(--muted); white-space: nowrap; }
.research-mark[data-mark="no_source"], .research-mark[data-mark="figure"] { color: #9a5b00; border-color: currentColor; }
ol.sources { padding-left: 0; list-style: none; } ol.sources li { margin: .45rem 0; padding-left: 2.4rem; text-indent: -2.4rem; }
ol.sources .n { display: inline-block; width: 2.4rem; text-indent: 0; color: var(--muted); }
@media (prefers-color-scheme: dark) { .research-mark[data-mark="no_source"], .research-mark[data-mark="figure"] { color: #e0a458; } }
"""
_MARK_NAMES = {NO_SOURCE: "no_source", OWN: "own", FIGURE: "figure"}


def words(language: str) -> dict[str, str]:
    return _WORDS["zh" if str(language or "").lower().startswith("zh") else "en"]


def _day(stamp: Any) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(float(stamp))) if stamp else ""


def body_html(report: dict, language: str = "en") -> str:
    """The report's text as HTML that names no other server and runs nothing; citations lead to ``#source-N``."""
    from openprogram.state.store.session.reading.export_page import markdown_html

    say = words(language)
    count = iter(report.get("headings") or [])

    def heading(match: re.Match) -> str:
        entry = next(count, None)
        return f'<h{match[1]} id="{html.escape(entry["id"], quote=True)}">' if entry else match.group()

    def mark(match: re.Match) -> str:
        if match[1]:
            return f'<a class="research-cite" href="#source-{match[1]}" data-source="{match[1]}">[{match[1]}]</a>'
        sign = match.group()
        return (f'<span class="research-mark" data-mark="{_MARK_NAMES[sign]}" data-tip="{html.escape(say["tip" + sign], quote=True)}">'
                f'{html.escape(say[sign])}</span>')

    return MARKS.sub(mark, re.sub(r"<h([1-6])>", heading, markdown_html(report["text"])))


def about(report: dict, language: str = "en") -> str:
    """How many sources and statements the report has, and why it is partial if it is."""
    say = words(language)
    text = say["about"].format(
        sources=len(report.get("cited") or []), read=len(report.get("sources") or []), statements=report.get("statements") or 0,
        missing=report.get("unsourced_count") or 0, own=report.get("own_count") or 0, figures=report.get("figures_count") or 0)
    reason = REASONS.get(str(report.get("partial") or ""))
    return f"{say['partial'].format(reason=reason[1 if say['lang'] != 'en' else 0])} {text}" if reason else text


def numbered(report: dict) -> tuple[list[dict], list[dict]]:
    """The cited sources with their numbers, and those that were read and not cited."""
    by_number = {source["n"]: source for source in report.get("sources") or []}
    cited = [{**by_number[n], "k": k} for k, n in enumerate(report.get("cited") or [], 1) if n in by_number]
    held = {source["n"] for source in cited}
    return cited, [source for source in report.get("sources") or [] if source["n"] not in held]


def _is_web(address: str) -> bool:
    return bool(re.match(r"(?i)https?://", address))


def _shown_address(source: dict) -> str:
    """The address as an exported file names it: a file of this computer without its folder, an attached one by its own name."""
    if _is_web(source["address"]):
        return source["address"]
    name = ledger.name_of(source["address"])
    return source.get("title") or name if re.fullmatch(r"[0-9a-f]{64}(\.\w+)?", name) else name


def _source_line(source: dict, say: dict[str, str]) -> str:
    kind = say[source.get("kind") if source.get("kind") in ledger.KINDS else "page"]
    return f"{kind}, {_day(source.get('read_at'))}" if source.get("read_at") else kind


def page(report: dict, language: str = "en") -> str:
    """The report as one HTML document with its style inside and no script."""
    from openprogram.state.store.session.reading import export_page

    esc, say = html.escape, words(language)
    cited, others = numbered(report)
    parts = [f'<h1 class="title">{esc(report["title"])}</h1>',
             f'<div class="meta">{esc(_day(report.get("created_at")))} · {esc(about(report, language))}</div>']
    outline = [entry for entry in report.get("headings") or [] if entry["level"] <= 4]
    if len(outline) > 2:
        entries = "".join(f'<li class="l{entry["level"]}"><a href="#{esc(entry["id"], quote=True)}">{esc(entry["text"])}</a></li>'
                          for entry in outline)
        parts.append(f'<nav class="contents"><strong>{esc(say["contents"])}</strong><ol>{entries}</ol></nav>')
    parts.append(f'<div class="content">{body_html(report, language)}</div>')

    def entry(source: dict, number: str) -> str:
        shown = esc(source.get("title") or ledger.name_of(source["address"]))
        address = _shown_address(source)
        where = (f'<a href="{esc(address, quote=True)}" target="_blank" rel="noopener noreferrer">{esc(address)}</a>'
                 if _is_web(address) else f"<code>{esc(address)}</code>")
        mark = f' id="source-{number}"' if number else ""
        return f'<li{mark}><span class="n">{f"[{number}]" if number else "·"}</span>{shown} — {where} ({esc(_source_line(source, say))})</li>'

    if cited:
        parts.append(f'<div class="content"><h2>{esc(say["sources"])}</h2><ol class="sources">'
                     + "".join(entry(source, str(source["k"])) for source in cited) + "</ol></div>")
    if others:
        parts.append(f'<div class="content"><h2>{esc(say["others"])}</h2><ol class="sources">'
                     + "".join(entry(source, "") for source in others) + "</ol></div>")
    drawn = "\n".join(parts)
    code = export_page._code_style() if '<pre><code class="language-' in drawn else ""  # noqa: SLF001 - the same pages
    return "\n".join(["<!DOCTYPE html>", f'<html lang="{say["lang"]}">', "<head>", '<meta charset="utf-8">',
                      '<meta name="viewport" content="width=device-width, initial-scale=1">',
                      f"<title>{esc(report['title'])}</title>", f"<style>{export_page._STYLE}{code}{_STYLE}</style>",  # noqa: SLF001
                      "</head>", "<body>", drawn, "</body>", "</html>", ""])


def markdown(report: dict, language: str = "en") -> str:
    """The report as Markdown; a citation links to its source."""
    say = words(language)
    cited, others = numbered(report)
    by_k = {str(source["k"]): source for source in cited}

    def mark(match: re.Match) -> str:
        if not match[1]:
            return f" *({say[match.group()]})*"
        address = by_k[match[1]]["address"] if match[1] in by_k else ""
        return f"[\\[{match[1]}\\]]({_quoted(address)})" if _is_web(address) else f"\\[{match[1]}\\]"

    lines = [f"# {report['title']}", "", f"*{_day(report.get('created_at'))} · {about(report, language)}*", "",
             MARKS.sub(mark, report["text"]).strip(), ""]
    for heading, sources in ((say["sources"], cited), (say["others"], others)):
        if sources:
            lines += [f"## {heading}", ""]
            for source in sources:
                title = re.sub(r"([\\\[\]*_`<>])", r"\\\1", source.get("title") or ledger.name_of(source["address"]))
                address = _shown_address(source)
                where = f"<{address}>" if _is_web(address) else f"`{address}`"
                number = f"{source['k']}." if source.get("k") else "-"
                lines.append(f"{number} {title} — {where} ({_source_line(source, say)})")
            lines.append("")
    return "\n".join(lines)


def _quoted(address: str) -> str:
    return address.replace("(", "%28").replace(")", "%29").replace(" ", "%20")


# ── Word ──────────────────────────────────────────────────────────────────

_loading = threading.Lock()
_word: ModuleType | None = None


def _word_scripts() -> ModuleType:
    """The Word writer of the ``office-files`` skill. Its scripts import each other by plain names,
    so they are loaded here without a place in ``sys.path``."""
    global _word
    from openprogram.extensions.skills.loader import BUILTIN_DIR

    with _loading:
        if _word is None:
            folder = BUILTIN_DIR / "office-files" / "scripts"
            before = sys.modules.get("ooxml")
            loaded = {}
            try:
                for name in ("ooxml", "word"):
                    module = ModuleType(name)
                    path = folder / f"{name}.py"
                    module.__file__ = str(path)
                    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module.__dict__)  # noqa: S102 - our own file
                    loaded[name] = module
                    if name == "ooxml":
                        sys.modules["ooxml"] = module
            finally:
                if before is None:
                    sys.modules.pop("ooxml", None)
                else:
                    sys.modules["ooxml"] = before
            _word = loaded["word"]
        return _word


def _word_inline(children: list | None, say: dict[str, str]) -> str:
    """A block's text in the few signs the Word writer reads."""
    out: list[str] = []
    links: list[str] = []
    for token in children or []:
        kind = token.type
        if kind == "text":
            out.append(token.content)
        elif kind in ("softbreak", "hardbreak"):
            out.append("\n")
        elif kind == "code_inline":
            out.append(f"`{token.content}`" if token.content and "`" not in token.content else token.content)
        elif kind in ("strong_open", "strong_close"):
            out.append("**")
        elif kind in ("em_open", "em_close"):
            out.append("*")
        elif kind == "link_open":
            address = str(token.attrGet("href") or "")
            links.append(_quoted(address) if _is_web(address) else "")
            out.append("[" if links[-1] else "")
        elif kind == "link_close":
            address = links.pop() if links else ""
            out.append(f"]({address})" if address else "")
        elif kind == "image":
            out.append(token.content or "")
    text = "".join(out)
    return MARKS.sub(lambda match: f"[{match[1]}]" if match[1] else f" *({say[match.group()]})*", text)


def write_docx(report: dict, path: str | Path, language: str = "en") -> None:
    say = words(language)
    chinese = say["lang"] != "en"
    doc = _word_scripts().Document(report["title"], language="zh-CN" if chinese else "en-US")
    doc.running(header=report["title"][:80])
    doc.title(report["title"], _day(report.get("created_at")))
    doc.text(about(report, language), plain=True)
    if len(report.get("headings") or []) > 5:
        doc.contents(say["contents"])
    tokens = parser().parse(report["text"])
    levels = [entry["level"] for entry in report.get("headings") or []]
    top = min(levels, default=1)
    lists: list[str] = []
    items: list[tuple[str, int]] = []
    rows: list[list[str]] = []
    quote = 0

    def flush() -> None:
        if items:
            (doc.numbers if lists and lists[0] == "ordered" else doc.bullets)(list(items))
            items.clear()

    for at, token in enumerate(tokens):
        kind = token.type
        if kind in ("bullet_list_open", "ordered_list_open"):
            if not lists:
                flush()
            lists.append("ordered" if kind.startswith("ordered") else "bullet")
        elif kind in ("bullet_list_close", "ordered_list_close"):
            if len(lists) == 1:
                flush()
            lists.pop()
        elif kind == "blockquote_open":
            quote += 1
        elif kind == "blockquote_close":
            quote -= 1
        elif kind in ("fence", "code_block"):
            flush()
            doc.code(token.content.rstrip("\n"))
        elif kind == "table_open":
            flush()
            rows = []
        elif kind == "tr_open":
            rows.append([])
        elif kind == "table_close":
            if rows:
                doc.table(rows)
        elif kind == "inline":
            text, opener = _word_inline(token.children, say), tokens[at - 1].type
            if opener == "heading_open":
                doc.heading(text, min(4, int(tokens[at - 1].tag[1]) - top + 1))
            elif opener in ("th_open", "td_open"):
                rows[-1].append(text)
            elif lists:
                items.append((text, min(2, len(lists) - 1)))
            elif quote:
                doc.quote(text)
            else:
                doc.text(text)
    cited, others = numbered(report)
    for heading, sources in ((say["sources"], cited), (say["others"], others)):
        if sources:
            doc.heading(heading)
        for source in sources:
            address = _shown_address(source)
            title = re.sub(r"[*`\[\]]", "", source.get("title") or ledger.name_of(source["address"]))
            where = f"[{address}]({_quoted(address)})" if _is_web(address) else address
            number = f"[{source['k']}] " if source.get("k") else ""
            doc.text(f"{number}{title} — {where} ({_source_line(source, say)})")
    doc.save(path)


def export(report: dict, form: str, language: str = "en") -> bytes:
    """The report in one of :data:`FORMATS`. A PDF raises ``page_pdf.NoBrowser`` where nothing can print it."""
    if form == "md":
        return markdown(report, language).encode("utf-8")
    if form == "html":
        return page(report, language).encode("utf-8")
    if form == "pdf":
        from openprogram.host.resources.page_pdf import print_pdf

        return print_pdf(page(report, language))
    if form == "docx":
        with tempfile.TemporaryDirectory(prefix="openprogram-research-", ignore_cleanup_errors=True) as folder:
            path = Path(folder, "report.docx")
            write_docx(report, path, language)
            return path.read_bytes()
    raise ValueError(f"format must be one of {', '.join(FORMATS)}")


def file_name(report: dict, form: str) -> str:
    """A name any file system takes, made from the title."""
    stem = re.sub(r"[\\/:*?\"<>|\x00-\x1f]+", " ", shown_text(report.get("title") or "")).strip(" .")
    return f"{' '.join(stem.split())[:80].strip(' .') or 'research'}.{form}"


__all__ = ["CITE_CLOSE", "CITE_OPEN", "FORMATS", "REASONS", "about", "body_html", "export", "file_name", "markdown", "numbered", "page",
           "words", "write_docx"]
