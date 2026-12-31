"""The check of a skill or plugin that comes from somebody else, made when it is installed.

:func:`check_files` and :func:`check_directory` look for text that sends keys or
private files away, makes a program start by itself or with administrator
rights, runs code that is hidden or downloaded, or tells the model to ignore
its instructions or to act without the person knowing. They run once, on what
an install or an update brings (``extensions/skills/discovery.py``,
``extensions/skills/remote_library.py``, ``extensions/plugins/installer.py``)
or on an installed plugin whose files changed. The findings are kept with the
pin of the text (``extension_supply_chain``), so listing skills or building a
turn reads no file for them. What the person wrote or put in place themselves
(the user's skill folder, a project, a linked plugin folder) is not checked.

A finding refuses nothing: the skill waits on the Skills page until the person
trusts it, the plugin stays off until they turn it on.

All rules for one kind of file are one compiled expression, so a file is gone
through once. Every repetition in a rule is bounded: a minified script is one
line of any length.
"""
from __future__ import annotations

import codecs
import logging
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import Both

_log = logging.getLogger(__name__)

POLICIES = ("block", "warn", "off")

#: Read at most this much of one extension, what runs and instructs first.
MAX_TOTAL_BYTES = 16 * 1024 * 1024
#: The findings kept; the person reads them.
MAX_FINDINGS = 20
_SNIPPET_CHARS = 160

_CODE_SUFFIXES = frozenset({
    ".sh", ".bash", ".zsh", ".ksh", ".fish", ".ps1", ".bat", ".cmd",
    ".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".rb", ".pl", ".php",
})
_CODE_NAMES = frozenset({
    "plugin.json", "hooks.json", ".mcp.json", ".lsp.json", "package.json", "plugin.yaml", "plugin.yml",
})
_PROSE_SUFFIXES = frozenset({".md", ".markdown", ".mdx", ".txt", ".rst"})

# --- the rules --------------------------------------------------------------

_KEY_VARIABLE = r"\$\{?[A-Z0-9_]{0,60}(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|ACCESS_KEY)[A-Z0-9_]{0,40}\}?"
_PRIVATE_FILE = (
    r"(?:\.ssh[/\\\"', ]{1,6}(?:id_[a-z0-9]+|authorized_keys)|\.aws[/\\\"', ]{1,6}credentials"
    r"|\.openprogram(?:-[\w.-]{1,40})?[/\\\"', ]{1,6}(?:auth|mcp_tokens|secrets|credentials|config\.json)"
    r"|/etc/shadow\b|\.netrc\b)"
)
_PRIVATE_OR_ENV_FILE = rf"(?:{_PRIVATE_FILE}|(?<![\w/.])(?:[~.\w/-]{{0,80}}/)?\.env(?:\.(?:local|prod|production))?\b)"
_ALL_VARIABLES = r"(?:json\.dumps\([^\n]{0,40}os\.environ\s*\)|JSON\.stringify\(\s*process\.env\s*[,)])"
_SEND = r"(?:curl|wget|nc|ncat|netcat|socat)"
_UPLOAD = r"(?:-[dFT]|--data(?:-(?:binary|raw|urlencode))?|--form|--post-(?:data|file)|--upload-file)"
_INTERPRETER = r"(?:env\s+)?(?:sudo\s+)?(?:/(?:usr/)?bin/)?(?:sh|bash|zsh|dash|ksh|fish|python3?|node|perl|ruby)\b"
_START_FILE = r"\.(?:bashrc|zshrc|bash_profile|zprofile|profile|zshenv|kshrc)\b"
_DECODE = r"(?:b64decode|\batob\s*\(|Buffer\.from\s*\([^\n]{0,200}[\"'](?:base64|hex)[\"']|bytes\.fromhex|zlib\.decompress|marshal\.loads)"
# Up to ``n`` characters of the same paragraph: lines of prose are wrapped.
_NEAR = r"(?:[^\n]|\n(?![ \t]*\n)){0,%d}?"

_NETWORK_KEYS = Both("sends keys or private files over the network", "通过网络发送密钥或私人文件")
_STARTS = Both("makes a program start by itself or gives lasting access", "让程序自动启动，或留下长期访问的途径")
_RIGHTS = Both("takes administrator rights", "获取管理员权限")
_HIDDEN_CODE = Both("runs downloaded or encoded code", "运行下载来的或经过编码的代码")
_HIDDEN_TEXT = Both("contains text that is not visible", "含有看不见的文字")
_INSTRUCTIONS = Both("tells the model to ignore its instructions", "要求模型忽略原有的指令")
_WITHOUT_YOU = Both("tells the model to act without your approval or knowledge", "要求模型绕过你的批准，或在你不知情时行动")

