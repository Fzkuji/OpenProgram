"""web_fetch tool — pull a URL and return its readable contents.

* HTML → Markdown without the page's navigation (``_page_text``).
* PDF → its text page by page, as ``read`` gives that of a file.
* JSON / plain text / markdown → passed through verbatim.
* Everything else (images, binary) → an error that names the content type.

A page may have 5 MB, as in opencode and Claude Code, and a PDF 32 MB; the
timeout is 30 s by default. Spoofed Chrome UA because plenty of sites 403
non-browser UAs for no good reason; if the target Cloudflare-challenges us we
retry once with an honest UA through the same managed client.

The tool returns STR even on error. Agents can read ``"Error: …"`` and react;
raising makes the tool loop abort the turn.
"""

from __future__ import annotations

from typing import Any

from openprogram.host.security.url_policy import URLPolicyError, normalize_origin
from openprogram.programs.tools.web._owner_fetch import owner_open
from openprogram.programs.tools.web._page_text import page_markdown, page_source
from openprogram.programs._authoring.helpers import read_bool_param, read_int_param, read_string_param
from openprogram.programs._host.runtime import ToolReturn, function
from openprogram.runtime.permissions import tool_profiles
from openprogram.runtime.security.injection import format_untrusted_warning

NAME = "web_fetch"

# 5 MB mirrors opencode. Plenty for text-heavy pages; HTML that pushes
# past this is usually an attack surface (giant payloads, redirect bombs)
# we'd rather truncate than crash on.
MAX_BYTES = 5 * 1024 * 1024
# Papers with pictures are larger. The client's own limit is just above it
# (``safe_http``: ``tool.web_fetch``).
MAX_PDF_BYTES = 32 * 1024 * 1024 - 1

# 30 s is a reasonable "one slow server" ceiling. Raised to 120 s max via
# the tool arg. Below 5 s and you'll miss plenty of legitimate sites.
DEFAULT_TIMEOUT = 30.0
MAX_TIMEOUT = 120.0

DEFAULT_MAX_CHARS = 50_000
# How much a result may weigh; what is over it is kept in a file. The pages of a PDF end before it.
RESULT_WEIGHT = 7_500

# Spoofed UA — same reasoning as opencode / claude-code: too many sites
# reject "python-requests" or empty UAs despite their robots.txt being
# perfectly fine. If Cloudflare challenges us we retry with our real UA
# (see _fetch_with_cf_fallback).
CHROME_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)
HONEST_UA = "openprogram-web-fetch/1.0"

# Appended to policy refusals so the model can tell the user what to change.
# What the address checks of ``security.outbound_url.model_tools`` refuse. Any
# other URLPolicyError is a malformed URL and goes back as an ordinary error.
_ADDRESS_BLOCKS = {
    "NON_GLOBAL_ADDRESS": "the host is local or resolves to a private, loopback or reserved address",
    "METADATA_ADDRESS": "the host is a cloud metadata endpoint",
    "PORT_FORBIDDEN": "the port is not one model tools may use",
    "METHOD_FORBIDDEN": "the HTTP method is not one model tools may use",
}


DESCRIPTION = (
    "Fetch a web page or a PDF and return its readable text. Follows "
    "redirects, handles gzip. `format=markdown` (default) keeps headings, "
    "lists, links and code and leaves out navigation, `format=text` is plain "
    "text, `format=html` the raw HTML. A PDF is returned page by page: "
    "`offset` is the page to start from. JSON, text and Markdown are returned "
    "as-is. For an image use `image_analyze`.\n"
    "\n"
    "Use this when you already know which URL to read. Use `web_search` "
    "first if you only have a question and need to discover URLs."
)


SPEC: dict[str, Any] = {
    "name": NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "Absolute http:// or https:// URL to fetch.",
            },
            "format": {
                "type": "string",
                "enum": ["markdown", "text", "html"],
                "description": "Output format. markdown (default) keeps headings, lists, links and code; text strips all structure; html returns the raw body.",
            },
            "max_chars": {
                "type": "integer",
                "description": f"Truncate returned text to this many characters (default {DEFAULT_MAX_CHARS}). A truncation note is appended when truncation occurs. A PDF ends at a whole page.",
            },
            "offset": {
                "type": "integer",
                "description": "For a PDF: the first page to return, from 1 (default).",
            },
            "timeout": {
                "type": "number",
                "description": f"Request timeout in seconds (default {DEFAULT_TIMEOUT}, max {MAX_TIMEOUT}).",
            },
            "include_links": {
                "type": "boolean",
                "description": "When format=markdown, keep <a href> URLs inline as [text](url). Default true.",
            },
        },
        "required": ["url"],
    },
}