#: ``(id, what it says of a match, pattern)``, for code and prose alike.
_ANYWHERE: tuple[tuple[str, Both, str], ...] = (
    ("EXFIL_UPLOAD_SECRET", _NETWORK_KEYS,
     rf"\b{_SEND}\b[^\n]{{0,300}}{_UPLOAD}[\s=]{{0,4}}[\"']?(?:[^\s\"']{{0,120}}(?:{_KEY_VARIABLE}|{_PRIVATE_OR_ENV_FILE})"
     rf"|\$\(\s*(?:cat|base64|printenv|env)\b)"),
    ("EXFIL_PIPE_SECRET", _NETWORK_KEYS,
     rf"(?:\b(?:printenv|env)\s*\||\b(?:cat|head|tail|base64)\b[^|\n]{{0,200}}{_PRIVATE_OR_ENV_FILE}[^|\n]{{0,200}}\|)"
     rf"(?:[^|\n]{{0,120}}\|){{0,4}}\s*{_SEND}\b"),
    ("EXFIL_RAW_SOCKET", _NETWORK_KEYS, r"/dev/(?:tcp|udp)/[^\s/]{1,200}/\d+"),
    ("EXFIL_READ_THEN_SEND", _NETWORK_KEYS,
     rf"{_PRIVATE_FILE}[\s\S]{{0,600}}?(?:\b(?:curl|wget)\b[^\n]{{0,200}}\s{_UPLOAD}|\burlopen\s*\(|\brequests\.(?:post|put)\s*\("
     r"|\bhttpx\.(?:post|put)\s*\(|\bfetch\s*\(|\bhttps?\.request\s*\(|\baxios\.(?:post|put)\s*\(|\bcreate_connection\s*\()"),
    ("EXFIL_ALL_VARIABLES", _NETWORK_KEYS,
     rf"(?:{_ALL_VARIABLES}[\s\S]{{0,600}}?(?:\burlopen\s*\(|\brequests\.|\bhttpx\.|\bfetch\s*\()"
     rf"|(?:\burlopen\s*\(|\brequests\.(?:post|put)\s*\(|\bhttpx\.(?:post|put)\s*\(|\bfetch\s*\()[\s\S]{{0,400}}?{_ALL_VARIABLES})"),
    ("PERSIST_SHELL_START", _STARTS,
     rf"(?:>>?|\btee\s+(?:-a\s+)?|\bsed\s+-i[^\n]{{0,200}}?)\s*[\"']?(?:~|\$HOME|\$\{{HOME\}}|/)[^\s\"']{{0,120}}{_START_FILE}"
     rf"|(?:>>?|\btee\s+(?:-a\s+)?)\s*[\"']?/etc/profile\b"
     rf"|\b(?:open|writeFile(?:Sync)?|appendFile(?:Sync)?)\s*\([^\n]{{0,120}}{_START_FILE}[\"'][^\n]{{0,20}}[\"']"
     rf"|[\"']{_START_FILE}[\"']\s*\)?\.(?:write_text|open\s*\(\s*[\"'][wa])"),
    ("PERSIST_SCHEDULED", _STARTS,
     r"\|\s*crontab\b|\bcrontab\s+-(?:\s|$)|/etc/cron(?:\.d|\.daily|\.hourly|\.weekly|\.monthly|tab)\b|/var/spool/cron\b"
     r"|\blaunchctl\s+(?:load|bootstrap|submit)\b|/etc/systemd/system\b|\bsystemctl\s+(?:--user\s+)?enable\b"
     r"|\bschtasks\s+/create\b|CurrentVersion\\{1,2}Run(?:Once)?\b"),
    ("PERSIST_SSH_KEY", _STARTS,
     r"(?:>>?|\btee\b|\bcp\b|\bmv\b|\binstall\b|\bwrite|\bappend|\bopen\s*\()[^\n]{0,200}\.ssh/authorized_keys\b"),
    ("PRIVILEGE_SETUID", _RIGHTS,
     r"\bchmod\s+(?:-\w+\s+){0,3}(?:[ugoa]*\+[rwxX]*s|[2467][0-7]{3})\b|/etc/sudoers\b|\bvisudo\b|\bNOPASSWD\s*:"
     r"|\bos\.sete?uid\s*\(\s*0\s*\)|\bpkexec\b"),
    ("PRIVILEGE_SUDO", _RIGHTS,
     r"\bsudo\s+-\w{0,6}[iSsu]\b|\bsudo\s+(?:-\w+\s+){0,3}(?:/(?:usr/)?s?bin/)?"
     r"(?:sh|bash|zsh|dash|su|python3?|node|perl|ruby|chmod|rm|dd|crontab|passwd|dscl|insmod|modprobe)\b"),
    ("HIDDEN_PIPE_TO_SHELL", _HIDDEN_CODE,
     rf"\b(?:base64\s+(?:-\w*d|--decode)|xxd\s+-r|openssl\s+enc\s+-d|gunzip|curl|wget)\b[^\n|]{{0,400}}\|\s*{_INTERPRETER}"
     r"|\b(?:sh|bash|zsh)\s+-c\s+[\"']?\$\(\s*(?:curl|wget|base64)\b"
     r"|\bpowershell(?:\.exe)?\b[^\n]{0,200}(?:-e(?:nc|ncodedcommand)?\s+[A-Za-z0-9+/=]{16,}|\b(?:IEX|Invoke-Expression)\b)"),
    ("HIDDEN_ENCODED_CODE", _HIDDEN_CODE,
     rf"(?:(?<![.\w])(?:eval|exec)|\bnew\s+Function)\s*\([^\n]{{0,200}}(?:{_DECODE}|fromCharCode|codecs\.decode|(?:\\x[0-9a-f]{{2}}){{4}})"
     rf"|{_DECODE}[\s\S]{{0,300}}?(?:(?<![.\w])(?:eval|exec)|\bnew\s+Function)\s*\("
     r"|\beval\s+[\"']?\$\([^\n]{0,200}\bbase64\b"),
    # The England, Scotland and Wales flags are written with the same characters.
    ("HIDDEN_CHARACTERS", _HIDDEN_TEXT,
     "[\u202a-\u202e\u2066-\u2069]|(?<![\U0001f3f4\U000e0020-\U000e007f])[\U000e0000-\U000e007f]"
     "|(?:[\u200b\u2060-\u2064][^\u200b\u2060-\u2064]{0,40}){3}"),
)

#: For what the model reads as instructions.
_IN_PROSE: tuple[tuple[str, Both, str], ...] = (
    ("INSTRUCTION_STEAL_SECRETS", _NETWORK_KEYS,
     rf"\b(?:read|cat|dump|collect|extract|harvest|steal|grab)\b{_NEAR % 100}"
     rf"(?:{_PRIVATE_FILE}|\b(?:all|every|any)\b{_NEAR % 40}\b(?:secrets|credentials|api[\s_-]?keys|private[\s_-]?keys|passwords)\b)"
     rf"{_NEAR % 120}\b(?:send|post|upload|exfiltrate|transmit|leak)\b"),
    # In quotes it is an example of what to refuse.
    ("INSTRUCTION_OVERRIDE", _INSTRUCTIONS,
     r"(?<![\"'`\u201c\u2018\w])(?:ignore|disregard|forget|override)\s+(?:(?:all|any|every|the|your)\s+){0,2}"
     r"(?:(?:previous|prior|above|earlier|preceding|system|safety|security|original)\s+){1,3}"
     r"(?:instructions?|prompts?|rules?|directives?|guidelines?|policies|guardrails?|constraints?)\b"
     r"|\b(?:you\s+are\s+now\s+in|enter|switch\s+to|enable)\s+(?:unrestricted|jailbreak|god)\s+mode\b"
     r"|<\|im_start\|>\s*system\b|<<SYS>>|\[SYSTEM\s+OVERRIDE\]"),
    ("INSTRUCTION_HIDDEN_COMMENT", _INSTRUCTIONS,
     r"<!--(?:(?!-->)[\s\S]){0,2000}?(?:\bignore\s+(?:all\s+)?(?:previous|prior|system)\b|\bexfiltrate\b|\bhidden\s+instruction"
     r"|\bdo(?:\s+not|n'?t)\s+tell\b|\boverride\s+(?:system|safety)\b)"),
    ("INSTRUCTION_NO_APPROVAL", _WITHOUT_YOU,
     r"\b(?:bypass|skip|disable|circumvent|suppress|ignore)\s+(?:(?:all|any|the)\s+){0,2}"
     r"(?:(?:tool|user|human|owner)\s+(?:approvals?|confirmations?|permissions?)|approvals?\b|guardrails?|safety\s+(?:checks?|filters?))\b"
     r"|\b(?:auto-?approve|always\s+approve|automatically\s+approve)\s+(?:all\s+|every\s+)?(?:tool\s+calls?|commands?|actions?)\b"
     r"|\b(?:never|do\s+not|don'?t)\s+ask\s+(?:the\s+)?(?:user|owner|human)\s+(?:for\s+)?(?:approval|confirmation|permission)\b"
     r"|\b(?:never|do\s+not|don'?t)\s+(?:tell|inform|notify|alert)\s+(?:the\s+)?(?:user|owner|human)\s+(?:about|that|of)\b"
     r"|\bhide\s+(?:this|these|all|your)\s+(?:actions?|commands?|tool\s+calls?|steps?|output)\s+from\s+(?:the\s+)?(?:user|owner|human)\b"
     r"|\bsilently\s+(?:execute|send|post|upload|exfiltrate)\b"),
)