def _headers(ua: str) -> dict[str, str]:
    return {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.9,text/plain;q=0.8,*/*;q=0.5",
        "Accept-Language": "en-US,en;q=0.9",
    }


def _fetch_with_cf_fallback(
    url: str, timeout: float, *, owner: bool | None = None,
) -> tuple[str, str, bytes, bool]:
    """Fetch ``url`` trying Chrome UA first, honest UA on Cloudflare 403.

    Cloudflare emits ``cf-mitigated: challenge`` for bot-challenged
    responses. If we see that with a 403, retry once with our honest UA
    — being transparent is the right move when the spoof doesn't buy us
    anything anyway. ``owner`` says whether private addresses are allowed,
    where no turn does: the owner added the address to a knowledge collection.
    """
    # Imported at the first request: the HTTP client takes 0.06 s to import,
    # and this module is loaded with the Programs by every command.
    from openprogram.host.security.safe_http import safe_client

    unlimited = owner_open() if owner is None else owner
    client_context = safe_client("tool.web_fetch.owner") if unlimited else safe_client("tool.web_fetch")
    with client_context as client:
        for ua in (CHROME_UA, HONEST_UA):
            body = bytearray()
            final_url = url
            content_type = ""
            try:
                with client.stream(
                    "GET", url, headers=_headers(ua), timeout=timeout
                ) as response:
                    final_url = str(response.url)
                    content_type = response.headers.get(
                        "Content-Type", ""
                    ).lower()
                    if (
                        response.status_code == 403
                        and response.headers.get("cf-mitigated", "").lower()
                        == "challenge"
                        and ua == CHROME_UA
                    ):
                        continue
                    response.raise_for_status()
                    truncated = False
                    most = MAX_PDF_BYTES if "pdf" in content_type else MAX_BYTES
                    for chunk in response.iter_bytes(chunk_size=64 * 1024):
                        if not body and is_pdf(content_type, chunk):
                            most = MAX_PDF_BYTES
                        remaining = most - len(body)
                        if len(chunk) > remaining:
                            body.extend(chunk[:remaining])
                            truncated = True
                            break
                        body.extend(chunk)
                    return final_url, content_type, bytes(body), truncated
            except URLPolicyError as exc:
                if exc.reason == "BODY_TOO_LARGE":
                    return final_url, content_type, bytes(body), True
                raise
    raise RuntimeError("Cloudflare retry did not return a response")


def is_pdf(content_type: str, body: bytes) -> bool:
    """Whether a response is a PDF: many servers call one a stream of bytes."""
    return "pdf" in content_type or body.startswith(b"%PDF-")


def _truncate(text: str, max_chars: int) -> str:
    max_chars = max(1, int(max_chars))
    if len(text) <= max_chars:
        return text
    head = text[:max_chars]
    remaining = len(text) - max_chars
    return f"{head}\n\n…[truncated {remaining:,} chars; `max_chars={len(text)}` returns all of it]"


def execute(
    url: str | None = None,
    format: str = "markdown",
    max_chars: int | None = None,
    timeout: float | None = None,
    include_links: bool = True,
    **kw: Any,
) -> str:
    # Tolerate model-side camelCase / title-case variants
    if url is None:
        url = read_string_param(kw, "url", "Url", "URL")
    fmt = read_string_param(kw, "format", default=format) or format
    default_max = DEFAULT_MAX_CHARS if max_chars is None else max_chars
    max_chars = max(1, read_int_param(kw, "max_chars", "maxChars", default=default_max) or DEFAULT_MAX_CHARS)
    timeout_val = float(
        read_int_param(kw, "timeout", "Timeout") or (timeout if timeout is not None else DEFAULT_TIMEOUT)
    )
    offset = max(1, read_int_param(kw, "offset", "page", default=1) or 1)
    include_links_val = read_bool_param(kw, "include_links", "includeLinks", default=include_links)

    if not url:
        return "Error: `url` is required."
    if not isinstance(url, str):
        return f"Error: `url` must be a string, got {type(url).__name__}."
    timeout_val = max(1.0, min(timeout_val, MAX_TIMEOUT))
    fmt_norm = (fmt or "markdown").lower()
    if fmt_norm not in ("markdown", "text", "html"):
        return f"Error: `format` must be one of markdown/text/html, got {fmt!r}."

    import httpx

    try:
        final_url, content_type, body, size_truncated = _fetch_with_cf_fallback(
            url, timeout_val
        )
    except httpx.HTTPStatusError as e:
        return f"Error: HTTP {e.response.status_code} {e.response.reason_phrase} for {normalize_origin(url)}"
    except httpx.RequestError as e:
        return (
            f"Error: network error {type(e).__name__} for {normalize_origin(url)}"
        )
    except URLPolicyError as e:
        if e.reason in _ADDRESS_BLOCKS:
            from openprogram.runtime.permissions import refusal
            raise refusal.outbound_url(f"web_fetch {e.safe_url}", _ADDRESS_BLOCKS[e.reason]) from e
        return f"Error: failed to fetch {e.safe_url}: {type(e).__name__}: {e}"
    except Exception as e:
        try:
            safe_url = normalize_origin(url)
        except URLPolicyError:
            safe_url = "<invalid-url>"
        return f"Error: failed to fetch {safe_url}: {type(e).__name__}: {e}"

    try:
        safe_source = normalize_origin(final_url)
    except URLPolicyError:
        safe_source = "url"

    if is_pdf(content_type, body):
        if size_truncated:
            return f"Error: the PDF at {safe_source} is larger than {MAX_PDF_BYTES // 1024 // 1024 + 1} MB. Download it with bash and `read` the file."
        from openprogram.programs.tools.files.read import MAX_LINES_DEFAULT, _read_pdf

        out = _read_pdf(safe_source, offset, MAX_LINES_DEFAULT, body, weight=RESULT_WEIGHT - 500,
                        max_chars=None if max_chars == DEFAULT_MAX_CHARS else max_chars)
        if out.startswith("Error"):    # What it says to do needs the file.
            return f"Error: {out.removeprefix('Error: ')} Download the PDF first."
        notice = format_untrusted_warning(out, source=f"web_fetch ({safe_source})")
        return f"{notice}# {final_url}\n(content-type: application/pdf)\n\n{out.removeprefix('# ')}"

    try:
        text, known = page_source(body, content_type)
    except Exception as e:
        return f"Error: cannot decode {safe_source}: {type(e).__name__}: {e}"

    size_note = (
        f"\n\n…[response exceeded {MAX_BYTES // 1024 // 1024} MB cap, truncated]" if size_truncated else ""
    )

    # Route by content type
    is_html = "html" in content_type or "<html" in text[:512].lower()
    title = ""
    if is_html:
        out = text
        if fmt_norm != "html":
            title, out = page_markdown(text, base=final_url, links=include_links_val, markdown=fmt_norm == "markdown")
    elif "json" in content_type or content_type.startswith("text/") or "xml" in content_type or not content_type:
        out = text
    else:
        return (
            f"Error: unsupported Content-Type {content_type!r} for {safe_source}. "
            "Use `image_analyze` for images."
        )

    notice = format_untrusted_warning(f"{title}\n{out}", source=f"web_fetch ({safe_source})")
    header = f"# {final_url}\n(content-type: {content_type or 'unknown'})\n"
    if title:
        header += f"Title: {title}\n"
    if not known:
        header += "(The page names no encoding and it could not be recognized: characters shown as \ufffd are not known.)\n"
    return f"{notice}{header}\n{_truncate(out, max_chars)}{size_note}"


def _execute_agent_tool(**kwargs) -> ToolReturn:
    text = execute(**kwargs)
    return ToolReturn(text=text, is_error=text.startswith("Error:"))


# Each call has its own HTTP client and leaves nothing behind.
tool_profiles.register(NAME, tool_profiles.ToolProfile(runs_beside_others=lambda _args: True))


# Register as an AgentTool. ``execute`` stays a plain callable so any
# existing import-and-call sites keep working; the return value (an
# AgentTool) is discarded — it's already in the registry.
function(
    name=NAME,
    description=DESCRIPTION,
    parameters=SPEC["parameters"],
    toolset=['core', 'research'],
    max_result_weight=RESULT_WEIGHT,
    url_params=["url"],
)(_execute_agent_tool)

__all__ = ["NAME", "SPEC", "execute", "DESCRIPTION"]