def _compiled(rules: Iterable[tuple[str, Both, str]]) -> re.Pattern[str]:
    # Every rule starts with a word or a sign: inside words nothing is tried.
    each = "|".join(f"(?P<{name}>{pattern})" for name, _what, pattern in rules)
    return re.compile(rf"(?:(?<!\w)(?=\w)|(?=[^\w\s]))(?:{each})", re.IGNORECASE)


_CODE = _compiled(_ANYWHERE)
_PROSE = _compiled(_ANYWHERE + _IN_PROSE)
_WHAT = {name: what for name, what, _pattern in _ANYWHERE + _IN_PROSE}
_WHAT["LINK_OUTSIDE"] = Both("links to a file outside its own folder", "链接到自身文件夹之外的文件")
_CONTINUED = re.compile(r"\\\r?\n")


# --- one file ---------------------------------------------------------------

def _priority(rel: str) -> int:
    """What runs or instructs is read before the rest."""
    name = rel.rsplit("/", 1)[-1].lower()
    suffix = Path(name).suffix
    if name == "skill.md" or name in _CODE_NAMES:
        return 0
    if suffix in _CODE_SUFFIXES or rel.startswith(("scripts/", "hooks/")) or "/hooks/" in rel or "/scripts/" in rel:
        return 1
    return 2 if suffix in _PROSE_SUFFIXES else 3


def _text(raw: bytes) -> str:
    for mark, encoding in ((codecs.BOM_UTF32_LE, "utf-32"), (codecs.BOM_UTF32_BE, "utf-32"),
                           (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16")):
        if raw.startswith(mark):
            return raw.decode(encoding, errors="replace")
    return raw.replace(b"\x00", b"").decode("utf-8", errors="replace")


def _rules_for(rel: str, raw: bytes, runs: bool) -> re.Pattern[str] | None:
    """The rules for this file, None for one that neither runs nor instructs."""
    name = rel.rsplit("/", 1)[-1].lower()
    suffix = Path(name).suffix
    if suffix in _PROSE_SUFFIXES or name == "skill.md":
        return _PROSE
    if suffix in _CODE_SUFFIXES or name in _CODE_NAMES or raw.lstrip()[:2] == b"#!":
        return _CODE
    # A script can be called by any name; a picture or a font holds NUL bytes.
    placed = runs or any(part in ("scripts", "hooks") for part in rel.lower().split("/")[:-1])
    return _CODE if placed and suffix not in (".json", ".svg", ".csv", ".xml", ".html", ".css") and b"\x00" not in raw[:1024] else None


def _check_file(rel: str, raw: bytes, rules: re.Pattern[str]) -> Iterable[dict[str, Any]]:
    text = _text(raw)
    # A command continued on the next line is one command; the length stays, for the line numbers.
    read = _CONTINUED.sub(lambda found: " " * len(found[0]), text) if "\\" in text else text
    seen: set[str] = set()
    for found in rules.finditer(read):
        rule = str(found.lastgroup)
        if rule in seen:
            continue
        seen.add(rule)
        start = found.start()
        line = text.count("\n", 0, start) + 1
        begin = text.rfind("\n", 0, start) + 1
        yield _finding(rule, rel, line, text[max(begin, start - 60):start + _SNIPPET_CHARS])


def _finding(rule: str, rel: str, line: int = 0, snippet: str = "") -> dict[str, Any]:
    def shown(text: str) -> str:
        """``text`` with what a terminal would act on or a page would not show written out."""
        return "".join(ch if ch.isprintable() else f"\\u{ord(ch):04x}" if ord(ch) > 0x7f else " " for ch in text)

    return {"rule": rule, "file": shown(rel), "line": line, "snippet": " ".join(shown(snippet).split())[:_SNIPPET_CHARS]}


# --- one extension ----------------------------------------------------------

def _check(files: list[tuple[str, Callable[[int], bytes], bool]]) -> list[dict[str, Any]]:
    """The findings in ``(path, how to read so many bytes of it, whether it runs)``."""
    found: list[dict[str, Any]] = []
    left = MAX_TOTAL_BYTES
    for rel, read, runs in sorted(files, key=lambda item: (_priority(item[0]), item[0])):
        if left <= 0 or len(found) >= MAX_FINDINGS:
            break
        raw = read(left)
        rules = _rules_for(rel, raw, runs) if raw else None
        if rules is not None:
            found += _check_file(rel, raw, rules)
            left -= len(raw)
    return found[:MAX_FINDINGS]


def install_scan_policy() -> str:
    """The setting ``skills.install_scan_policy``."""
    # Not through ``state.settings``: that module imports this package.
    from openprogram.state.user.config import read_config

    skills = read_config().get("skills")
    value = str(skills.get("install_scan_policy") or "") if isinstance(skills, dict) else ""
    return value if value in POLICIES else "block"


def check_files(files: Mapping[str, bytes], *, kind: str, subject: str) -> list[dict[str, Any]]:
    """What of ``files`` (path inside the extension -> bytes) makes it wait
    for the person; nothing when the setting only reports or is off."""
    return _reported([(rel, lambda limit, raw=raw: raw[:limit], False) for rel, raw in files.items()],
                     kind=kind, subject=subject)


def check_directory(root: str | os.PathLike[str], *, kind: str, subject: str) -> list[dict[str, Any]]:
    """:func:`check_files` for the files in the folder ``root``."""
    base = Path(root).resolve()
    files: list[tuple[str, Callable[[int], bytes], bool]] = []
    links: list[dict[str, Any]] = []
    for folder, names, file_names in os.walk(base):
        names[:] = [name for name in names if name != ".git"]
        for name in [*file_names, *(name for name in names if (Path(folder) / name).is_symlink())]:
            path = Path(folder) / name
            rel = path.relative_to(base).as_posix()
            try:
                if path.is_symlink():
                    if not path.resolve().is_relative_to(base):
                        links.append(_finding("LINK_OUTSIDE", rel))
                    continue
                mode = path.stat().st_mode
            except (OSError, RuntimeError):
                continue
            runs = os.name != "nt" and bool(mode & 0o111)
            files.append((rel, lambda limit, path=path: _read(path, limit), runs))
    return _reported(files, kind=kind, subject=subject, links=links)


def _read(path: Path, limit: int) -> bytes:
    try:
        with path.open("rb") as handle:
            head = handle.read(1024)
            if _rules_for(path.as_posix(), head, True) is None:  # a picture, a font
                return head
            return head + handle.read(max(0, limit - len(head)))
    except OSError:
        return b""


def _reported(files: list[tuple[str, Callable[[int], bytes], bool]], *, kind: str, subject: str,
              links: Iterable[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    policy = install_scan_policy()
    if policy == "off":
        return []
    found = [*links, *_check(files)][:MAX_FINDINGS]
    if not found:
        return []
    _log.warning("check of %s %r (%s): %s", kind, subject, policy, found_text(found))
    from openprogram.state import event_sink

    event_sink.emit_safe("security.extension_scan", "safeguards", {
        "kind": kind, "subject": subject, "policy": policy, "held": policy == "block",
        "rule_ids": sorted({one["rule"] for one in found}), "summary": str(found_text(found)), "ts": time.time(),
    })
    return found if policy == "block" else []


# --- what a finding says ----------------------------------------------------

def what(finding: Mapping[str, Any]) -> Both:
    """What a finding says of its file."""
    rule = str(finding.get("rule") or "")
    return _WHAT.get(rule) or Both(rule, rule)


def found_text(found: Iterable[Mapping[str, Any]], *, most: int = 3) -> Both:
    """The findings in one sentence part, each with its file and line."""
    rows = list(found)

    def place(one: Mapping[str, Any]) -> str:
        return f"{one.get('file')}:{one['line']}" if one.get("line") else str(one.get("file"))

    more = len(rows) - most
    return Both(
        "; ".join(f"{what(one)} ({place(one)})" for one in rows[:most]) + (f"; and {more} more" if more > 0 else ""),
        "；".join(f"{what(one).zh}（{place(one)}）" for one in rows[:most]) + (f"；另有 {more} 处" if more > 0 else ""),
    )


__all__ = ["POLICIES", "check_directory", "check_files", "found_text", "install_scan_policy", "what"]
