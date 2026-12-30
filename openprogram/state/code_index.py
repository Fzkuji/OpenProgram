"""Incremental AST & call-graph repository index backed by WAL SQLite."""
from __future__ import annotations

import ast
import atexit
from collections import OrderedDict
import contextlib
from dataclasses import asdict, dataclass
import fnmatch
import hashlib
import heapq
import io
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import socket
import sqlite3
import stat
import struct
import threading
import time
from typing import Any, Callable, Sequence
import urllib.error
import urllib.parse
import urllib.request

from openprogram.host._platform.filesystem import is_directory_link

_log = logging.getLogger(__name__)

DEFAULT_MAX_FILES = 15_000
_GIT_LIST_TIMEOUT_S = 10.0

_SKIP_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".next",
})

_SECONDARY_PRIORITY_DIRS = frozenset({
    "examples",
    "example",
    "scripts",
    "tools",
    "docs",
    "doc",
    "migrations",
    "benchmarks",
    "bench",
    "samples",
    "demo",
})
_TEST_PRIORITY_DIRS = frozenset({
    "tests",
    "test",
    "__tests__",
    "spec",
    "specs",
    "fixtures",
    "fixture",
    "testdata",
    "__mocks__",
    "mocks",
    "snapshots",
    "__snapshots__",
})
_LOW_PRIORITY_GEN_DIRS = frozenset({
    "vendor",
    "third_party",
    "third-party",
    "generated",
    "gen",
    "auto",
    "autogen",
})


def _source_file_priority(rel: str) -> tuple[int, int, str]:
    """Deterministic priority key for capping large repositories (lower sorts first)."""
    parts = rel.lower().split("/")
    name = parts[-1]
    dir_parts = parts[:-1]
    if any(p in _LOW_PRIORITY_GEN_DIRS for p in dir_parts) or name.endswith(
        (".pb.go", ".pb.ts", ".generated.ts", ".d.ts", ".min.js")
    ):
        tier = 3
    elif (
        any(p in _TEST_PRIORITY_DIRS for p in dir_parts)
        or name.startswith("test_")
        or name.endswith(
            (
                "_test.py",
                "_test.go",
                ".test.ts",
                ".test.tsx",
                ".test.js",
                ".test.jsx",
                ".spec.ts",
                ".spec.tsx",
                ".spec.js",
                ".spec.jsx",
            )
        )
    ):
        tier = 2
    elif any(p in _SECONDARY_PRIORITY_DIRS for p in dir_parts):
        tier = 1
    else:
        tier = 0
    return (tier, len(dir_parts), rel)


def _git_ls_source_relpaths(root: Path) -> list[str] | None:
    """Fast-path source file discovery via ``git ls-files``; ``None`` when unavailable."""
    if not (root / ".git").exists():
        return None
    import subprocess
    from openprogram.host._platform.process_ownership import run_with_deadline
    from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS

    try:
        proc = run_with_deadline(
            [
                "git",
                *LONG_PATH_OPTIONS,
                "-c",
                "core.fsmonitor=false",
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            cwd=str(root),
            timeout=_GIT_LIST_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None

    rels: list[str] = []
    seen: set[str] = set()
    for raw in proc.stdout.split(b"\x00"):
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="replace").replace("\\", "/").lstrip("./")
        if not rel or rel in seen:
            continue
        dot = rel.rfind(".")
        if dot < 0 or rel[dot:].lower() not in _SUPPORTED_SUFFIXES:
            continue
        parts = rel.split("/")
        if any(part in _SKIP_DIRS or part.startswith(".") for part in parts[:-1]):
            continue
        seen.add(rel)
        rels.append(rel)
    rels.sort()
    return rels

def load_ignore_matcher(root: Path) -> Callable[[str, bool], bool]:
    """Load ``.gitignore`` / ``.ignore`` patterns under *root* returning ``is_ignored(rel_posix, is_dir)``."""
    rules: list[tuple[bool, bool, bool, str]] = []
    for fname in (".gitignore", ".ignore"):
        fp = Path(root) / fname
        try:
            if not fp.is_file() or fp.is_symlink():
                continue
            raw = fp.read_text(encoding="utf-8", errors="replace")[:262_144]
        except OSError:
            continue
        for line in raw.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            neg = False
            if s.startswith("!") and len(s) > 1:
                neg = True
                s = s[1:].strip()
            dir_only = s.endswith("/")
            if dir_only:
                s = s[:-1]
            anchored = s.startswith("/")
            if anchored:
                s = s.lstrip("/")
            if not s:
                continue
            rules.append((neg, dir_only, anchored, s))
            if len(rules) >= 512:
                break
        if len(rules) >= 512:
            break

    if not rules:
        return lambda _rel, _is_dir: False

    def _is_ignored(rel_posix: str, is_dir: bool) -> bool:
        rel = rel_posix.strip("/")
        if not rel:
            return False
        base = rel.rsplit("/", 1)[-1]
        ignored = False
        for neg, dir_only, anchored, pat in rules:
            if dir_only and not is_dir:
                # Files inside an ignored directory are still matched by ancestor prefix check below.
                target_parts = rel.split("/")[:-1]
                matched = any(fnmatch.fnmatchcase(p, pat) for p in target_parts)
            elif anchored or "/" in pat:
                matched = fnmatch.fnmatchcase(rel, pat) or (is_dir and rel == pat)
            else:
                matched = fnmatch.fnmatchcase(base, pat) or fnmatch.fnmatchcase(rel, pat)
            if matched:
                ignored = not neg
        return ignored

    return _is_ignored


_SUPPORTED_SUFFIXES = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".c": "cpp",
    ".h": "cpp",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".hpp": "cpp",
}

_CALL_SKIP_KEYWORDS = frozenset({
    "if",
    "for",
    "while",
    "switch",
    "return",
    "catch",
    "match",
    "new",
    "sizeof",
    "typeof",
    "def",
    "fn",
    "func",
    "function",
    "class",
    "struct",
    "else",
    "elif",
    "except",
    "assert",
    "await",
    "import",
    "require",
    "super",
    "this",
    "self",
})
_CALL_PATTERN = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*\(")
_IDENT_SPLIT_RE = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?=[A-Z][a-z]|\b)")

_TS_CLASS_RE = re.compile(r"^\s*(?:export\s+(?:default\s+)?)?(?:abstract\s+)?class\s+([A-Za-z_]\w*)")
_TS_TYPE_RE = re.compile(r"^\s*(?:export\s+)?(interface|type|enum)\s+([A-Za-z_]\w*)")
_TS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*([A-Za-z_]\w*)\s*(?:<[^>]*>\s*)?\(([^)]*)\)"
)
_TS_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_]\w*)\s*(?::[^=]+)?=\s*(?:async\s+)?(?:<[^>]*>\s*)?\(([^)]*)\)\s*(?::[^=]+)?=>"
)
_TS_METHOD_RE = re.compile(
    r"^\s*(?:public\s+|private\s+|protected\s+|static\s+|async\s+|readonly\s+|override\s+)*([A-Za-z_]\w*)\s*(?:<[^>]*>\s*)?\(([^)]*)\)\s*(?::[^{;]+)?\{"
)
_TS_EXPORT_VAR_RE = re.compile(r"^\s*export\s+(?:const|let|var)\s+([A-Za-z_]\w*)\b")
_TS_EXPORT_LIST_RE = re.compile(r"^\s*export\s+(?:type\s+)?\{([^}]*)\}")
_TS_EXPORT_STAR_RE = re.compile(r"""^\s*export\s+\*\s+(?:as\s+([A-Za-z_]\w*)\s+)?from\s+['"]([^'"]+)['"]""")
_TS_EXPORT_DEFAULT_RE = re.compile(r"^\s*export\s+default\s+([A-Za-z_]\w*)?")
_TS_IMPORT_RE = re.compile(r"""(?:from\s+['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\))""")

_GO_TYPE_RE = re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(struct|interface)\b")
_GO_FUNC_RE = re.compile(
    r"^\s*func\s+(?:\(\s*[A-Za-z_]\w*\s+\*?([A-Za-z_]\w*)\s*\)\s*)?([A-Za-z_]\w*)\s*\(([^)]*)\)"
)
_GO_IMPORT_SINGLE_RE = re.compile(r'^\s*import\s+(?:[A-Za-z_.]\w*\s+)?"([^"]+)"')
_GO_IMPORT_ITEM_RE = re.compile(r'^\s*(?:[A-Za-z_.]\w*\s+)?"([^"]+)"')

_RUST_TYPE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(struct|enum|trait)\s+([A-Za-z_]\w*)")
_RUST_IMPL_RE = re.compile(r"^\s*impl(?:<[^>]*>)?\s+(?:[A-Za-z_]\w*(?:::\w+)*\s+for\s+)?([A-Za-z_]\w*)")
_RUST_FN_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+|const\s+)*fn\s+([A-Za-z_]\w*)\s*(?:<[^>]*>)?\(([^)]*)\)"
)
_RUST_USE_RE = re.compile(r"^\s*(?:pub\s+)?use\s+([^;]+);")
_RUST_MOD_RE = re.compile(r"^\s*(?:pub\s+)?mod\s+([A-Za-z_]\w*)\s*;")

_CJ_TYPE_RE = re.compile(
    r"^\s*(?:public\s+|private\s+|protected\s+|static\s+|final\s+|abstract\s+|typedef\s+)*(class|interface|enum|struct)\s+([A-Za-z_]\w*)"
)
_CJ_FUNC_RE = re.compile(
    r"^\s*(?:(?:public|private|protected|static|final|inline|virtual|synchronized|override|constexpr)\s+)*[A-Za-z_~][\w:<>*&\s\[\]]*?\b([A-Za-z_]\w*)\s*\(([^);]*)\)\s*(?:const\s*)?(?:throws\s+[\w,\s]+)?\{"
)
_JAVA_IMPORT_RE = re.compile(r"^\s*import\s+(?:static\s+)?([A-Za-z_][\w.*]*)\s*;")
_CPP_INCLUDE_RE = re.compile(r'^\s*#include\s+[<"]([^">]+)[">]')

_REPO_MAP_CACHE_LOCK = threading.Lock()
_REPO_MAP_CACHE: "OrderedDict[tuple[Any, ...], str]" = OrderedDict()
_REPO_MAP_CACHE_CAP = 64

_INDEX_POOL_LOCK = threading.Lock()
_INDEX_POOL: "OrderedDict[Path, RepoCodeIndex]" = OrderedDict()
_INDEX_POOL_CAP = 16
_POOL_ATEXIT_REGISTERED = False

_TS_LANG_LOCK = threading.Lock()
_TS_LANGUAGES: dict[str, Any] = {}
_TS_AUTO_PROBED: set[str] = set()
_TS_PROBE_EVENTS: dict[str, threading.Event] = {}

_CONTENTLESS = "content='', contentless_delete=1, " if sqlite3.sqlite_version_info >= (3, 43) else ""

_SEMANTIC_DIM = 256
_CONCEPT_CLUSTERS: dict[str, tuple[str, ...]] = {
    "auth": (
        "auth", "authenticate", "authentication", "authorize", "authorization",
        "login", "signin", "credential", "credentials", "token", "jwt",
        "bearer", "session", "oauth", "verify", "secret", "password", "hmac",
        "signature", "permission", "rbac", "abac", "scope", "tenant",
    ),
    "db": (
        "db", "database", "sql", "sqlite", "postgres", "postgresql", "query",
        "migration", "schema", "table", "row", "transaction", "cursor", "store",
        "persist", "storage", "checkpoint", "wal", "index",
    ),
    "retry": (
        "retry", "backoff", "exponential", "jitter", "circuit", "breaker",
        "resilient", "recover", "recovery", "timeout", "fallback", "failover",
        "cooldown", "throttle", "rate", "limit",
    ),
    "cache": (
        "cache", "memoize", "memoization", "lru", "ttl", "evict", "invalidate",
        "epoch", "warm", "pool",
    ),
    "http": (
        "http", "https", "route", "endpoint", "proxy", "reverse", "request",
        "response", "header", "cookie", "webhook", "sse", "stream", "websocket",
        "preview", "cors", "csp", "ssrf", "egress",
    ),
    "parse": (
        "parse", "parser", "lexer", "ast", "syntax", "tokenize", "decode",
        "encode", "serialize", "deserialize", "json", "yaml", "tree", "sitter",
    ),
    "sandbox": (
        "sandbox", "container", "docker", "seatbelt", "bwrap", "isolate",
        "isolation", "volume", "mount", "attach", "detach", "snapshot",
        "restore", "archive", "tar", "cow", "worktree", "pty",
    ),
    "graph": (
        "graph", "pagerank", "traversal", "edge", "node", "dependency",
        "impact", "callers", "callees", "references", "dag", "topological",
    ),
    "budget": (
        "budget", "quota", "limit", "billing", "usage", "cost", "usd",
        "cents", "chargeback", "spend", "cap", "envelope", "metering",
    ),
    "workflow": (
        "workflow", "step", "map", "child", "signal", "timer", "schedule",
        "cron", "replay", "version", "patched", "fork", "branch", "resume",
    ),
}
_SYNONYM_TO_CONCEPTS: dict[str, tuple[str, ...]] = {}
for _cid, _terms in _CONCEPT_CLUSTERS.items():
    for _t in _terms:
        _prev = _SYNONYM_TO_CONCEPTS.get(_t, ())
        if _cid not in _prev:
            _SYNONYM_TO_CONCEPTS[_t] = (*_prev, _cid)


def register_tree_sitter_language(lang: str, language_obj: Any) -> None:
    """Register an optional ``tree_sitter.Language`` instance for ``lang``."""
    clean = str(lang or "").strip().lower()
    if not clean or language_obj is None:
        return
    with _TS_LANG_LOCK:
        _TS_LANGUAGES[clean] = language_obj
        _TS_AUTO_PROBED.add(clean)


def clear_tree_sitter_languages() -> None:
    """Clear all registered runtime tree-sitter grammars."""
    with _TS_LANG_LOCK:
        _TS_LANGUAGES.clear()
        _TS_AUTO_PROBED.clear()
        for ev in _TS_PROBE_EVENTS.values():
            ev.set()
        _TS_PROBE_EVENTS.clear()


def _auto_register_ts_language(lang: str, *, suffix: str = "") -> Any | None:
    """Best-effort auto-discovery of installed Tree-Sitter language packs or bindings."""
    clean = str(lang or "").strip().lower()
    if not clean:
        return None
    eff_key = "tsx" if suffix.lower() == ".tsx" and clean == "typescript" else clean
    wait_ev: threading.Event | None = None
    own_ev: threading.Event | None = None
    with _TS_LANG_LOCK:
        if eff_key in _TS_LANGUAGES:
            return _TS_LANGUAGES[eff_key]
        if clean in _TS_LANGUAGES and eff_key == clean:
            return _TS_LANGUAGES[clean]
        if eff_key in _TS_AUTO_PROBED:
            return None
        wait_ev = _TS_PROBE_EVENTS.get(eff_key)
        if wait_ev is None:
            own_ev = threading.Event()
            _TS_PROBE_EVENTS[eff_key] = own_ev
    if wait_ev is not None:
        wait_ev.wait(timeout=5.0)
        with _TS_LANG_LOCK:
            return _TS_LANGUAGES.get(eff_key) or (_TS_LANGUAGES.get(clean) if eff_key == clean else None)

    resolved_obj: Any = None
    try:
        try:
            import tree_sitter
        except ImportError:
            return None

        def _wrap_lang(raw_obj: Any) -> Any | None:
            if raw_obj is None:
                return None
            if isinstance(raw_obj, tree_sitter.Language):
                return raw_obj
            try:
                return tree_sitter.Language(raw_obj)
            except Exception:
                return raw_obj

        for pack_mod in ("tree_sitter_language_pack", "tree_sitter_languages"):
            try:
                mod = __import__(pack_mod)
                getter = getattr(mod, "get_language", None)
                if callable(getter):
                    resolved_obj = _wrap_lang(getter(eff_key))
                    if resolved_obj is not None:
                        break
            except Exception:
                resolved_obj = None

        if resolved_obj is None:
            mod_map = {
                "python": ("tree_sitter_python", "language"),
                "typescript": ("tree_sitter_typescript", "language_typescript"),
                "tsx": ("tree_sitter_typescript", "language_tsx"),
                "javascript": ("tree_sitter_javascript", "language"),
                "go": ("tree_sitter_go", "language"),
                "rust": ("tree_sitter_rust", "language"),
                "java": ("tree_sitter_java", "language"),
                "cpp": ("tree_sitter_cpp", "language"),
            }
            spec = mod_map.get(eff_key)
            if spec is not None:
                try:
                    mod = __import__(spec[0])
                    fn = getattr(mod, spec[1], None) or getattr(mod, "language", None)
                    if callable(fn):
                        resolved_obj = _wrap_lang(fn())
                except Exception:
                    resolved_obj = None
    finally:
        with _TS_LANG_LOCK:
            if resolved_obj is not None:
                _TS_LANGUAGES[eff_key] = resolved_obj
            _TS_AUTO_PROBED.add(eff_key)
            _TS_PROBE_EVENTS.pop(eff_key, None)
            if own_ev is not None:
                own_ev.set()
    return resolved_obj


def check_tree_sitter_syntax(
    file_path: str | Path,
    content: str,
    *,
    max_issues: int = 8,
) -> tuple[bool, list[tuple[int, int, int, str, str]]]:
    """Return ``(grammar_used, issues)`` by inspecting Tree-Sitter ERROR/MISSING nodes."""
    ext = Path(file_path).suffix.lower()
    lang = _SUPPORTED_SUFFIXES.get(ext)
    if not lang:
        return False, []
    lang_obj = _auto_register_ts_language(lang, suffix=ext)
    if lang_obj is None:
        return False, []
    try:
        from tree_sitter import Parser

        try:
            parser = Parser(lang_obj)
        except TypeError:
            parser = Parser()
            parser.language = lang_obj
        tree = parser.parse(content.encode("utf-8", errors="replace"))
    except Exception:
        return False, []

    root_node = getattr(tree, "root_node", None)
    if root_node is None:
        return False, []
    if not getattr(root_node, "has_error", True):
        return True, []

    issues: list[tuple[int, int, int, str, str]] = []
    stack = [root_node]
    while stack and len(issues) < max(1, int(max_issues)):
        node = stack.pop()
        ntype = str(getattr(node, "type", "") or "")
        is_missing = bool(getattr(node, "is_missing", False))
        if ntype == "ERROR" or is_missing:
            sp = getattr(node, "start_point", (0, 0))
            line_no = max(1, int(sp[0]) + 1)
            col_no = max(1, int(sp[1]) + 1)
            msg = f"missing expected token near {ntype}" if is_missing else "syntax error (tree-sitter ERROR node)"
            issues.append((1, line_no, col_no, "tree-sitter", msg))
            continue
        children = list(getattr(node, "children", ()) or ())
        for ch in reversed(children):
            if getattr(ch, "has_error", False) or getattr(ch, "type", "") == "ERROR" or getattr(ch, "is_missing", False):
                stack.append(ch)
    return True, issues


def _try_tree_sitter_extract(
    relpath: str,
    text: str,
    lang: str,
) -> tuple[list["RepoSymbol"], list[str], list[tuple[str, str, int]]] | None:
    ext = Path(relpath).suffix.lower()
    lang_obj = _auto_register_ts_language(lang, suffix=ext)
    if lang_obj is None:
        return None
    try:
        from tree_sitter import Parser

        try:
            parser = Parser(lang_obj)
        except TypeError:
            parser = Parser()
            parser.language = lang_obj
        tree = parser.parse(text.encode("utf-8", errors="replace"))
    except Exception:
        _log.debug("tree-sitter parse failed for %s (%s); falling back", relpath, lang, exc_info=True)
        return None

    root_node = getattr(tree, "root_node", None)
    if root_node is None:
        return None
    symbols: list[RepoSymbol] = []
    imports: list[str] = []
    calls: list[tuple[str, str, int]] = []
    scope: list[str] = []

    _CLASS_TYPES = frozenset({
        "class_definition", "class_declaration", "struct_item", "struct_specifier",
        "interface_declaration", "enum_declaration", "type_declaration", "trait_item",
    })
    _FUNC_TYPES = frozenset({
        "function_definition", "function_declaration", "method_definition",
        "method_declaration", "function_item", "func_literal",
    })
    _CALL_TYPES = frozenset({"call", "call_expression", "method_invocation"})
    _IMP_TYPES = frozenset({
        "import_statement", "import_from_statement", "import_declaration",
        "use_declaration", "preproc_include",
    })

    def _node_text(n: Any) -> str:
        raw = getattr(n, "text", None)
        if isinstance(raw, (bytes, bytearray)):
            return raw.decode("utf-8", errors="replace")
        return ""

    def _ident_child(n: Any) -> str:
        if hasattr(n, "child_by_field_name"):
            nm = n.child_by_field_name("name")
            if nm is not None:
                return _node_text(nm).strip()
        for ch in getattr(n, "children", ()) or ():
            if getattr(ch, "type", "") in {"identifier", "type_identifier", "property_identifier", "field_identifier"}:
                return _node_text(ch).strip()
        return ""

    def _walk(node: Any) -> None:
        ntype = str(getattr(node, "type", "") or "")
        srow = int(getattr(node, "start_point", (0, 0))[0]) + 1
        erow = int(getattr(node, "end_point", (srow - 1, 0))[0]) + 1
        pushed = False
        if ntype in _IMP_TYPES:
            txt = _node_text(node).strip()
            if txt:
                imports.append(txt[:160])
        elif ntype in _CLASS_TYPES:
            nm = _ident_child(node)
            if nm:
                qn = ".".join([*scope, nm]) if scope else nm
                kind = "interface" if "interface" in ntype else ("struct" if "struct" in ntype else "class")
                symbols.append(RepoSymbol(relpath=relpath, name=nm, qualname=qn, kind=kind, line=srow, end_line=erow))
                scope.append(nm)
                pushed = True
        elif ntype in _FUNC_TYPES:
            nm = _ident_child(node)
            if nm:
                qn = ".".join([*scope, nm]) if scope else nm
                kind = "method" if scope else "function"
                symbols.append(RepoSymbol(relpath=relpath, name=nm, qualname=qn, kind=kind, line=srow, end_line=erow, signature="()"))
                scope.append(nm)
                pushed = True
        elif ntype in _CALL_TYPES:
            fn_node = node.child_by_field_name("function") if hasattr(node, "child_by_field_name") else None
            callee = _ident_child(fn_node) if fn_node is not None else _ident_child(node)
            if not callee and fn_node is not None:
                callee = _node_text(fn_node).strip().split(".")[-1]
            if callee and callee not in _CALL_SKIP_KEYWORDS:
                caller = ".".join(scope) if scope else "<module>"
                calls.append((caller, callee, srow))
        for ch in getattr(node, "children", ()) or ():
            _walk(ch)
        if pushed:
            scope.pop()

    _walk(root_node)
    return symbols, sorted(set(imports)), calls


class LocalSemanticCodeEmbedder:
    """Zero-dependency local dense semantic code embedder with concept, bigram & subword hashing."""

    model_name = "local-code-v1"

    def __init__(self, dim: int = _SEMANTIC_DIM) -> None:
        self.dim = max(32, int(dim))

    @staticmethod
    def _hash_feature(feature: str) -> tuple[int, float]:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        val = int.from_bytes(digest[:4], "little")
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        return val, sign

    def embed_text(self, text: str) -> list[float]:
        vec = [0.0] * self.dim
        tokens = _tokenize_identifier(text)
        seen_concepts: set[str] = set()
        for pos, tok in enumerate(tokens):
            idx, sign = self._hash_feature(f"tok:{tok}")
            vec[idx % self.dim] += sign * 2.0
            if pos + 1 < len(tokens):
                idx_b, sign_b = self._hash_feature(f"bg:{tok}_{tokens[pos + 1]}")
                vec[idx_b % self.dim] += sign_b * 1.15
            if tok in {"def", "class", "async", "import", "from", "function", "struct", "impl", "trait"} and pos + 1 < len(tokens):
                idx_r, sign_r = self._hash_feature(f"role:{tok}:{tokens[pos + 1]}")
                vec[idx_r % self.dim] += sign_r * 1.8
            if len(tok) >= 3:
                for i in range(len(tok) - 2):
                    idx_g, sign_g = self._hash_feature(f"ng3:{tok[i:i + 3]}")
                    vec[idx_g % self.dim] += sign_g * 0.65
            if len(tok) >= 4:
                for i in range(len(tok) - 3):
                    idx_g4, sign_g4 = self._hash_feature(f"ng4:{tok[i:i + 4]}")
                    vec[idx_g4 % self.dim] += sign_g4 * 0.45
            for cid in _SYNONYM_TO_CONCEPTS.get(tok, ()):
                seen_concepts.add(cid)
        for cid in seen_concepts:
            idx_c, sign_c = self._hash_feature(f"concept:{cid}")
            vec[idx_c % self.dim] += sign_c * 3.5

        norm_sq = sum(v * v for v in vec)
        if norm_sq <= 0.0:
            return vec
        inv_norm = 1.0 / math.sqrt(norm_sq)
        return [v * inv_norm for v in vec]

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed_text(t) for t in texts]


def _l2_normalize(vec: Sequence[float]) -> list[float]:
    clean = [float(x) if math.isfinite(float(x)) else 0.0 for x in vec]
    norm_sq = sum(v * v for v in clean)
    if norm_sq <= 0.0:
        return clean
    inv = 1.0 / math.sqrt(norm_sq)
    return [v * inv for v in clean]


_MAX_EMBED_RESPONSE_BYTES = 8 * 1024 * 1024
_SAFE_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        raise urllib.error.HTTPError(newurl, code, f"redirect {code} blocked", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _is_disallowed_embed_ip(ip_obj: Any, *, allow_private: bool) -> bool:
    if (
        ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
    ):
        return True
    if not allow_private and (ip_obj.is_private or ip_obj.is_loopback):
        return True
    return False


class DenseCodeEmbeddingClient:
    """Thread-safe neural code embedding client with LRU vector cache, SSRF guard & circuit-breaker."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        api_key: str = "",
        model: str = "text-embedding-3-small",
        fmt: str = "openai",
        timeout_s: float = 4.0,
        max_cache: int = 4096,
    ) -> None:
        self.endpoint_url = str(endpoint_url or "").strip()
        self.api_key = str(api_key or "").strip()
        self.model = str(model or "text-embedding-3-small").strip()
        self.fmt = str(fmt or "openai").strip().lower()
        self.timeout_s = max(0.5, float(timeout_s))
        self.model_name = f"dense:{self.fmt}:{self.model}"
        self._lock = threading.Lock()
        self._cache: OrderedDict[str, list[float]] = OrderedDict()
        self._max_cache = max(64, int(max_cache))
        self._cooldown_until = 0.0

    def _cache_get(self, key: str) -> list[float] | None:
        with self._lock:
            vec = self._cache.get(key)
            if vec is not None:
                self._cache.move_to_end(key)
                return list(vec)
        return None

    def _cache_put(self, key: str, vec: list[float]) -> None:
        with self._lock:
            self._cache[key] = list(vec)
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_cache:
                self._cache.popitem(last=False)

    def _validate_endpoint_ssrf(self, url: str) -> None:
        parsed = urllib.parse.urlsplit(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").strip().strip("[]")
        if scheme not in {"http", "https"} or not host:
            raise ValueError(f"unsupported embedding endpoint URL: {url!r}")
        allow_private_env = os.environ.get("OPENPROGRAM_EMBEDDING_ALLOW_PRIVATE", "").strip().lower() in {
            "1", "true", "yes", "on",
        }
        allow_private = (self.fmt == "ollama") or allow_private_env
        if scheme == "http" and not allow_private and host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("plaintext http:// embedding endpoint forbidden for non-local hosts")
        try:
            ip_lit = ipaddress.ip_address(host)
            if _is_disallowed_embed_ip(ip_lit, allow_private=allow_private):
                raise ValueError(f"blocked embedding endpoint IP: {host}")
            return
        except ValueError as exc:
            if "blocked" in str(exc):
                raise
        infos = socket.getaddrinfo(host, parsed.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
        if not infos:
            raise ValueError(f"failed to resolve embedding endpoint host: {host!r}")
        for info in infos:
            ip_str = str(info[4][0]).split("%", 1)[0]
            ip_obj = ipaddress.ip_address(ip_str)
            if _is_disallowed_embed_ip(ip_obj, allow_private=allow_private):
                raise ValueError(f"embedding endpoint host {host!r} resolved to blocked IP {ip_str}")

    def _post_json(self, url: str, body: dict[str, Any]) -> dict[str, Any]:
        self._validate_endpoint_ssrf(url)
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            if self.fmt == "gemini":
                headers["x-goog-api-key"] = self.api_key
            else:
                headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with _NO_REDIRECT_OPENER.open(req, timeout=self.timeout_s) as resp:  # noqa: S310
            raw = resp.read(_MAX_EMBED_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_EMBED_RESPONSE_BYTES:
                raise ValueError("embedding response exceeded 8 MiB cap")
            return json.loads(raw.decode("utf-8"))

    def _embed_uncached_batch(self, batch: list[str]) -> list[list[float]]:
        if not batch:
            return []
        from openprogram.state.secrets.removal import found_removed
        # A vector needs no key or password of the file, and the service reads what it is sent.
        batch = [found_removed(text) for text in batch]
        if self.fmt == "ollama":
            data = self._post_json(self.endpoint_url, {"model": self.model, "input": batch})
            raw_vecs = data.get("embeddings")
            if isinstance(raw_vecs, list) and len(raw_vecs) == len(batch):
                return [_l2_normalize(v) for v in raw_vecs]
            if isinstance(data.get("embedding"), list) and len(batch) == 1:
                return [_l2_normalize(data["embedding"])]
            raise ValueError("unexpected Ollama embedding response schema")
        if self.fmt == "gemini":
            out: list[list[float]] = []
            for text in batch:
                data = self._post_json(
                    self.endpoint_url,
                    {"model": f"models/{self.model}", "content": {"parts": [{"text": text[:8000]}]}},
                )
                emb = (data.get("embedding") or {}).get("values")
                if not isinstance(emb, list) or not emb:
                    raise ValueError("unexpected Gemini embedding response schema")
                out.append(_l2_normalize(emb))
            return out
        data = self._post_json(
            self.endpoint_url,
            {"model": self.model, "input": [t[:8000] for t in batch]},
        )
        rows = data.get("data")
        if not isinstance(rows, list) or len(rows) != len(batch):
            raise ValueError("unexpected OpenAI embedding response schema")
        rows_sorted = sorted(rows, key=lambda r: int(r.get("index", 0)))
        return [_l2_normalize(r["embedding"]) for r in rows_sorted]

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        now = time.monotonic()
        with self._lock:
            if now < self._cooldown_until:
                return []
        results: list[list[float] | None] = [None] * len(texts)
        missing_idx: list[int] = []
        missing_texts: list[str] = []
        missing_keys: list[str] = []
        for idx, raw_text in enumerate(texts):
            clean = str(raw_text or "")
            ck = hashlib.sha256(f"{self.model_name}\x00{clean}".encode("utf-8")).hexdigest()
            hit = self._cache_get(ck)
            if hit is not None:
                results[idx] = hit
            else:
                missing_idx.append(idx)
                missing_texts.append(clean)
                missing_keys.append(ck)

        if missing_texts:
            try:
                for start in range(0, len(missing_texts), 32):
                    chunk = missing_texts[start : start + 32]
                    vecs = self._embed_uncached_batch(chunk)
                    if len(vecs) != len(chunk):
                        raise ValueError("embedding count mismatch")
                    for j, vec in enumerate(vecs):
                        orig_i = missing_idx[start + j]
                        results[orig_i] = vec
                        self._cache_put(missing_keys[start + j], vec)
            except Exception:
                with self._lock:
                    self._cooldown_until = time.monotonic() + 120.0
                _log.debug("dense embedding provider failed; tripping 120s cooldown", exc_info=True)
                return []

        return [v for v in results if v is not None] if all(r is not None for r in results) else []


def resolve_configured_embed_fn() -> tuple[str, Callable[[Sequence[str]], list[list[float]]]] | None:
    """Return ``(model_name, embed_fn)`` when an external neural embedding provider is configured."""
    raw_url = os.environ.get("OPENPROGRAM_EMBEDDING_URL", "").strip()
    provider = os.environ.get("OPENPROGRAM_EMBEDDING_PROVIDER", "").strip().lower()
    api_key = os.environ.get("OPENPROGRAM_EMBEDDING_API_KEY", "").strip()
    raw_model = os.environ.get("OPENPROGRAM_EMBEDDING_MODEL", "").strip()
    fmt = os.environ.get("OPENPROGRAM_EMBEDDING_FORMAT", "").strip().lower()

    if not raw_url and not provider:
        return None

    if not raw_url:
        if provider == "openai":
            api_key = api_key or os.environ.get("OPENAI_API_KEY", "").strip()
            if not api_key:
                return None
            base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
            raw_url = f"{base}/embeddings"
            fmt = fmt or "openai"
            raw_model = raw_model or "text-embedding-3-small"
        elif provider == "gemini":
            api_key = api_key or os.environ.get("GEMINI_API_KEY", "").strip() or os.environ.get("GOOGLE_API_KEY", "").strip()
            if not api_key:
                return None
            raw_model = raw_model or "text-embedding-004"
            if not _SAFE_MODEL_NAME_RE.fullmatch(raw_model) or ".." in raw_model:
                return None
            safe_model = urllib.parse.quote(raw_model, safe="")
            raw_url = f"https://generativelanguage.googleapis.com/v1beta/models/{safe_model}:embedContent"
            fmt = fmt or "gemini"
        elif provider == "ollama":
            raw_url = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").strip().rstrip("/") + "/api/embed"
            fmt = fmt or "ollama"
            raw_model = raw_model or "nomic-embed-text"
        else:
            return None

    if not fmt:
        low_u = raw_url.lower()
        if "generativelanguage.googleapis.com" in low_u or ":embedcontent" in low_u:
            fmt = "gemini"
        elif "/api/embed" in low_u:
            fmt = "ollama"
        else:
            fmt = "openai"

    eff_model = raw_model or ("nomic-embed-text" if fmt == "ollama" else ("text-embedding-004" if fmt == "gemini" else "text-embedding-3-small"))
    if not _SAFE_MODEL_NAME_RE.fullmatch(eff_model) or ".." in eff_model:
        return None
    client = DenseCodeEmbeddingClient(endpoint_url=raw_url, api_key=api_key, model=eff_model, fmt=fmt)
    return client.model_name, client.embed_texts


_DEFAULT_LOCAL_EMBEDDER = LocalSemanticCodeEmbedder()


def default_semantic_embed_text_fn() -> Callable[[str], list[float]]:
    """Return a lazy single-text semantic embedder preserving vector-space identity."""
    lock = threading.Lock()
    state: dict[str, Any] = {"resolved": False, "configured": None}

    def _get_configured() -> tuple[str, Callable[[Sequence[str]], list[list[float]]]] | None:
        if state["resolved"]:
            return state["configured"]
        with lock:
            if not state["resolved"]:
                state["configured"] = resolve_configured_embed_fn()
                state["resolved"] = True
            return state["configured"]

    class _LazyEmbedder:
        @property
        def embedding_model_id(self) -> str:
            cfg = _get_configured()
            return cfg[0] if cfg is not None else _DEFAULT_LOCAL_EMBEDDER.model_name

        def __call__(self, text: str) -> list[float]:
            cfg = _get_configured()
            if cfg is not None:
                vecs = cfg[1]([text])
                return vecs[0] if vecs and vecs[0] else []
            return _DEFAULT_LOCAL_EMBEDDER.embed_text(text)

    return _LazyEmbedder()


def _pack_vector(vec: Sequence[float]) -> bytes:
    if not vec:
        return b""
    return struct.pack(f"<{len(vec)}f", *(float(x) for x in vec))


def _unpack_vector(blob: bytes) -> list[float]:
    if not blob or len(blob) % 4 != 0:
        return []
    cnt = len(blob) // 4
    return list(struct.unpack(f"<{cnt}f", blob))


def _cosine_similarity(q: Sequence[float], v: Sequence[float]) -> float:
    if not q or not v or len(q) != len(v):
        return 0.0
    dot = sum(a * b for a, b in zip(q, v))
    nq = math.sqrt(sum(a * a for a in q))
    nv = math.sqrt(sum(b * b for b in v))
    if nq <= 0.0 or nv <= 0.0:
        return 0.0
    return dot / (nq * nv)


def _extract_symbol_chunks_for_text(
    relpath: str,
    text: str,
    lang: str,
    symbols: Sequence["RepoSymbol"],
) -> list[tuple[str, str, int, int | None, str, str, str]]:
    """Build ``(qualname, kind, line, end_line, docstring, snippet, embed_input)`` tuples."""
    if not symbols:
        return []
    lines = _line_texts(relpath, text)
    n_lines = len(lines)
    doc_by_line: dict[int, str] = {}
    if lang == "python" and text:
        try:
            tree = ast.parse(text, filename=relpath)
            for node in ast.walk(tree):
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    doc = ast.get_docstring(node, clean=True)
                    if doc:
                        doc_by_line[int(node.lineno)] = doc[:1000]
        except SyntaxError:
            pass

    out: list[tuple[str, str, int, int | None, str, str, str]] = []
    for sym in symbols:
        start_idx = max(0, int(sym.line) - 1)
        end_idx = min(n_lines, int(sym.end_line) if sym.end_line else start_idx + 24)
        if end_idx <= start_idx:
            end_idx = min(n_lines, start_idx + 12)
        end_idx = min(end_idx, start_idx + 48)
        snippet = "\n".join(lines[start_idx:end_idx])[:2000]

        doc = doc_by_line.get(int(sym.line), "")
        if not doc and start_idx > 0:
            comments: list[str] = []
            idx = start_idx - 1
            while idx >= 0 and len(comments) < 4:
                stripped = lines[idx].strip()
                if stripped.startswith(("//", "#", "*")):
                    comments.append(stripped.lstrip("/*# "))
                    idx -= 1
                else:
                    break
            if comments:
                doc = " ".join(reversed(comments))[:1000]

        embed_text = f"{sym.qualname} {sym.kind} {relpath} {sym.signature}\n{doc}\n{snippet}"
        out.append((sym.qualname, sym.kind, int(sym.line), sym.end_line, doc, snippet, embed_text))
    return out


def clear_repo_map_cache() -> None:
    """Clear the process-level PageRank repo_map render cache."""
    with _REPO_MAP_CACHE_LOCK:
        _REPO_MAP_CACHE.clear()


def invalidate_repo_map_for_root(root: Path | str) -> int:
    """Evict cached PageRank repo_map renders for ``root``."""
    resolved = str(Path(root).resolve())
    removed = 0
    with _REPO_MAP_CACHE_LOCK:
        for key in [k for k in _REPO_MAP_CACHE if k[0] == resolved]:
            _REPO_MAP_CACHE.pop(key, None)
            removed += 1
    return removed


def _tokenize_identifier(text: str) -> list[str]:
    tokens: list[str] = []
    for raw in re.split(r"[^A-Za-z0-9]+", str(text or "")):
        if not raw:
            continue
        low = raw.lower()
        tokens.append(low)
        sub = [m.group(0).lower() for m in _IDENT_SPLIT_RE.finditer(raw)]
        if len(sub) > 1:
            tokens.extend(sub)
    return tokens


#: A name with more definitions than this says nothing about which one is meant.
MOST_DEFINITIONS = 3
#: Names of one text that are looked up.
_MOST_NAMES = 8
_NAME = re.compile(r"[A-Za-z_]\w*(?:(?:\.|::)[A-Za-z_]\w*)*(?:\(\))?", re.ASCII)
# It begins where its characters begin: tried at each of them, a pasted line of 40,000 took 7 s.
_FILE = re.compile(r"(?<![\w./\\-])[\w./\\-]+\.\w+", re.ASCII)
_JOINED_WORDS = re.compile(r"[A-Za-z0-9]_+[A-Za-z0-9]|[a-z0-9][A-Z]|[A-Z][a-z]+[A-Z]")


def _written_file(name: str) -> str:
    """A file name of a text with ``/`` between its folders and none in front."""
    return name.replace("\\", "/").lstrip("./")


def names_as_code(text: str) -> tuple[list[tuple[str, str, bool]], list[str]]:
    """The names a text writes as code, and the source files it names.

    A name is written as code when it joins words (``load_user``,
    ``UserStore``) or is called (``load()``), or stands behind a class or a
    module (``UserStore.load``). Each comes with that qualifier and with
    whether it would do without it.
    """
    files = [name for name in map(_written_file, _FILE.findall(text))
             if Path(name).suffix.lower() in _SUPPORTED_SUFFIXES]
    names: dict[tuple[str, str, bool], None] = {}
    for written in _NAME.findall(_FILE.sub(lambda m: " " if _written_file(m.group(0)) in files else m.group(0), text)):
        whole = written.removesuffix("()")
        qualifier, _, name = whole.replace("::", ".").rpartition(".")
        by_itself = len(name) >= 3 and (whole != written or bool(_JOINED_WORDS.search(name)))
        if by_itself or (qualifier and len(name) >= 3):
            names[qualifier.rpartition(".")[2], name, by_itself] = None
        if len(names) >= _MOST_NAMES:
            break
    return list(names), files


#: The BM25 score of a symbol whose name holds the query without having it as a word.
_PART_OF_A_NAME = 0.25


def _bm25_part(freq: int, doc_freq: int, n_docs: int, length: int, avgdl: float) -> float:
    """What one word of the query adds to the score of a symbol with ``length`` words."""
    idf = math.log(1.0 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))
    denom = freq + 1.5 * (1.0 - 0.75 + 0.75 * (length / avgdl))
    return idf * ((freq * 2.5) / denom)


def _name_bonus(q_lower: str, name_low: str, qual_low: str) -> float:
    if not q_lower:
        return 0.0
    if q_lower in (name_low, qual_low):
        return 0.35
    return 0.15 if name_low.startswith(q_lower) else 0.0


def _combined(bm25: float, max_bm25: float, rank: float, max_rank: float, asked: bool, bonus: float) -> float:
    rank_norm = (rank / max_rank) if max_rank > 0.0 else 0.0
    if not asked:
        return rank_norm + bonus
    return 0.72 * ((bm25 / max_bm25) if max_bm25 > 0.0 else 0.0) + 0.28 * rank_norm + bonus


def _scored_symbol(row: Any, combined: float, bm25: float, rank: float) -> dict[str, Any]:
    return {
        "relpath": str(row["relpath"]), "name": str(row["name"]), "qualname": str(row["qualname"]),
        "kind": str(row["kind"]), "line": int(row["line"]), "end_line": row["end_line"],
        "signature": str(row["signature"]),
        "score": round(combined, 6), "bm25_score": round(bm25, 6), "pagerank_score": round(rank, 8),
    }


@dataclass(frozen=True)
class RepoSymbol:
    relpath: str
    name: str
    qualname: str
    kind: str
    line: int
    end_line: int | None = None
    signature: str = ""


class _PythonASTExtractor(ast.NodeVisitor):
    def __init__(self, relpath: str) -> None:
        self.relpath = relpath
        self.symbols: list[RepoSymbol] = []
        self.imports: list[str] = []
        self.calls: list[tuple[str, str, int]] = []
        self._scope: list[str] = []

    def _qual(self, name: str) -> str:
        return ".".join([*self._scope, name]) if self._scope else name

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports.append(alias.name)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module:
            self.imports.append(node.module)
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qn = self._qual(node.name)
        self.symbols.append(RepoSymbol(
            relpath=self.relpath,
            name=node.name,
            qualname=qn,
            kind="class",
            line=int(node.lineno),
            end_line=getattr(node, "end_lineno", None),
        ))
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        qn = self._qual(node.name)
        kind = "method" if self._scope else "function"
        args = [a.arg for a in getattr(node.args, "args", ())]
        self.symbols.append(RepoSymbol(
            relpath=self.relpath,
            name=node.name,
            qualname=qn,
            kind=kind,
            line=int(node.lineno),
            end_line=getattr(node, "end_lineno", None),
            signature=f"({', '.join(args)})",
        ))
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def visit_Call(self, node: ast.Call) -> None:
        callee = ""
        if isinstance(node.func, ast.Name):
            callee = node.func.id
        elif isinstance(node.func, ast.Attribute):
            callee = node.func.attr
        if callee:
            caller = ".".join(self._scope) if self._scope else "<module>"
            self.calls.append((caller, callee, int(node.lineno)))
        self.generic_visit(node)


def _norm_sig(params: str) -> str:
    cleaned = ", ".join(part.strip() for part in params.replace("\n", " ").split(",") if part.strip())
    return f"({cleaned})" if cleaned else "()"


def _extract_brace_calls(
    lines: list[str],
    symbols: list[RepoSymbol],
) -> list[tuple[str, str, int]]:
    def_lines = {s.line: s.qualname for s in symbols}
    sorted_defs = sorted((s.line, s.qualname) for s in symbols)
    calls: list[tuple[str, str, int]] = []
    idx = 0
    current_caller = "<module>"
    for lineno, raw in enumerate(lines, start=1):
        while idx < len(sorted_defs) and sorted_defs[idx][0] <= lineno:
            current_caller = sorted_defs[idx][1]
            idx += 1
        stripped = raw.strip()
        if not stripped or stripped.startswith(("//", "/*", "*", "#")):
            continue
        def_name = def_lines.get(lineno)
        for m in _CALL_PATTERN.finditer(raw):
            callee = m.group(1)
            if callee in _CALL_SKIP_KEYWORDS:
                continue
            if def_name and (callee == def_name or def_name.endswith(f".{callee}")):
                # Skip declaration token itself on the definition line
                continue
            calls.append((current_caller, callee, lineno))
    return calls


def _extract_ts_js(relpath: str, text: str) -> tuple[list[RepoSymbol], list[str], list[tuple[str, str, int]]]:
    lines = _line_texts(relpath, text)
    line_deltas = [0] * len(lines)
    for cur_idx, _col, ch in _iter_code_chars(lines):
        if ch == "{":
            line_deltas[cur_idx] += 1
        elif ch == "}":
            line_deltas[cur_idx] -= 1
    symbols: list[RepoSymbol] = []
    imports: list[str] = []
    current_class: str | None = None
    class_depth = 0
    brace_depth = 0
    for lineno, raw in enumerate(lines, start=1):
        for m in _TS_IMPORT_RE.finditer(raw):
            tgt = m.group(1) or m.group(2)
            if tgt:
                imports.append(tgt)
        cm = _TS_CLASS_RE.match(raw)
        if cm:
            cname = cm.group(1)
            symbols.append(RepoSymbol(relpath=relpath, name=cname, qualname=cname, kind="class", line=lineno))
            current_class = cname
            class_depth = brace_depth + max(1, line_deltas[lineno - 1])
        else:
            tm = _TS_TYPE_RE.match(raw)
            if tm:
                tname = tm.group(2)
                symbols.append(RepoSymbol(relpath=relpath, name=tname, qualname=tname, kind=tm.group(1), line=lineno))
            else:
                fm = _TS_FUNC_RE.match(raw)
                if fm:
                    fname = fm.group(1)
                    symbols.append(
                        RepoSymbol(
                            relpath=relpath,
                            name=fname,
                            qualname=fname,
                            kind="function",
                            line=lineno,
                            signature=_norm_sig(fm.group(2)),
                        )
                    )
                else:
                    am = _TS_ARROW_RE.match(raw)
                    if am:
                        aname = am.group(1)
                        symbols.append(
                            RepoSymbol(
                                relpath=relpath,
                                name=aname,
                                qualname=aname,
                                kind="function",
                                line=lineno,
                                signature=_norm_sig(am.group(2)),
                            )
                        )
                    elif current_class is not None:
                        mm = _TS_METHOD_RE.match(raw)
                        if mm and mm.group(1) not in _CALL_SKIP_KEYWORDS and mm.group(1) != "constructor":
                            mname = mm.group(1)
                            symbols.append(
                                RepoSymbol(
                                    relpath=relpath,
                                    name=mname,
                                    qualname=f"{current_class}.{mname}",
                                    kind="method",
                                    line=lineno,
                                    signature=_norm_sig(mm.group(2)),
                                )
                            )
        brace_depth = max(0, brace_depth + line_deltas[lineno - 1])
        if current_class is not None and brace_depth < class_depth:
            current_class = None
    return symbols, sorted(set(imports)), _extract_brace_calls(lines, symbols)


def _extract_go(relpath: str, text: str) -> tuple[list[RepoSymbol], list[str], list[tuple[str, str, int]]]:
    lines = _line_texts(relpath, text)
    symbols: list[RepoSymbol] = []
    imports: list[str] = []
    in_import_block = False
    for lineno, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if stripped.startswith("import ("):
            in_import_block = True
            continue
        if in_import_block:
            if stripped.startswith(")"):
                in_import_block = False
                continue
            im = _GO_IMPORT_ITEM_RE.match(raw)
            if im:
                imports.append(im.group(1))
            continue
        sm = _GO_IMPORT_SINGLE_RE.match(raw)
        if sm:
            imports.append(sm.group(1))
            continue
        tm = _GO_TYPE_RE.match(raw)
        if tm:
            tname = tm.group(1)
            symbols.append(RepoSymbol(relpath=relpath, name=tname, qualname=tname, kind="class", line=lineno))
            continue
        fm = _GO_FUNC_RE.match(raw)
        if fm:
            recv, fname, params = fm.group(1), fm.group(2), fm.group(3)
            qual = f"{recv}.{fname}" if recv else fname
            kind = "method" if recv else "function"
            symbols.append(
                RepoSymbol(
                    relpath=relpath,
                    name=fname,
                    qualname=qual,
                    kind=kind,
                    line=lineno,
                    signature=_norm_sig(params),
                )
            )
    return symbols, sorted(set(imports)), _extract_brace_calls(lines, symbols)


def _extract_rust(relpath: str, text: str) -> tuple[list[RepoSymbol], list[str], list[tuple[str, str, int]]]:
    lines = _line_texts(relpath, text)
    symbols: list[RepoSymbol] = []
    imports: list[str] = []
    current_impl: str | None = None
    impl_depth = 0
    brace_depth = 0
    for lineno, raw in enumerate(lines, start=1):
        um = _RUST_USE_RE.match(raw)
        if um:
            imports.append(um.group(1).strip())
        else:
            mm = _RUST_MOD_RE.match(raw)
            if mm:
                imports.append(mm.group(1))
        tm = _RUST_TYPE_RE.match(raw)
        if tm:
            tname = tm.group(2)
            symbols.append(RepoSymbol(relpath=relpath, name=tname, qualname=tname, kind="class", line=lineno))
        else:
            im = _RUST_IMPL_RE.match(raw)
            if im:
                current_impl = im.group(1)
                impl_depth = brace_depth + max(1, raw.count("{") - raw.count("}"))
            else:
                fnm = _RUST_FN_RE.match(raw)
                if fnm:
                    fname, params = fnm.group(1), fnm.group(2)
                    qual = f"{current_impl}.{fname}" if current_impl else fname
                    kind = "method" if current_impl else "function"
                    symbols.append(
                        RepoSymbol(
                            relpath=relpath,
                            name=fname,
                            qualname=qual,
                            kind=kind,
                            line=lineno,
                            signature=_norm_sig(params),
                        )
                    )
        brace_depth += raw.count("{") - raw.count("}")
        if current_impl is not None and brace_depth < impl_depth:
            current_impl = None
    return symbols, sorted(set(imports)), _extract_brace_calls(lines, symbols)


def _extract_c_java(relpath: str, text: str, lang: str) -> tuple[list[RepoSymbol], list[str], list[tuple[str, str, int]]]:
    lines = _line_texts(relpath, text)
    symbols: list[RepoSymbol] = []
    imports: list[str] = []
    current_class: str | None = None
    class_depth = 0
    brace_depth = 0
    for lineno, raw in enumerate(lines, start=1):
        if lang == "java":
            jm = _JAVA_IMPORT_RE.match(raw)
            if jm:
                imports.append(jm.group(1))
        else:
            cm_inc = _CPP_INCLUDE_RE.match(raw)
            if cm_inc:
                imports.append(cm_inc.group(1))
        tm = _CJ_TYPE_RE.match(raw)
        if tm:
            tname = tm.group(2)
            symbols.append(RepoSymbol(relpath=relpath, name=tname, qualname=tname, kind="class", line=lineno))
            current_class = tname
            class_depth = brace_depth + max(1, raw.count("{") - raw.count("}"))
        else:
            fm = _CJ_FUNC_RE.match(raw)
            if fm and fm.group(1) not in _CALL_SKIP_KEYWORDS:
                fname, params = fm.group(1), fm.group(2)
                qual = f"{current_class}.{fname}" if current_class else fname
                kind = "method" if current_class else "function"
                symbols.append(
                    RepoSymbol(
                        relpath=relpath,
                        name=fname,
                        qualname=qual,
                        kind=kind,
                        line=lineno,
                        signature=_norm_sig(params),
                    )
                )
        brace_depth += raw.count("{") - raw.count("}")
        if current_class is not None and brace_depth < class_depth:
            current_class = None
    return symbols, sorted(set(imports)), _extract_brace_calls(lines, symbols)


class RepoCodeIndex:
    """Incremental WAL SQLite symbol/import/call-graph index keyed by ``(mtime_ns, size)``."""

    def __init__(
        self,
        root: Path | str,
        *,
        db_path: Path | str | None = None,
        embed_fn: Callable[[Sequence[str]], Sequence[Sequence[float]]] | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self._embedder = LocalSemanticCodeEmbedder()
        if embed_fn is not None:
            self._embed_fn = embed_fn
            self._embedding_model_name = f"custom:{getattr(embed_fn, '__qualname__', 'fn')}:{id(embed_fn)}"
        else:
            configured = resolve_configured_embed_fn()
            if configured is not None:
                self._embedding_model_name, self._embed_fn = configured
            else:
                self._embed_fn = None
                self._embedding_model_name = self._embedder.model_name
        repo_hash = hashlib.sha256(str(self.root).encode("utf-8")).hexdigest()[:16]
        self._repo_hash = repo_hash
        if db_path is None:
            from openprogram.state.paths import get_state_dir

            self.db_path = get_state_dir() / "repo_index" / f"{repo_hash}.sqlite"
        else:
            self.db_path = Path(db_path)
        self._lock = threading.Lock()
        self._closed = False
        self._in_use = 0
        self._close_pending = False
        self._last_refresh_at = 0.0
        #: The state of the database the ranks were computed for, and the ranks.
        self._ranks: tuple[tuple[int, int], dict[str, float]] | None = None

        from openprogram.state.relational import configured_relational_dialect, open_relational_store

        is_pg = configured_relational_dialect() == "postgres"
        self._rel: Any = None
        t_files = self._tbl_for(is_pg, "indexed_files")
        t_syms = self._tbl_for(is_pg, "symbols")
        t_imps = self._tbl_for(is_pg, "imports")
        t_calls = self._tbl_for(is_pg, "call_edges")
        t_chunks = self._tbl_for(is_pg, "symbol_chunks")
        t_meta = self._tbl_for(is_pg, "index_meta")
        id_col = "BIGSERIAL PRIMARY KEY" if is_pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
        int64_type = "BIGINT" if is_pg else "INTEGER"
        blob_type = "BYTEA" if is_pg else "BLOB"
        idx_prefix = f"ci_{self._repo_hash}_" if is_pg else "idx_"
        schema_sql = f"""
            CREATE TABLE IF NOT EXISTS {t_meta} (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS {t_files} (
                relpath TEXT PRIMARY KEY,
                mtime_ns {int64_type} NOT NULL,
                size {int64_type} NOT NULL,
                lang TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS {t_syms} (
                id {id_col},
                relpath TEXT NOT NULL,
                name TEXT NOT NULL,
                qualname TEXT NOT NULL,
                kind TEXT NOT NULL,
                line {int64_type} NOT NULL,
                end_line {int64_type},
                signature TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS {idx_prefix}symbols_name ON {t_syms}(name);
            CREATE INDEX IF NOT EXISTS {idx_prefix}symbols_relpath ON {t_syms}(relpath);
            CREATE TABLE IF NOT EXISTS {t_imps} (
                relpath TEXT NOT NULL,
                target TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS {idx_prefix}imports_target ON {t_imps}(target);
            CREATE TABLE IF NOT EXISTS {t_calls} (
                caller TEXT NOT NULL,
                callee TEXT NOT NULL,
                relpath TEXT NOT NULL,
                line {int64_type} NOT NULL
            );
            CREATE INDEX IF NOT EXISTS {idx_prefix}calls_caller ON {t_calls}(caller);
            CREATE INDEX IF NOT EXISTS {idx_prefix}calls_callee ON {t_calls}(callee);
            CREATE TABLE IF NOT EXISTS {t_chunks} (
                id {id_col},
                relpath TEXT NOT NULL,
                qualname TEXT NOT NULL,
                kind TEXT NOT NULL,
                line {int64_type} NOT NULL,
                end_line {int64_type},
                docstring TEXT NOT NULL DEFAULT '',
                snippet TEXT NOT NULL DEFAULT '',
                vector_blob {blob_type} NOT NULL,
                embedding_model TEXT NOT NULL DEFAULT 'local-code-v1'
            );
            CREATE INDEX IF NOT EXISTS {idx_prefix}chunks_relpath ON {t_chunks}(relpath);
        """
        self._has_fts5 = False
        self._has_words = False
        self._has_pgvector = False
        if is_pg:
            self._rel = open_relational_store("code_index", self.db_path)
            self._conn = self._rel
            with self._lock:
                self._rel.executescript(schema_sql)
                with contextlib.suppress(Exception):
                    self._rel.execute(
                        f"CREATE INDEX IF NOT EXISTS {idx_prefix}symbols_tok_gin "
                        f"ON {t_syms} USING GIN (to_tsvector('simple', replace(replace(replace("
                        f"coalesce(name,'') || ' ' || coalesce(qualname,'') || ' ' || coalesce(relpath,'') "
                        f"|| ' ' || coalesce(signature,''), '_', ' '), '.', ' '), '/', ' ')))"
                    )
                with contextlib.suppress(Exception):
                    has_ext = self._rel.fetchone("SELECT 1 FROM pg_extension WHERE extname = 'vector' LIMIT 1")
                    if has_ext is not None:
                        self._rel.execute(f"ALTER TABLE {t_chunks} ADD COLUMN IF NOT EXISTS vector_pg vector")
                        self._has_pgvector = True
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            with self._lock:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA busy_timeout=5000")
                self._conn.create_function("python_lower", 1, lambda text: str(text).lower(), deterministic=True)
                self._conn.executescript(schema_sql)
                with contextlib.suppress(sqlite3.OperationalError):
                    fts_cols = {
                        str(r[1])
                        for r in self._conn.execute("PRAGMA table_info(symbols_fts)").fetchall()
                    }
                    if fts_cols and "tokens" not in fts_cols:
                        self._conn.execute("DROP TABLE IF EXISTS symbols_fts")
                    self._conn.execute(
                        "CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts "
                        "USING fts5(relpath UNINDEXED, name, qualname, signature, tokens, tokenize='porter unicode61')"
                    )
                    self._has_fts5 = True
                    has_fts_rows = self._conn.execute("SELECT 1 FROM symbols_fts LIMIT 1").fetchone() is not None
                    if not has_fts_rows:
                        sym_rows = self._conn.execute(
                            f"SELECT relpath, name, qualname, signature FROM {t_syms}"
                        ).fetchall()
                        if sym_rows:
                            self._conn.execute("BEGIN IMMEDIATE")
                            try:
                                self._conn.executemany(
                                    "INSERT INTO symbols_fts (relpath, name, qualname, signature, tokens) "
                                    "VALUES (?, ?, ?, ?, ?)",
                                    [
                                        (
                                            r["relpath"],
                                            r["name"],
                                            r["qualname"],
                                            r["signature"],
                                            " ".join(
                                                _tokenize_identifier(
                                                    f"{r['name']} {r['qualname']} {r['relpath']} {r['signature']}"
                                                )
                                            ),
                                        )
                                        for r in sym_rows
                                    ],
                                )
                                self._conn.execute("COMMIT")
                            except Exception:
                                self._conn.execute("ROLLBACK")
                                raise
                self._has_words = self._open_symbol_words()

    def _open_symbol_words(self) -> bool:
        """The words of every symbol by word, so that ``hybrid_search`` reads only the entries of its query.

        ``symbols.words`` counts those of one symbol. A symbol without a count
        was written by an earlier version; the next ``hybrid_search`` enters it.
        """
        made = ("symbol_words", "symbol_word", "idx_symbols_not_entered")  # The index names the column too.
        if self._conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name IN (?, ?, ?)", made).fetchone()[0] == len(made):
            return True
        try:
            with self._tx():
                if "words" not in {str(r[1]) for r in self._conn.execute("PRAGMA table_info(symbols)")}:
                    self._conn.execute("ALTER TABLE symbols ADD COLUMN words INTEGER")
                self._conn.execute(
                    f"CREATE VIRTUAL TABLE IF NOT EXISTS symbol_words USING fts5(words, {_CONTENTLESS}tokenize='ascii')")
                self._conn.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS symbol_word USING fts5vocab(symbol_words, 'instance')")
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_symbols_not_entered ON symbols(id) WHERE words IS NULL")
        except sqlite3.OperationalError:
            _log.warning("%s keeps no words; each search reads every symbol", self.db_path, exc_info=True)
            return False
        return True

    def _enter_words_locked(self, rel: str | None = None) -> None:
        rows = self._conn.execute(
            "SELECT id, name, qualname, relpath, signature FROM symbols WHERE words IS NULL"
            + (" AND relpath = ?" if rel is not None else ""), (rel,) if rel is not None else ()).fetchall()
        entries = [(int(r[0]), _tokenize_identifier(f"{r[1]} {r[2]} {r[3]} {r[4]}")) for r in rows]
        self._conn.executemany("INSERT INTO symbol_words(rowid, words) VALUES (?, ?)",
                               [(number, " ".join(words)) for number, words in entries])
        self._conn.executemany("UPDATE symbols SET words = ? WHERE id = ?",
                               [(len(words), number) for number, words in entries])

    def _drop_symbols_locked(self, rel: str) -> None:
        t_syms = self._tbl("symbols")
        if self._has_words:
            self._conn.execute(
                f"DELETE FROM symbol_words WHERE rowid IN (SELECT id FROM {t_syms} WHERE relpath = ?)", (rel,))
        self._conn.execute(f"DELETE FROM {t_syms} WHERE relpath = ?", (rel,))

    def _tbl_for(self, is_pg: bool, base: str) -> str:
        return f"ci_{self._repo_hash}_{base}" if is_pg else base

    def _tbl(self, base: str) -> str:
        return f"ci_{self._repo_hash}_{base}" if self._rel is not None else base

    @contextlib.contextmanager
    def _tx(self):
        if self._rel is not None:
            with self._rel.transaction():
                yield
            return
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    @contextlib.contextmanager
    def _borrow(self):
        with self._lock:
            if self._closed:
                raise sqlite3.ProgrammingError("Cannot operate on a closed RepoCodeIndex")
            self._in_use += 1
        try:
            yield self
        finally:
            with self._lock:
                self._in_use = max(0, self._in_use - 1)
                if self._close_pending and self._in_use == 0 and not self._closed:
                    self._closed = True
                    self._conn.close()

    def _defer_or_close(self) -> None:
        with self._lock:
            if self._closed:
                return
            if self._in_use > 0:
                self._close_pending = True
                return
            self._closed = True
            self._conn.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._close_pending = False
            self._conn.close()

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def _get_meta_locked(self, key: str, default: str | None = None) -> str | None:
        t_meta = self._tbl("index_meta")
        row = self._conn.execute(f"SELECT value FROM {t_meta} WHERE key = ? LIMIT 1", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def _set_meta_locked(self, key: str, value: str) -> None:
        t_meta = self._tbl("index_meta")
        self._conn.execute(
            f"""
            INSERT INTO {t_meta} (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value)),
        )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        """Read a string value from ``index_meta``."""
        with self._lock:
            return self._get_meta_locked(key, default)

    def set_meta(self, key: str, value: str) -> None:
        """Persist a key/value pair in ``index_meta``."""
        with self._lock:
            with self._tx():
                self._set_meta_locked(key, value)

    def is_warmup_complete(self) -> bool:
        """Whether this index has completed a full (or prioritized-capped) warmup."""
        return self.get_meta("warmup_complete") == "1"

    def _collect_source_files(
        self,
        *,
        max_files: int,
        max_bytes: int,
        max_total_bytes: int | None = None,
    ) -> tuple[list[tuple[str, Path, str, int, int]], bool]:
        """Discover indexable source files via ``git ls-files`` fast path or pruned walk.

        Returns ``(files, truncated)``. When candidates exceed ``max_files``, selects
        files in deterministic priority order (primary source before tests/generated).
        """
        cap = max(1, int(max_files))
        found: list[tuple[str, Path, str, int, int]] = []
        truncated = False
        total_bytes = 0

        git_rels = _git_ls_source_relpaths(self.root)
        if git_rels is not None:
            ordered_rels = sorted(git_rels, key=_source_file_priority) if len(git_rels) > cap else git_rels
            for rel in ordered_rels:
                p = self.root / rel
                if p.is_symlink():
                    continue
                try:
                    if not p.resolve().is_relative_to(self.root):
                        continue
                    if not p.is_file():
                        continue
                    lang = _SUPPORTED_SUFFIXES.get(p.suffix.lower())
                    if lang is None:
                        continue
                    st = p.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_size > max_bytes:
                    continue
                if len(found) >= cap:
                    truncated = True
                    break
                if max_total_bytes is not None and total_bytes + int(st.st_size) > max_total_bytes:
                    truncated = True
                    continue
                total_bytes += int(st.st_size)
                found.append((rel, p, lang, int(st.st_mtime_ns), int(st.st_size)))
            return found, truncated

        ignore_fn = load_ignore_matcher(self.root)
        candidates: list[tuple[str, Path, str]] = []
        walk_cap = max(cap * 8, 100_000)
        visited = 0
        walk_truncated = False

        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                visited += 1
                if visited > walk_cap:
                    walk_truncated = True
                    break
                if d in _SKIP_DIRS or d.startswith("."):
                    continue
                dp = Path(dirpath) / d
                if is_directory_link(dp):
                    continue
                try:
                    d_rel = dp.relative_to(self.root).as_posix()
                    if ignore_fn(d_rel, True):
                        continue
                except ValueError:
                    continue
                kept_dirs.append(d)
            dirnames[:] = [] if walk_truncated else kept_dirs
            if walk_truncated:
                break
            for fname in sorted(filenames):
                visited += 1
                if visited > walk_cap:
                    walk_truncated = True
                    break
                p = Path(dirpath) / fname
                lang = _SUPPORTED_SUFFIXES.get(p.suffix.lower())
                if lang is None:
                    continue
                if p.is_symlink():
                    continue
                try:
                    rel = p.relative_to(self.root).as_posix()
                except ValueError:
                    continue
                if ignore_fn(rel, False):
                    continue
                candidates.append((rel, p, lang))
            if walk_truncated:
                break

        if len(candidates) > cap:
            candidates.sort(key=lambda item: _source_file_priority(item[0]))
        for rel, p, lang in candidates:
            try:
                if not p.resolve().is_relative_to(self.root):
                    continue
                if not p.is_file():
                    continue
                st = p.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_size > max_bytes:
                continue
            if len(found) >= cap:
                truncated = True
                break
            if max_total_bytes is not None and total_bytes + int(st.st_size) > max_total_bytes:
                truncated = True
                continue
            total_bytes += int(st.st_size)
            found.append((rel, p, lang, int(st.st_mtime_ns), int(st.st_size)))
        return found, (truncated or walk_truncated)

    def _iter_source_files(
        self,
        *,
        max_files: int = DEFAULT_MAX_FILES,
        max_bytes: int = 1_000_000,
        max_total_bytes: int | None = None,
    ) -> list[tuple[str, Path, str, int, int]]:
        files, _truncated = self._collect_source_files(
            max_files=max_files,
            max_bytes=max_bytes,
            max_total_bytes=max_total_bytes,
        )
        return files

    @staticmethod
    def _parse_file(relpath: str, path: Path, lang: str) -> tuple[list[RepoSymbol], list[str], list[tuple[str, str, int]]]:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return [], [], []
        ts_parsed = _try_tree_sitter_extract(relpath, text, lang)
        if ts_parsed is not None and (ts_parsed[0] or ts_parsed[1] or ts_parsed[2]):
            return ts_parsed
        if lang == "python":
            try:
                tree = ast.parse(text, filename=relpath)
            except SyntaxError:
                return [], [], []
            visitor = _PythonASTExtractor(relpath)
            visitor.visit(tree)
            return visitor.symbols, sorted(set(visitor.imports)), visitor.calls
        if lang in {"typescript", "javascript"}:
            return _extract_ts_js(relpath, text)
        if lang == "go":
            return _extract_go(relpath, text)
        if lang == "rust":
            return _extract_rust(relpath, text)
        if lang in {"java", "cpp"}:
            return _extract_c_java(relpath, text, lang)
        return [], [], []

    def _embed_texts_with_model(self, texts: Sequence[str]) -> tuple[list[list[float]], str]:
        if not texts:
            return [], self._embedding_model_name
        if self._embed_fn is not None:
            try:
                raw = self._embed_fn(texts)
            except Exception:
                _log.warning("custom embed_fn failed; degrading ranking", exc_info=True)
                raw = []
            if len(raw) == len(texts):
                out: list[list[float]] = []
                for row in raw:
                    vec: list[float] = []
                    for x in row:
                        val = float(x)
                        vec.append(val if math.isfinite(val) else 0.0)
                    out.append(vec)
                return out, self._embedding_model_name
            if self._embedding_model_name.startswith("dense:"):
                return self._embedder.embed_texts(texts), self._embedder.model_name
            return [], self._embedding_model_name
        return self._embedder.embed_texts(texts), self._embedder.model_name

    def _embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        vectors, _model = self._embed_texts_with_model(texts)
        return vectors

    def _build_chunk_rows(
        self,
        rel: str,
        path: Path,
        lang: str,
        syms: Sequence[RepoSymbol],
    ) -> list[tuple[Any, ...]]:
        """Extract and embed symbol chunks OUTSIDE DB locks/transactions."""
        if not syms:
            return []
        src_text = ""
        try:
            if not path.is_symlink() and path.resolve().is_relative_to(self.root):
                src_text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            src_text = ""
        chunk_specs = _extract_symbol_chunks_for_text(rel, src_text, lang, syms)
        vectors, model_name = self._embed_texts_with_model([c[6] for c in chunk_specs])
        return [
            (
                rel,
                qual,
                ckind,
                cline,
                cend,
                cdoc,
                csnip,
                _pack_vector(vectors[idx] if idx < len(vectors) else ()),
                model_name,
            )
            for idx, (qual, ckind, cline, cend, cdoc, csnip, _txt) in enumerate(chunk_specs)
        ]

    def _delete_relpath_locked(self, rel: str) -> bool:
        t_files = self._tbl("indexed_files")
        t_imps = self._tbl("imports")
        t_calls = self._tbl("call_edges")
        t_chunks = self._tbl("symbol_chunks")
        existed = self._conn.execute(
            f"SELECT 1 FROM {t_files} WHERE relpath = ? LIMIT 1",
            (rel,),
        ).fetchone() is not None
        self._drop_symbols_locked(rel)
        self._conn.execute(f"DELETE FROM {t_imps} WHERE relpath = ?", (rel,))
        self._conn.execute(f"DELETE FROM {t_calls} WHERE relpath = ?", (rel,))
        self._conn.execute(f"DELETE FROM {t_chunks} WHERE relpath = ?", (rel,))
        self._conn.execute(f"DELETE FROM {t_files} WHERE relpath = ?", (rel,))
        if self._has_fts5:
            with contextlib.suppress(sqlite3.OperationalError):
                self._conn.execute("DELETE FROM symbols_fts WHERE relpath = ?", (rel,))
        return existed

    def _upsert_parsed_locked(
        self,
        rel: str,
        lang: str,
        mtime_ns: int,
        size: int,
        syms: list[RepoSymbol],
        imps: list[str],
        calls: list[tuple[str, str, int]],
        chunk_rows: Sequence[tuple[Any, ...]] | None = None,
    ) -> None:
        t_files = self._tbl("indexed_files")
        t_syms = self._tbl("symbols")
        t_imps = self._tbl("imports")
        t_calls = self._tbl("call_edges")
        t_chunks = self._tbl("symbol_chunks")
        # A file's rows are written and removed together with its own row here, so
        # a file without one has nothing to remove: each file of a first index.
        if self._conn.execute(f"SELECT 1 FROM {t_files} WHERE relpath = ? LIMIT 1", (rel,)).fetchone() is not None:
            self._drop_symbols_locked(rel)
            self._conn.execute(f"DELETE FROM {t_imps} WHERE relpath = ?", (rel,))
            self._conn.execute(f"DELETE FROM {t_calls} WHERE relpath = ?", (rel,))
            self._conn.execute(f"DELETE FROM {t_chunks} WHERE relpath = ?", (rel,))
            if self._has_fts5:
                with contextlib.suppress(sqlite3.OperationalError):
                    self._conn.execute("DELETE FROM symbols_fts WHERE relpath = ?", (rel,))
        if syms:
            self._conn.executemany(
                f"INSERT INTO {t_syms} (relpath, name, qualname, kind, line, end_line, signature) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(s.relpath, s.name, s.qualname, s.kind, s.line, s.end_line, s.signature) for s in syms],
            )
            if self._has_words:
                self._enter_words_locked(rel)
            if self._has_fts5:
                with contextlib.suppress(sqlite3.OperationalError):
                    self._conn.executemany(
                        "INSERT INTO symbols_fts (relpath, name, qualname, signature, tokens) VALUES (?, ?, ?, ?, ?)",
                        [
                            (
                                s.relpath,
                                s.name,
                                s.qualname,
                                s.signature,
                                " ".join(
                                    _tokenize_identifier(f"{s.name} {s.qualname} {s.relpath} {s.signature}")
                                ),
                            )
                            for s in syms
                        ],
                    )
            if chunk_rows is None:
                chunk_rows = self._build_chunk_rows(rel, self.root / rel, lang, syms)
            if chunk_rows:
                if self._has_pgvector:
                    pg_rows = [
                        (
                            *cr,
                            (
                                "[" + ",".join(f"{float(v):.6f}" for v in _unpack_vector(cr[7])) + "]"
                                if cr[7]
                                else None
                            ),
                        )
                        for cr in chunk_rows
                    ]
                    self._conn.executemany(
                        f"INSERT INTO {t_chunks} (relpath, qualname, kind, line, end_line, docstring, snippet, vector_blob, embedding_model, vector_pg) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?::vector)",
                        pg_rows,
                    )
                else:
                    self._conn.executemany(
                        f"INSERT INTO {t_chunks} (relpath, qualname, kind, line, end_line, docstring, snippet, vector_blob, embedding_model) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        chunk_rows,
                    )
        if imps:
            self._conn.executemany(f"INSERT INTO {t_imps} (relpath, target) VALUES (?, ?)", [(rel, t) for t in imps])
        if calls:
            self._conn.executemany(
                f"INSERT INTO {t_calls} (caller, callee, relpath, line) VALUES (?, ?, ?, ?)",
                [(caller, callee, rel, line) for caller, callee, line in calls],
            )
        self._conn.execute(
            f"""
            INSERT INTO {t_files} (relpath, mtime_ns, size, lang) VALUES (?, ?, ?, ?)
            ON CONFLICT(relpath) DO UPDATE SET mtime_ns = excluded.mtime_ns, size = excluded.size, lang = excluded.lang
            """,
            (rel, mtime_ns, size, lang),
        )

    def refresh(
        self,
        *,
        max_files: int = DEFAULT_MAX_FILES,
        max_bytes: int = 1_000_000,
        max_total_bytes: int | None = None,
        mark_warmup_complete: bool | None = None,
    ) -> dict[str, int]:
        """Index new and changed files and prune deleted ones.

        ``max_files`` limits how many files are found. Those the index holds
        beyond them, from a caller with a higher limit, stay in it.
        """
        files, truncated = self._collect_source_files(
            max_files=max_files,
            max_bytes=max_bytes,
            max_total_bytes=max_total_bytes,
        )
        disk_map = {rel: (path, lang, mtime_ns, size) for rel, path, lang, mtime_ns, size in files}
        t_files = self._tbl("indexed_files")
        with self._lock:
            existing_rows = {
                str(r["relpath"]): (int(r["mtime_ns"]), int(r["size"]))
                for r in self._conn.execute(f"SELECT relpath, mtime_ns, size FROM {t_files}").fetchall()
            }
        stale_rels = set(existing_rows) - set(disk_map)
        if truncated or len(files) >= max_files:
            for rel in list(stale_rels):
                path = self.root / rel
                try:
                    st = path.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode) and st.st_size <= max_bytes:
                    stale_rels.discard(rel)
                    lang = _SUPPORTED_SUFFIXES[path.suffix.lower()]
                    disk_map[rel] = (path, lang, int(st.st_mtime_ns), int(st.st_size))
        parsed_updates: list[tuple[str, str, int, int, list[RepoSymbol], list[str], list[tuple[str, str, int]], list[tuple[Any, ...]]]] = []
        skipped = 0
        for rel, (path, lang, mtime_ns, size) in disk_map.items():
            if existing_rows.get(rel) == (mtime_ns, size):
                skipped += 1
                continue
            syms, imps, calls = self._parse_file(rel, path, lang)
            chunk_rows = self._build_chunk_rows(rel, path, lang, syms)
            parsed_updates.append((rel, lang, mtime_ns, size, syms, imps, calls, chunk_rows))

        reindexed = 0
        removed = 0
        with self._lock:
            with self._tx():
                for old_rel in stale_rels:
                    self._delete_relpath_locked(old_rel)
                    removed += 1
                for rel, lang, mtime_ns, size, syms, imps, calls, chunk_rows in parsed_updates:
                    self._upsert_parsed_locked(rel, lang, mtime_ns, size, syms, imps, calls, chunk_rows=chunk_rows)
                    reindexed += 1
                already_complete = self._get_meta_locked("warmup_complete") == "1"
                if mark_warmup_complete is True:
                    if disk_map:
                        self._set_meta_locked("warmup_complete", "1")
                        self._set_meta_locked("warmup_cap", str(max_files))
                        self._set_meta_locked("warmup_truncated", "1" if truncated else "0")
                elif mark_warmup_complete is False:
                    if not already_complete:
                        self._set_meta_locked("warmup_complete", "0")
                        self._set_meta_locked("warmup_cap", str(max_files))
                        self._set_meta_locked("warmup_truncated", "1" if truncated else "0")
                else:
                    if not truncated and disk_map:
                        self._set_meta_locked("warmup_complete", "1")
                        self._set_meta_locked("warmup_cap", str(max_files))
                        self._set_meta_locked("warmup_truncated", "0")
                    elif truncated and not already_complete:
                        self._set_meta_locked("warmup_complete", "0")
                        self._set_meta_locked("warmup_cap", str(max_files))
                        self._set_meta_locked("warmup_truncated", "1")
            self._last_refresh_at = time.monotonic()
        if reindexed or removed:
            invalidate_repo_map_for_root(self.root)
        return {"reindexed": reindexed, "skipped": skipped, "removed": removed}

    def refresh_if_stale(
        self,
        *,
        min_interval_s: float = 2.0,
        max_files: int = DEFAULT_MAX_FILES,
        max_bytes: int = 1_000_000,
        max_total_bytes: int | None = None,
        mark_warmup_complete: bool | None = None,
    ) -> dict[str, int]:
        """Refresh only when ``min_interval_s`` has elapsed since the previous scan."""
        now = time.monotonic()
        if self._last_refresh_at > 0.0 and (now - self._last_refresh_at) < max(0.0, float(min_interval_s)):
            return {"reindexed": 0, "skipped": 0, "removed": 0, "cached": 1}
        return self.refresh(
            max_files=max_files,
            max_bytes=max_bytes,
            max_total_bytes=max_total_bytes,
            mark_warmup_complete=mark_warmup_complete,
        )

    def _prepare_file_update(
        self,
        file_path: Path | str,
        *,
        max_bytes: int = 1_000_000,
    ) -> tuple[
        str,
        str | None,
        tuple[str, int, int, list[RepoSymbol], list[str], list[tuple[str, str, int]], list[tuple[Any, ...]]] | None,
    ]:
        """Resolve *file_path* within ``self.root`` and parse symbols/imports/calls outside ``self._lock``."""
        raw_path = Path(file_path)
        try:
            abs_path = raw_path if raw_path.is_absolute() else (self.root / raw_path)
            resolved_root = self.root
            resolved_parent = abs_path.parent.resolve()
            if not (resolved_parent == resolved_root or resolved_parent.is_relative_to(resolved_root)):
                return "ignored", None, None
            rel = (resolved_parent / abs_path.name).relative_to(resolved_root).as_posix()
        except Exception:
            return "ignored", None, None
        parts = Path(rel).parts
        if any(part in _SKIP_DIRS or part.startswith(".") for part in parts[:-1]):
            return "ignored", None, None
        lang = _SUPPORTED_SUFFIXES.get(abs_path.suffix.lower())
        if lang is None:
            return "ignored", None, None

        try:
            is_sym = abs_path.is_symlink()
            exists = abs_path.exists()
            is_f = abs_path.is_file()
        except OSError:
            is_sym, exists, is_f = False, False, False
        if is_sym or not exists or not is_f:
            return "delete", rel, None
        try:
            resolved_file = abs_path.resolve()
            if not resolved_file.is_relative_to(resolved_root):
                return "delete", rel, None
            st = abs_path.stat(follow_symlinks=False)
            if st.st_size > max_bytes:
                return "delete", rel, None
            syms, imps, calls = self._parse_file(rel, abs_path, lang)
            chunk_rows = self._build_chunk_rows(rel, abs_path, lang, syms)
            return "upsert", rel, (lang, int(st.st_mtime_ns), int(st.st_size), syms, imps, calls, chunk_rows)
        except OSError:
            return "delete", rel, None

    def refresh_file(self, file_path: Path | str, *, max_bytes: int = 1_000_000) -> str:
        """Surgically re-index or remove a single mutated workspace file."""
        action, rel, payload = self._prepare_file_update(file_path, max_bytes=max_bytes)
        if action == "ignored" or rel is None:
            return "ignored"

        removed = False
        reindexed = False
        with self._borrow():
            with self._lock:
                if self._closed:
                    return "ignored"
                with self._tx():
                    if action == "delete" or payload is None:
                        removed = self._delete_relpath_locked(rel)
                    else:
                        lang, mtime_ns, size_bytes, syms, imps, calls, chunk_rows = payload
                        self._upsert_parsed_locked(rel, lang, mtime_ns, size_bytes, syms, imps, calls, chunk_rows=chunk_rows)
                        reindexed = True
                self._last_refresh_at = time.monotonic()
        if reindexed or removed:
            invalidate_repo_map_for_root(self.root)
        if reindexed:
            return "reindexed"
        if removed:
            return "removed"
        return "ignored"

    def refresh_files(
        self,
        file_paths: Sequence[Path | str],
        *,
        max_bytes: int = 1_000_000,
    ) -> dict[str, int]:
        """Batch incremental re-index/removal of mutated workspace files in one transaction."""
        deduped_paths: list[Path | str] = []
        seen_raw: dict[str, int] = {}
        for fp in file_paths:
            raw = Path(fp)
            try:
                norm_key = str((raw.parent.resolve() / raw.name) if raw.is_absolute() else (self.root / raw).resolve())
            except OSError:
                norm_key = str(fp)
            if norm_key in seen_raw:
                deduped_paths[seen_raw[norm_key]] = fp
            else:
                seen_raw[norm_key] = len(deduped_paths)
                deduped_paths.append(fp)

        prepared_map: dict[
            str,
            tuple[
                str,
                str,
                tuple[str, int, int, list[RepoSymbol], list[str], list[tuple[str, str, int]], list[tuple[Any, ...]]] | None,
            ],
        ] = {}
        ignored = 0
        for fp in deduped_paths:
            action, rel, payload = self._prepare_file_update(fp, max_bytes=max_bytes)
            if action == "ignored" or rel is None:
                ignored += 1
                continue
            prepared_map[rel] = (action, rel, payload)
        prepared = list(prepared_map.values())

        if not prepared:
            return {"reindexed": 0, "removed": 0, "ignored": ignored}

        reindexed = 0
        removed = 0
        with self._borrow():
            with self._lock:
                if self._closed:
                    return {"reindexed": 0, "removed": 0, "ignored": ignored + len(prepared)}
                with self._tx():
                    for action, rel, payload in prepared:
                        if action == "delete" or payload is None:
                            if self._delete_relpath_locked(rel):
                                removed += 1
                        else:
                            lang, mtime_ns, size_bytes, syms, imps, calls, chunk_rows = payload
                            self._upsert_parsed_locked(
                                rel, lang, mtime_ns, size_bytes, syms, imps, calls, chunk_rows=chunk_rows
                            )
                            reindexed += 1
                if reindexed or removed:
                    self._last_refresh_at = time.monotonic()
        if reindexed or removed:
            invalidate_repo_map_for_root(self.root)
        return {"reindexed": reindexed, "removed": removed, "ignored": ignored}

    def _git_head_marker(self) -> str:
        git_entry = self.root / ".git"
        git_dir: Path | None = None
        if git_entry.is_dir():
            git_dir = git_entry
        elif git_entry.is_file():
            try:
                raw = git_entry.read_text(encoding="utf-8", errors="replace").strip()
                if raw.startswith("gitdir:"):
                    candidate = Path(raw[7:].strip())
                    git_dir = candidate if candidate.is_absolute() else (self.root / candidate)
            except OSError:
                return "no-git"
        if git_dir is None:
            return "no-git"
        head_file = git_dir / "HEAD"
        try:
            head_text = head_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return "no-git"
        if head_text.startswith("ref: "):
            ref_path = git_dir / head_text[5:].strip()
            try:
                return ref_path.read_text(encoding="utf-8", errors="replace").strip() or head_text
            except OSError:
                return head_text
        return head_text or "no-git"

    def fingerprint(self) -> str:
        """Deterministic SHA-256 of git HEAD + indexed file mtimes/sizes."""
        h = hashlib.sha256()
        h.update(self._git_head_marker().encode("utf-8"))
        t_files = self._tbl("indexed_files")
        with self._lock:
            rows = self._conn.execute(
                f"SELECT relpath, mtime_ns, size FROM {t_files} ORDER BY relpath ASC"
            ).fetchall()
        for r in rows:
            h.update(f"\n{r['relpath']}:{int(r['mtime_ns'])}:{int(r['size'])}".encode("utf-8"))
        return h.hexdigest()

    @staticmethod
    def _resolve_import_target(
        src: str,
        tgt: str,
        file_set: set[str],
        module_to_file: dict[str, str],
    ) -> str | None:
        raw = tgt.strip()
        if not raw:
            return None
        if raw.startswith("."):
            base = (Path(src).parent / raw).as_posix()
            # Normalize leading "./" or ".." segments purely lexically
            norm = os.path.normpath(base).replace("\\", "/")
            candidates = [norm]
            for ext in (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs", ".py", ".go", ".rs"):
                candidates.append(f"{norm}{ext}")
                candidates.append(f"{norm}/index{ext}")
            for cand in candidates:
                if cand in file_set:
                    return cand
        direct = module_to_file.get(raw)
        if direct:
            return direct
        slash_form = raw.lstrip("./").rstrip("/")
        if slash_form:
            for ext in ("", ".ts", ".tsx", ".js", ".jsx", ".py", ".go", ".rs", ".java", ".h", ".hpp"):
                cand = f"{slash_form}{ext}"
                if cand in file_set:
                    return cand
        for sep in (".", "::", "/"):
            if sep in raw:
                tail = raw.rsplit(sep, 1)[-1]
                if tail in module_to_file:
                    return module_to_file[tail]
        return None

    def _compute_pagerank_from_rows(
        self,
        files: list[str],
        sym_rows: Sequence[sqlite3.Row],
        imp_rows: Sequence[sqlite3.Row],
        call_rows: Sequence[sqlite3.Row],
        focus_paths: Sequence[str] = (),
    ) -> tuple[dict[str, float], dict[str, list[str]]]:
        if not files:
            return {}, {}
        file_set = set(files)
        sym_to_files: dict[str, set[str]] = {}
        file_symbols: dict[str, list[str]] = {f: [] for f in files}
        for r in sym_rows:
            rel = str(r["relpath"])
            name = str(r["name"])
            qual = str(r["qualname"])
            kind = str(r["kind"])
            if kind in {"class", "function", "interface", "struct", "trait"} or len(file_symbols.get(rel, ())) < 8:
                if qual not in file_symbols.get(rel, ()):
                    file_symbols.setdefault(rel, []).append(qual)
            sym_to_files.setdefault(name, set()).add(rel)

        out_edges: dict[str, set[str]] = {f: set() for f in files}
        for r in call_rows:
            src = str(r["relpath"])
            callee = str(r["callee"])
            for dst in sym_to_files.get(callee, ()):
                if dst != src and dst in file_set:
                    out_edges[src].add(dst)
        self._add_import_edges(out_edges, files, imp_rows)
        return self._ranks_of(files, out_edges, focus_paths), file_symbols

    def _add_import_edges(self, out_edges: dict[str, set[str]], files: list[str], imp_rows: Sequence[Any]) -> None:
        file_set = set(files)
        module_to_file: dict[str, str] = {}
        stem_counts: dict[str, int] = {}
        stem_first: dict[str, str] = {}
        for f in files:
            stem = f[:-3] if f.endswith(".py") else f.rsplit(".", 1)[0]
            dotted = stem.replace("/", ".")
            module_to_file[dotted] = f
            module_to_file[stem] = f
            if dotted.endswith(".__init__"):
                module_to_file[dotted[:-9]] = f
            short = Path(f).stem
            if short not in {"__init__", "index"}:
                stem_counts[short] = stem_counts.get(short, 0) + 1
                stem_first.setdefault(short, f)
        for short, count in stem_counts.items():
            if count == 1:
                module_to_file.setdefault(short, stem_first[short])
        for r in imp_rows:
            src = str(r["relpath"])
            tgt = str(r["target"])
            dst = self._resolve_import_target(src, tgt, file_set, module_to_file)
            if dst and dst != src and dst in file_set:
                out_edges[src].add(dst)

    @staticmethod
    def _ranks_of(files: list[str], out_edges: dict[str, set[str]], focus_paths: Sequence[str]) -> dict[str, float]:
        focus_set = {str(p).strip().replace("\\", "/") for p in focus_paths if str(p).strip()}
        weights = {f: (3.0 if f in focus_set else 1.0) for f in files}
        w_sum = sum(weights.values()) or 1.0
        pers = {f: weights[f] / w_sum for f in files}
        ranks = dict(pers)
        damping = 0.85
        for _ in range(15):
            new_ranks = {f: (1.0 - damping) * pers[f] for f in files}
            dangling = 0.0
            for src in files:
                nbrs = out_edges[src]
                if not nbrs:
                    dangling += ranks[src]
                else:
                    share = damping * ranks[src] / float(len(nbrs))
                    for dst in nbrs:
                        new_ranks[dst] += share
            if dangling > 0.0:
                for f in files:
                    new_ranks[f] += damping * dangling * pers[f]
            ranks = new_ranks
        return ranks

    def compute_pagerank(self, *, focus_paths: Sequence[str] = ()) -> dict[str, float]:
        """Compute deterministic file-level PageRank weights over indexed imports and call edges."""
        t_files = self._tbl("indexed_files")
        t_syms = self._tbl("symbols")
        t_imps = self._tbl("imports")
        t_calls = self._tbl("call_edges")
        with self._lock:
            file_rows = self._conn.execute(f"SELECT relpath FROM {t_files} ORDER BY relpath ASC").fetchall()
            sym_rows = self._conn.execute(
                f"SELECT relpath, name, qualname, kind, line FROM {t_syms} ORDER BY relpath ASC, line ASC"
            ).fetchall()
            imp_rows = self._conn.execute(f"SELECT relpath, target FROM {t_imps}").fetchall()
            call_rows = self._conn.execute(f"SELECT relpath, callee FROM {t_calls}").fetchall()
        files = [str(r["relpath"]) for r in file_rows]
        ranks, _ = self._compute_pagerank_from_rows(files, sym_rows, imp_rows, call_rows, focus_paths=focus_paths)
        return ranks

    def render_repo_map(
        self,
        *,
        max_tokens: int = 1200,
        focus_paths: Sequence[str] = (),
    ) -> str:
        """Render a deterministic, cache-stable PageRank repository symbol map within ``max_tokens``."""
        budget_tokens = max(64, int(max_tokens))
        focus_tuple = tuple(sorted({str(p).strip().replace("\\", "/") for p in focus_paths if str(p).strip()}))
        fp = self.fingerprint()
        cache_key = (str(self.root), fp, budget_tokens, focus_tuple)
        with _REPO_MAP_CACHE_LOCK:
            cached = _REPO_MAP_CACHE.get(cache_key)
            if cached is not None:
                _REPO_MAP_CACHE.move_to_end(cache_key)
                return cached

        t_files = self._tbl("indexed_files")
        t_syms = self._tbl("symbols")
        t_imps = self._tbl("imports")
        t_calls = self._tbl("call_edges")
        with self._lock:
            file_rows = self._conn.execute(
                f"SELECT relpath FROM {t_files} ORDER BY relpath ASC"
            ).fetchall()
            sym_rows = self._conn.execute(
                f"SELECT relpath, name, qualname, kind, line FROM {t_syms} ORDER BY relpath ASC, line ASC"
            ).fetchall()
            imp_rows = self._conn.execute(f"SELECT relpath, target FROM {t_imps}").fetchall()
            call_rows = self._conn.execute(f"SELECT relpath, callee FROM {t_calls}").fetchall()

        files = [str(r["relpath"]) for r in file_rows]
        if not files:
            return ""
        ranks, file_symbols = self._compute_pagerank_from_rows(
            files, sym_rows, imp_rows, call_rows, focus_paths=focus_tuple
        )

        ordered = sorted(files, key=lambda f: (-round(ranks[f], 10), f))
        char_budget = budget_tokens * 4
        lines: list[str] = []
        used = 0
        for rel in ordered:
            syms = file_symbols.get(rel, [])[:10]
            sym_str = ", ".join(syms) if syms else "(module)"
            line = f"{rel}: {sym_str}"
            add_len = len(line) + (1 if lines else 0)
            if lines and used + add_len > char_budget:
                break
            if not lines and len(line) > char_budget:
                line = line[: max(32, char_budget - 3)] + "..."
            lines.append(line)
            used += len(line) + 1
        rendered = "\n".join(lines)
        with _REPO_MAP_CACHE_LOCK:
            _REPO_MAP_CACHE[cache_key] = rendered
            _REPO_MAP_CACHE.move_to_end(cache_key)
            while len(_REPO_MAP_CACHE) > _REPO_MAP_CACHE_CAP:
                _REPO_MAP_CACHE.popitem(last=False)
        return rendered

    def search_symbols(self, query: str, *, kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        escaped = self._escape_like(query.strip())
        like = f"%{escaped}%"
        t_syms = self._tbl("symbols")
        sql = f"SELECT relpath, name, qualname, kind, line, end_line, signature FROM {t_syms} WHERE (name LIKE ? ESCAPE '\\' OR qualname LIKE ? ESCAPE '\\')"
        params: list[Any] = [like, like]
        if kind:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY name ASC, relpath ASC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
            return [asdict(RepoSymbol(
                relpath=str(r["relpath"]),
                name=str(r["name"]),
                qualname=str(r["qualname"]),
                kind=str(r["kind"]),
                line=int(r["line"]),
                end_line=r["end_line"],
                signature=str(r["signature"]),
            )) for r in rows]

    def hybrid_search(
        self,
        query: str,
        *,
        limit: int = 20,
        focus_paths: Sequence[str] = (),
        kind: str | None = None,
        include_semantic: bool = False,
    ) -> list[dict[str, Any]]:
        """Rank symbols using fused Okapi BM25 lexical relevance and file-level PageRank centrality."""
        if include_semantic:
            return self.semantic_search(
                query,
                limit=limit,
                focus_paths=focus_paths,
                kind=kind,
            )
        max_results = max(1, min(int(limit), 200))
        clean_query = query.strip()
        q_lower = clean_query.lower()
        q_tokens = list(dict.fromkeys(_tokenize_identifier(clean_query)))
        if not q_tokens and clean_query:
            q_tokens = [q_lower]
        focus_set = {str(p).strip().replace("\\", "/") for p in focus_paths if str(p).strip()}
        search = self._rank_by_words if self._has_words else self._rank_every_symbol
        return search(q_lower, q_tokens, focus_set, kind, max_results)

    def _rank_by_words(
        self, q_lower: str, q_tokens: list[str], focus_set: set[str], kind: str | None, max_results: int,
    ) -> list[dict[str, Any]]:
        """``hybrid_search`` from the entries of the query's words; the same results as ``_rank_every_symbol``."""
        of_kind, kind_value = (" AND s.kind = ?", (kind,)) if kind else ("", ())
        conn = self._conn
        with self._borrow(), self._lock:
            if conn.execute("SELECT 1 FROM symbols WHERE words IS NULL LIMIT 1").fetchone():
                with self._tx():
                    self._enter_words_locked()
            conn.execute("BEGIN")       # every read below sees one state of the index
            try:
                n_docs, total_len = conn.execute(
                    f"SELECT count(*), coalesce(sum(max(s.words, 1)), 0) FROM symbols s WHERE 1{of_kind}", kind_value,
                ).fetchone()
                if not n_docs:
                    return []
                avgdl = total_len / float(n_docs)
                found: dict[int, tuple[float, str, int]] = {}       # BM25, file and line of a symbol
                for token in q_tokens:
                    rows = conn.execute(
                        "SELECT s.id, count(*), max(s.words, 1), s.relpath, s.line "
                        "FROM symbol_word w CROSS JOIN symbols s ON s.id = w.doc "
                        f"WHERE w.term = ?{of_kind} GROUP BY w.doc", (token, *kind_value)).fetchall()
                    for number, freq, length, rel, line in rows:
                        so_far = found[number][0] if number in found else 0.0
                        found[number] = so_far + _bm25_part(freq, len(rows), n_docs, length, avgdl), rel, line
                exact: dict[int, float] = {}
                if q_lower:
                    lower = "lower" if q_lower.isascii() else "python_lower"
                    for number, name, qual, rel, line in conn.execute(
                            f"SELECT s.id, s.name, s.qualname, s.relpath, s.line FROM symbols s "
                            f"WHERE (instr({lower}(s.name), ?) OR instr({lower}(s.qualname), ?)){of_kind}",
                            (q_lower, q_lower, *kind_value)):
                        found.setdefault(number, (_PART_OF_A_NAME, rel, line))
                        exact[number] = _name_bonus(q_lower, name.lower(), qual.lower())
                else:
                    found = {number: (0.0, rel, line) for number, rel, line in conn.execute(
                        f"SELECT s.id, s.relpath, s.line FROM symbols s WHERE 1{of_kind}", kind_value)}
                ranks = self._ranks_locked(focus_set)
                max_pr = max(ranks.values(), default=1.0) or 1.0
                max_bm25 = max((bm25 for bm25, _, _ in found.values()), default=0.0)
                scored = [
                    (-_combined(bm25, max_bm25, ranks.get(rel, 0.0), max_pr, bool(q_tokens),
                                exact.get(number, 0.0) + (0.10 if rel in focus_set else 0.0)), rel, line, number)
                    for number, (bm25, rel, line) in found.items()
                ]
                items = []
                for negative, rel, _line, number in heapq.nsmallest(max_results, scored):
                    row = conn.execute(
                        "SELECT relpath, name, qualname, kind, line, end_line, signature FROM symbols WHERE id = ?",
                        (number,)).fetchone()
                    items.append(_scored_symbol(row, -negative, found[number][0], ranks.get(rel, 0.0)))
                return items
            finally:
                conn.execute("COMMIT")

    def _ranks_locked(self, focus_set: set[str]) -> dict[str, float]:
        """The rank of every file, computed again only after the index changed or for files in focus."""
        conn = self._conn
        state = (int(conn.execute("PRAGMA data_version").fetchone()[0]), conn.total_changes)
        if not focus_set and self._ranks is not None and self._ranks[0] == state:
            return self._ranks[1]
        files = [str(r[0]) for r in conn.execute("SELECT relpath FROM indexed_files ORDER BY relpath ASC")]
        out_edges: dict[str, set[str]] = {f: set() for f in files}
        defined_in: dict[str, set[str]] = {}
        for name, rel in conn.execute("SELECT DISTINCT name, relpath FROM symbols"):
            defined_in.setdefault(name, set()).add(rel)
        for src, callee in conn.execute("SELECT DISTINCT relpath, callee FROM call_edges"):
            if src in out_edges:
                out_edges[src] |= defined_in.get(callee, set())
        for src, targets in out_edges.items():
            targets.discard(src)
        self._add_import_edges(out_edges, files, conn.execute("SELECT relpath, target FROM imports").fetchall())
        ranks = self._ranks_of(files, out_edges, tuple(focus_set))
        if not focus_set:
            self._ranks = state, ranks
        return ranks

    def _rank_every_symbol(
        self, q_lower: str, q_tokens: list[str], focus_set: set[str], kind: str | None, max_results: int,
    ) -> list[dict[str, Any]]:
        """``hybrid_search`` where the database keeps no entries by word (Postgres): every symbol is read and split."""
        t_files = self._tbl("indexed_files")
        t_syms = self._tbl("symbols")
        t_imps = self._tbl("imports")
        t_calls = self._tbl("call_edges")
        with self._borrow():
            with self._lock:
                file_rows = self._conn.execute(f"SELECT relpath FROM {t_files} ORDER BY relpath ASC").fetchall()
                all_sym_rows = self._conn.execute(
                    f"SELECT relpath, name, qualname, kind, line, end_line, signature FROM {t_syms}"
                ).fetchall()
                imp_rows = self._conn.execute(f"SELECT relpath, target FROM {t_imps}").fetchall()
                call_rows = self._conn.execute(f"SELECT relpath, callee FROM {t_calls}").fetchall()

        sym_rows = [r for r in all_sym_rows if str(r["kind"]) == kind] if kind else all_sym_rows
        if not sym_rows:
            return []
        files = [str(r["relpath"]) for r in file_rows]
        ranks, _ = self._compute_pagerank_from_rows(
            files, all_sym_rows, imp_rows, call_rows, focus_paths=tuple(focus_set)
        )
        max_pr = max(ranks.values(), default=1.0) or 1.0

        docs: list[tuple[sqlite3.Row, dict[str, int], int]] = []
        df: dict[str, int] = {}
        total_len = 0
        for row in sym_rows:
            counts: dict[str, int] = {}
            tokens = _tokenize_identifier(f"{row['name']} {row['qualname']} {row['relpath']} {row['signature']}")
            for tok in tokens:
                counts[tok] = counts.get(tok, 0) + 1
            docs.append((row, counts, max(1, len(tokens))))
            total_len += max(1, len(tokens))
            for tok in counts:
                df[tok] = df.get(tok, 0) + 1

        avgdl = total_len / float(len(docs))
        raw_items: list[tuple[sqlite3.Row, float, float]] = []
        for row, counts, length in docs:
            name_low = str(row["name"]).lower()
            qual_low = str(row["qualname"]).lower()
            bm25 = 0.0
            for token in q_tokens:
                if token in counts:
                    bm25 += _bm25_part(counts[token], df[token], len(docs), length, avgdl)
            if q_tokens and bm25 == 0.0:
                if not (q_lower in name_low or q_lower in qual_low):
                    continue
                bm25 = _PART_OF_A_NAME
            bonus = _name_bonus(q_lower, name_low, qual_low) + (0.10 if str(row["relpath"]) in focus_set else 0.0)
            raw_items.append((row, bm25, bonus))

        max_bm25 = max((bm25 for _, bm25, _ in raw_items), default=0.0)
        scored: list[tuple[float, dict[str, Any]]] = []
        for row, bm25, bonus in raw_items:
            rank = ranks.get(str(row["relpath"]), 0.0)
            combined = _combined(bm25, max_bm25, rank, max_pr, bool(q_tokens), bonus)
            scored.append((combined, _scored_symbol(row, combined, bm25, rank)))
        scored.sort(key=lambda pair: (-pair[0], pair[1]["relpath"], int(pair[1]["line"])))
        return [item for _, item in scored[:max_results]]

    def definitions_named_in(self, text: str, *, limit: int = 4) -> list[dict[str, Any]]:
        """The definitions of the names ``text`` writes as code, in the order it writes them.

        A name defined in more than ``MOST_DEFINITIONS`` places that nothing
        else in the text tells apart is left out. It reads the entries of these
        names alone, whatever the size of the project.
        """
        names, files = names_as_code(text)
        # ``_FILE`` finds a full path behind the drive letter.
        here = _written_file(str(self.root).removeprefix(self.root.drive)) + "/"
        files = [file[len(here):] if os.path.normcase(file).startswith(os.path.normcase(here)) else file
                 for file in files]
        found: dict[tuple[str, int], dict[str, Any]] = {}
        t_syms = self._tbl("symbols")
        with self._borrow(), self._lock:
            for qualifier, name, by_itself in names:
                rows = [dict(row) for row in self._conn.execute(
                    f"SELECT relpath, name, qualname, kind, line, end_line, signature FROM {t_syms} "
                    "WHERE name = ? ORDER BY relpath, line LIMIT 200", (name,)).fetchall()]
                if qualifier:
                    within = [row for row in rows if row["qualname"].endswith(f"{qualifier}.{name}")
                              or Path(row["relpath"]).stem == qualifier]
                    rows = within or (rows if by_itself else [])
                if len(rows) > 1:
                    rows = [row for row in rows if any(f"/{row['relpath']}".endswith(f"/{file}") for file in files)] or rows
                if len(rows) <= MOST_DEFINITIONS:
                    for row in rows:
                        found.setdefault((row["relpath"], row["line"]), row)
        return list(found.values())[:limit]

    def as_it_is_now(self, symbol: dict[str, Any]) -> dict[str, Any] | None:
        """``symbol`` with the lines it has in its file now, or ``None`` when it is no longer there."""
        rel = str(symbol["relpath"])
        path = self.root / rel
        with self._borrow(), self._lock:
            row = self._conn.execute(
                f"SELECT mtime_ns, size FROM {self._tbl('indexed_files')} WHERE relpath = ?", (rel,)).fetchone()
        try:
            st = path.stat()
            if row is not None and (int(row["mtime_ns"]), int(row["size"])) == (st.st_mtime_ns, st.st_size):
                return symbol
            span = find_symbol_span(path, str(symbol["qualname"]))
        except (OSError, ValueError):
            return None
        return {**symbol, "line": span[0], "end_line": span[1], "signature": ""} if span else None

    def _ensure_chunks_current(self) -> None:
        model_name = self._embedding_model_name
        t_files = self._tbl("indexed_files")
        t_syms = self._tbl("symbols")
        t_chunks = self._tbl("symbol_chunks")
        with self._lock:
            missing = self._conn.execute(
                f"""
                SELECT DISTINCT f.relpath, f.lang
                FROM {t_files} f
                INNER JOIN {t_syms} s ON s.relpath = f.relpath
                LEFT JOIN {t_chunks} c ON c.relpath = f.relpath AND c.embedding_model = ?
                WHERE c.id IS NULL
                """,
                (model_name,),
            ).fetchall()
            if not missing:
                return
            work: list[tuple[str, str, list[RepoSymbol]]] = []
            for mrow in missing:
                rel = str(mrow["relpath"])
                lang = str(mrow["lang"])
                sym_rows = self._conn.execute(
                    f"SELECT relpath, name, qualname, kind, line, end_line, signature FROM {t_syms} WHERE relpath = ?",
                    (rel,),
                ).fetchall()
                syms = [
                    RepoSymbol(
                        relpath=str(r["relpath"]),
                        name=str(r["name"]),
                        qualname=str(r["qualname"]),
                        kind=str(r["kind"]),
                        line=int(r["line"]),
                        end_line=r["end_line"],
                        signature=str(r["signature"]),
                    )
                    for r in sym_rows
                ]
                if syms:
                    work.append((rel, lang, syms))

        built: list[tuple[str, list[tuple[Any, ...]]]] = []
        for rel, lang, syms in work:
            rows_to_insert = self._build_chunk_rows(rel, self.root / rel, lang, syms)
            if rows_to_insert:
                built.append((rel, rows_to_insert))
        if not built:
            return
        with self._lock:
            with self._tx():
                for rel, rows_to_insert in built:
                    self._conn.execute(f"DELETE FROM {t_chunks} WHERE relpath = ?", (rel,))
                    self._conn.executemany(
                        f"INSERT INTO {t_chunks} (relpath, qualname, kind, line, end_line, docstring, snippet, vector_blob, embedding_model) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        rows_to_insert,
                    )

    def semantic_search(
        self,
        query: str,
        *,
        limit: int = 20,
        focus_paths: Sequence[str] = (),
        kind: str | None = None,
        min_score: float = 0.0,
    ) -> list[dict[str, Any]]:
        """Search indexed symbols via 3-way Reciprocal Rank Fusion (semantic embedding + BM25 + PageRank)."""
        max_results = max(1, min(int(limit), 200))
        clean_query = str(query or "").strip()
        if clean_query:
            q_vecs, q_model = self._embed_texts_with_model([clean_query])
        else:
            q_vecs, q_model = [], self._embedding_model_name
        q_vec = q_vecs[0] if q_vecs else []

        t_files = self._tbl("indexed_files")
        t_syms = self._tbl("symbols")
        t_imps = self._tbl("imports")
        t_calls = self._tbl("call_edges")
        t_chunks = self._tbl("symbol_chunks")
        with self._borrow():
            self._ensure_chunks_current()
            with self._lock:
                total_sym_row = self._conn.execute(f"SELECT COUNT(*) FROM {t_syms}").fetchone()
                total_syms = int(total_sym_row[0] if total_sym_row is not None else 0)
                prefiltered_syms: list[Any] | None = None
                pgv_scores: dict[tuple[str, str, int], float] = {}
                if clean_query and total_syms > 200:
                    fts_terms = [t for t in _tokenize_identifier(clean_query) if t.isalnum() or "_" in t][:8]
                    if self._has_pgvector and self._rel is not None and q_vec:
                        vec_lit = "[" + ",".join(f"{float(v):.6f}" for v in q_vec) + "]"
                        with contextlib.suppress(Exception):
                            pgv_rows = self._conn.execute(
                                f"SELECT c.relpath, s.name, c.qualname, s.kind, c.line, s.end_line, s.signature, "
                                f"1.0 - (c.vector_pg <=> ?::vector) AS cos_sim "
                                f"FROM {t_chunks} c JOIN {t_syms} s "
                                f"ON s.relpath = c.relpath AND s.qualname = c.qualname AND s.line = c.line "
                                f"WHERE c.embedding_model = ? AND c.vector_pg IS NOT NULL "
                                f"ORDER BY c.vector_pg <=> ?::vector ASC LIMIT 200",
                                (vec_lit, q_model, vec_lit),
                            ).fetchall()
                            if pgv_rows:
                                prefiltered_syms = pgv_rows
                                for r in pgv_rows:
                                    pgv_scores[(str(r["relpath"]), str(r["qualname"]), int(r["line"]))] = float(
                                        r["cos_sim"] or 0.0
                                    )
                    if not prefiltered_syms and self._rel is not None and fts_terms:
                        pg_query = " | ".join(re.sub(r"[^a-z0-9]", "", t) for t in fts_terms if re.sub(r"[^a-z0-9]", "", t))
                        if pg_query:
                            with contextlib.suppress(Exception):
                                prefiltered_syms = self._conn.execute(
                                    f"SELECT relpath, name, qualname, kind, line, end_line, signature "
                                    f"FROM {t_syms} WHERE to_tsvector('simple', replace(replace(replace("
                                    f"coalesce(name,'') || ' ' || coalesce(qualname,'') || ' ' || coalesce(relpath,'') "
                                    f"|| ' ' || coalesce(signature,''), '_', ' '), '.', ' '), '/', ' ')) "
                                    f"@@ to_tsquery('simple', ?) LIMIT 200",
                                    (pg_query,),
                                ).fetchall()
                    elif self._has_fts5 and fts_terms:
                        fts_query = " OR ".join(f'"{t}"' for t in fts_terms)
                        with contextlib.suppress(sqlite3.OperationalError):
                            prefiltered_syms = self._conn.execute(
                                f"SELECT DISTINCT s.relpath, s.name, s.qualname, s.kind, s.line, s.end_line, s.signature "
                                f"FROM symbols_fts f JOIN {t_syms} s ON s.relpath = f.relpath AND s.qualname = f.qualname "
                                f"WHERE symbols_fts MATCH ? LIMIT 200",
                                (fts_query,),
                            ).fetchall()
                if prefiltered_syms:
                    all_sym_rows = prefiltered_syms
                    cand_rels = sorted({str(r["relpath"]) for r in all_sym_rows})
                    marks = ", ".join("?" for _ in cand_rels)
                    file_rows = self._conn.execute(
                        f"SELECT relpath FROM {t_files} WHERE relpath IN ({marks}) ORDER BY relpath ASC",
                        tuple(cand_rels),
                    ).fetchall()
                    imp_rows = self._conn.execute(
                        f"SELECT relpath, target FROM {t_imps} WHERE relpath IN ({marks})",
                        tuple(cand_rels),
                    ).fetchall()
                    call_rows = self._conn.execute(
                        f"SELECT relpath, callee FROM {t_calls} WHERE relpath IN ({marks})",
                        tuple(cand_rels),
                    ).fetchall()
                    chunk_rows = self._conn.execute(
                        f"SELECT relpath, qualname, line, docstring, snippet, vector_blob FROM {t_chunks} "
                        f"WHERE embedding_model = ? AND relpath IN ({marks})",
                        (q_model, *cand_rels),
                    ).fetchall()
                else:
                    file_rows = self._conn.execute(f"SELECT relpath FROM {t_files} ORDER BY relpath ASC").fetchall()
                    all_sym_rows = self._conn.execute(
                        f"SELECT relpath, name, qualname, kind, line, end_line, signature FROM {t_syms}"
                    ).fetchall()
                    imp_rows = self._conn.execute(f"SELECT relpath, target FROM {t_imps}").fetchall()
                    call_rows = self._conn.execute(f"SELECT relpath, callee FROM {t_calls}").fetchall()
                    chunk_rows = self._conn.execute(
                        f"SELECT relpath, qualname, line, docstring, snippet, vector_blob FROM {t_chunks} WHERE embedding_model = ?",
                        (q_model,),
                    ).fetchall()

        sym_rows = [r for r in all_sym_rows if str(r["kind"]) == kind] if kind else all_sym_rows
        if not sym_rows:
            return []

        files = [str(r["relpath"]) for r in file_rows]
        ranks, _ = self._compute_pagerank_from_rows(
            files, all_sym_rows, imp_rows, call_rows, focus_paths=focus_paths
        )
        chunk_map: dict[tuple[str, str, int], tuple[str, str, list[float]]] = {}
        for cr in chunk_rows:
            key = (str(cr["relpath"]), str(cr["qualname"]), int(cr["line"]))
            vec = _unpack_vector(bytes(cr["vector_blob"] or b""))
            chunk_map[key] = (str(cr["docstring"] or ""), str(cr["snippet"] or ""), vec)

        focus_set = {str(p).strip().replace("\\", "/") for p in focus_paths if str(p).strip()}
        q_lower = clean_query.lower()
        q_tokens = list(dict.fromkeys(_tokenize_identifier(clean_query)))
        if not q_tokens and clean_query:
            q_tokens = [q_lower]

        docs: list[tuple[sqlite3.Row, list[str]]] = []
        df: dict[str, int] = {}
        total_len = 0
        for row in sym_rows:
            key = (str(row["relpath"]), str(row["qualname"]), int(row["line"]))
            cdoc, csnip, _ = chunk_map.get(key, ("", "", []))
            doc_tokens = (
                _tokenize_identifier(str(row["name"]))
                + _tokenize_identifier(str(row["qualname"]))
                + _tokenize_identifier(str(row["relpath"]))
                + _tokenize_identifier(str(row["signature"]))
                + _tokenize_identifier(cdoc)
                + _tokenize_identifier(csnip)
            )
            docs.append((row, doc_tokens))
            total_len += max(1, len(doc_tokens))
            for tok in set(doc_tokens):
                df[tok] = df.get(tok, 0) + 1

        n_docs = len(docs)
        avgdl = (total_len / float(n_docs)) if n_docs else 1.0
        k1 = 1.5
        b = 0.75

        candidates: list[dict[str, Any]] = []
        for idx, (row, doc_tokens) in enumerate(docs):
            rel = str(row["relpath"])
            qual = str(row["qualname"])
            line = int(row["line"])
            name_low = str(row["name"]).lower()
            qual_low = qual.lower()
            cdoc, csnip, d_vec = chunk_map.get((rel, qual, line), ("", "", []))
            sim = pgv_scores.get((rel, qual, line))
            if sim is None:
                sim = _cosine_similarity(q_vec, d_vec) if q_vec and d_vec else 0.0

            bm25 = 0.0
            if q_tokens:
                dl = float(max(1, len(doc_tokens)))
                tf_map: dict[str, int] = {}
                for tok in doc_tokens:
                    tf_map[tok] = tf_map.get(tok, 0) + 1
                for qt in q_tokens:
                    freq = tf_map.get(qt, 0)
                    if freq <= 0:
                        continue
                    doc_freq = df.get(qt, 0)
                    idf = math.log(1.0 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))
                    denom = freq + k1 * (1.0 - b + b * (dl / avgdl))
                    bm25 += idf * ((freq * (k1 + 1.0)) / denom)
                if bm25 == 0.0 and q_lower and (q_lower in name_low or q_lower in qual_low):
                    bm25 = 0.25

            pr_val = ranks.get(rel, 0.0)
            candidates.append({
                "idx": idx,
                "row": row,
                "sem": sim,
                "bm25": bm25,
                "pr": pr_val,
                "doc": cdoc,
                "snip": csnip,
            })

        sem_order = sorted(candidates, key=lambda c: -c["sem"])
        bm25_order = sorted((c for c in candidates if c["bm25"] > 0.0), key=lambda c: -c["bm25"])
        pr_order = sorted(candidates, key=lambda c: -c["pr"])

        sem_rank = {c["idx"]: rank + 1 for rank, c in enumerate(sem_order)}
        bm25_rank = {c["idx"]: rank + 1 for rank, c in enumerate(bm25_order)}
        pr_rank = {c["idx"]: rank + 1 for rank, c in enumerate(pr_order)}

        rrf_k = 60.0
        scored: list[tuple[float, dict[str, Any]]] = []
        for cand in candidates:
            sim = float(cand["sem"])
            bm25 = float(cand["bm25"])
            pr_val = float(cand["pr"])
            if clean_query and sim <= 0.0 and bm25 <= 0.0:
                continue
            r_sem = (1.5 / (rrf_k + sem_rank[cand["idx"]])) if sim > 0.0 else 0.0
            r_bm25 = (1.2 / (rrf_k + bm25_rank[cand["idx"]])) if bm25 > 0.0 else 0.0
            r_pr = 0.4 / (rrf_k + pr_rank[cand["idx"]])
            focus_boost = 0.02 if str(cand["row"]["relpath"]) in focus_set else 0.0
            rrf_score = r_sem + r_bm25 + r_pr + focus_boost
            combined = rrf_score + max(0.0, sim) * 0.35
            if combined < float(min_score):
                continue
            row = cand["row"]
            item = asdict(
                RepoSymbol(
                    relpath=str(row["relpath"]),
                    name=str(row["name"]),
                    qualname=str(row["qualname"]),
                    kind=str(row["kind"]),
                    line=int(row["line"]),
                    end_line=row["end_line"],
                    signature=str(row["signature"]),
                )
            )
            item["score"] = round(combined, 6)
            item["rrf_score"] = round(rrf_score, 6)
            item["semantic_score"] = round(sim, 6)
            item["bm25_score"] = round(bm25, 6)
            item["pagerank_score"] = round(pr_val, 8)
            item["docstring"] = cand["doc"]
            item["snippet"] = cand["snip"]
            scored.append((combined, item))

        scored.sort(key=lambda pair: (-pair[0], pair[1]["relpath"], int(pair[1]["line"])))
        return [item for _, item in scored[:max_results]]

    def find_references(self, symbol: str, *, limit: int = 50) -> list[dict[str, Any]]:
        target = symbol.strip()
        t_calls = self._tbl("call_edges")
        with self._lock:
            rows = self._conn.execute(
                f"SELECT caller, callee, relpath, line FROM {t_calls} WHERE callee = ? OR caller = ? ORDER BY relpath ASC, line ASC LIMIT ?",
                (target, target, max(1, min(int(limit), 500))),
            ).fetchall()
            return [dict(r) for r in rows]

    def call_graph(self, symbol: str, *, depth: int = 2) -> dict[str, Any]:
        visited: set[str] = set()
        frontier = [symbol.strip()]
        edges: list[dict[str, Any]] = []
        t_calls = self._tbl("call_edges")
        with self._lock:
            for _ in range(max(1, min(int(depth), 5))):
                next_frontier: list[str] = []
                for caller in frontier:
                    if not caller or caller in visited:
                        continue
                    visited.add(caller)
                    rows = self._conn.execute(
                        f"SELECT caller, callee, relpath, line FROM {t_calls} WHERE caller = ? OR caller LIKE ? ESCAPE '\\'",
                        (caller, f"%.{self._escape_like(caller)}"),
                    ).fetchall()
                    for r in rows:
                        edges.append(dict(r))
                        callee = str(r["callee"])
                        if callee not in visited:
                            next_frontier.append(callee)
                frontier = next_frontier
                if not frontier:
                    break
        return {"root": symbol, "edges": edges, "visited": sorted(visited)}

    @staticmethod
    def merge_lsp_call_edges(
        ast_graph: dict[str, Any],
        lsp_edges: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        """Deduplicate and merge warm LSP call-hierarchy edges onto an AST call graph."""
        def _safe_line(val: Any) -> int:
            try:
                return int(val or 0)
            except (TypeError, ValueError):
                return 0

        merged_edges: list[dict[str, Any]] = []
        seen: set[tuple[str, str, str, int]] = set()
        visited: set[str] = {str(v) for v in (ast_graph.get("visited") or ()) if v}
        if ast_graph.get("root"):
            visited.add(str(ast_graph["root"]))
        for raw in ast_graph.get("edges") or ():
            if not isinstance(raw, dict):
                continue
            caller = str(raw.get("caller") or "").strip()
            callee = str(raw.get("callee") or "").strip()
            relpath = str(raw.get("relpath") or "")
            line = _safe_line(raw.get("line"))
            key = (caller, callee, relpath, line)
            if not caller or not callee or key in seen:
                continue
            seen.add(key)
            merged_edges.append({**raw, "source": str(raw.get("source") or "ast")})
            visited.add(caller)
            visited.add(callee)
        added = 0
        for raw in lsp_edges:
            if not isinstance(raw, dict):
                continue
            caller = str(raw.get("caller") or "").strip()
            callee = str(raw.get("callee") or "").strip()
            relpath = str(raw.get("relpath") or "")
            line = _safe_line(raw.get("line"))
            key = (caller, callee, relpath, line)
            if not caller or not callee or key in seen:
                continue
            seen.add(key)
            merged_edges.append({
                "caller": caller,
                "callee": callee,
                "relpath": relpath,
                "line": line,
                "source": "lsp",
            })
            visited.add(caller)
            visited.add(callee)
            added += 1
        return {
            **ast_graph,
            "edges": merged_edges,
            "visited": sorted(visited),
            "lsp_enriched": added > 0,
        }

    @staticmethod
    def _is_test_relpath(relpath: str) -> bool:
        norm = str(relpath or "").replace("\\", "/")
        name = norm.rsplit("/", 1)[-1]
        parts = set(norm.split("/")[:-1])
        if name.startswith("test_") and name.endswith(".py"):
            return True
        if name.endswith("_test.py") or name.endswith("_test.go"):
            return True
        for suffix in (".test.ts", ".test.tsx", ".test.js", ".test.jsx", ".spec.ts", ".spec.tsx", ".spec.js", ".spec.jsx"):
            if name.endswith(suffix):
                return True
        return "tests" in parts and name.endswith(".py") and name != "__init__.py"

    def impact_analysis(
        self,
        changed_files: Sequence[str],
        *,
        depth: int = 3,
        max_impacted: int = 200,
    ) -> dict[str, Any]:
        """Compute transitive reverse-import and reverse-call impact across source and test files."""
        max_hops = max(1, min(int(depth), 6))
        limit = max(1, min(int(max_impacted), 1000))
        t_files = self._tbl("indexed_files")
        t_syms = self._tbl("symbols")
        t_imps = self._tbl("imports")
        t_calls = self._tbl("call_edges")
        with self._lock:
            file_rows = self._conn.execute(f"SELECT relpath FROM {t_files} ORDER BY relpath ASC").fetchall()
            files = [str(r["relpath"]) for r in file_rows]
            if not files:
                return {
                    "changed_files": [],
                    "depth": max_hops,
                    "impacted_files": [],
                    "impacted_source_files": [],
                    "impacted_test_files": [],
                    "impacted_symbols": [],
                    "hops": {},
                    "reasons": {},
                }
            file_set = set(files)
            sym_rows = self._conn.execute(f"SELECT relpath, name, qualname FROM {t_syms}").fetchall()
            imp_rows = self._conn.execute(f"SELECT relpath, target FROM {t_imps}").fetchall()
            call_rows = self._conn.execute(f"SELECT caller, callee, relpath FROM {t_calls}").fetchall()

        seeds: list[str] = []
        seen_seeds: set[str] = set()
        for raw in changed_files:
            txt = str(raw or "").strip()
            if not txt:
                continue
            cand_path = Path(txt)
            if cand_path.is_absolute():
                try:
                    rel = cand_path.resolve().relative_to(self.root).as_posix()
                except ValueError:
                    continue
            else:
                norm = os.path.normpath(txt.replace("\\", "/")).replace("\\", "/").lstrip("./")
                if norm.startswith("..") or os.path.isabs(norm):
                    continue
                rel = norm
            if rel in file_set and rel not in seen_seeds:
                seen_seeds.add(rel)
                seeds.append(rel)

        module_to_file: dict[str, str] = {}
        stem_counts: dict[str, int] = {}
        stem_first: dict[str, str] = {}
        for f in files:
            stem = f[:-3] if f.endswith(".py") else f.rsplit(".", 1)[0]
            dotted = stem.replace("/", ".")
            module_to_file[dotted] = f
            module_to_file[stem] = f
            if dotted.endswith(".__init__"):
                module_to_file[dotted[:-9]] = f
            short = Path(f).stem
            if short not in {"__init__", "index"}:
                stem_counts[short] = stem_counts.get(short, 0) + 1
                stem_first.setdefault(short, f)
        for short, count in stem_counts.items():
            if count == 1:
                module_to_file.setdefault(short, stem_first[short])

        rev_dependents: dict[str, list[tuple[str, str]]] = {}
        for r in imp_rows:
            src = str(r["relpath"])
            tgt = str(r["target"])
            dst = self._resolve_import_target(src, tgt, file_set, module_to_file)
            if dst and dst != src and dst in file_set:
                rev_dependents.setdefault(dst, []).append((src, f"imports:{dst}"))

        file_sym_names: dict[str, list[str]] = {}
        sym_def_files: dict[str, set[str]] = {}
        for r in sym_rows:
            rel = str(r["relpath"])
            name = str(r["name"])
            qual = str(r["qualname"])
            file_sym_names.setdefault(rel, [])
            if qual not in file_sym_names[rel]:
                file_sym_names[rel].append(qual)
            sym_def_files.setdefault(name, set()).add(rel)
            sym_def_files.setdefault(qual, set()).add(rel)

        for r in call_rows:
            caller_rel = str(r["relpath"])
            callee = str(r["callee"])
            for def_rel in sym_def_files.get(callee, ()):
                if def_rel != caller_rel and def_rel in file_set:
                    rev_dependents.setdefault(def_rel, []).append((caller_rel, f"calls:{callee}"))

        hops: dict[str, int] = {s: 0 for s in seeds}
        reasons: dict[str, str] = {s: "changed" for s in seeds}
        frontier = list(seeds)
        for step in range(1, max_hops + 1):
            next_frontier: list[str] = []
            for cur in frontier:
                for dep, why in sorted(rev_dependents.get(cur, ())):
                    if dep in hops:
                        continue
                    if len(hops) >= limit:
                        break
                    hops[dep] = step
                    reasons[dep] = why
                    next_frontier.append(dep)
                if len(hops) >= limit:
                    break
            frontier = next_frontier
            if not frontier or len(hops) >= limit:
                break

        impacted_files = sorted(hops.keys(), key=lambda f: (hops[f], f))
        impacted_tests = [f for f in impacted_files if self._is_test_relpath(f)]
        impacted_sources = [f for f in impacted_files if not self._is_test_relpath(f)]
        impacted_syms: list[str] = []
        seen_syms: set[str] = set()
        for f in impacted_files:
            for sym in file_sym_names.get(f, ()):
                if sym not in seen_syms:
                    seen_syms.add(sym)
                    impacted_syms.append(sym)
                    if len(impacted_syms) >= 200:
                        break
            if len(impacted_syms) >= 200:
                break

        return {
            "changed_files": seeds,
            "depth": max_hops,
            "impacted_files": impacted_files,
            "impacted_source_files": impacted_sources,
            "impacted_test_files": impacted_tests,
            "impacted_symbols": impacted_syms,
            "hops": hops,
            "reasons": reasons,
        }


def get_pooled_repo_index(
    root: Path | str,
    *,
    refresh: bool = False,
    min_interval_s: float = 0.0,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = 1_000_000,
    max_total_bytes: int | None = None,
    mark_warmup_complete: bool | None = None,
) -> RepoCodeIndex:
    """Return a warm pooled :class:`RepoCodeIndex` for ``root`` (bounded LRU pool)."""
    global _POOL_ATEXIT_REGISTERED
    resolved = Path(root).resolve()
    evicted: list[RepoCodeIndex] = []
    with _INDEX_POOL_LOCK:
        idx = _INDEX_POOL.get(resolved)
        if idx is not None and idx._closed:
            _INDEX_POOL.pop(resolved, None)
            idx = None
        if idx is None:
            idx = RepoCodeIndex(resolved)
            _INDEX_POOL[resolved] = idx
            if not _POOL_ATEXIT_REGISTERED:
                atexit.register(close_pooled_repo_indices)
                _POOL_ATEXIT_REGISTERED = True
            while len(_INDEX_POOL) > _INDEX_POOL_CAP:
                _, old_idx = _INDEX_POOL.popitem(last=False)
                evicted.append(old_idx)
        else:
            _INDEX_POOL.move_to_end(resolved)
    for old_idx in evicted:
        try:
            old_idx._defer_or_close()
        except Exception:
            _log.debug("evicted RepoCodeIndex close failed", exc_info=True)
    if refresh:
        if min_interval_s > 0.0:
            idx.refresh_if_stale(
                min_interval_s=min_interval_s,
                max_files=max_files,
                max_bytes=max_bytes,
                max_total_bytes=max_total_bytes,
                mark_warmup_complete=mark_warmup_complete,
            )
        else:
            idx.refresh(
                max_files=max_files,
                max_bytes=max_bytes,
                max_total_bytes=max_total_bytes,
                mark_warmup_complete=mark_warmup_complete,
            )
    return idx


def close_pooled_repo_indices() -> int:
    """Close and evict all pooled :class:`RepoCodeIndex` instances."""
    with _INDEX_POOL_LOCK:
        items = list(_INDEX_POOL.values())
        _INDEX_POOL.clear()
    closed = 0
    for idx in items:
        try:
            idx.close()
            closed += 1
        except Exception:
            _log.debug("pooled RepoCodeIndex close failed", exc_info=True)
    return closed


def notify_repo_files_changed(file_paths: Sequence[str | Path]) -> int:
    """Batch-refresh *file_paths* across already-open pooled indices without cold spawns."""
    resolved_paths: list[Path] = []
    for raw_in in file_paths:
        try:
            raw = Path(raw_in)
            resolved_paths.append((raw.parent.resolve() / raw.name) if raw.is_absolute() else (Path.cwd() / raw))
        except OSError:
            continue
    if not resolved_paths:
        return 0
    with _INDEX_POOL_LOCK:
        pooled = [idx for idx in _INDEX_POOL.values() if not idx._closed]
    updated = 0
    for idx in pooled:
        try:
            res = idx.refresh_files(resolved_paths)
            updated += int(res.get("reindexed", 0)) + int(res.get("removed", 0))
        except Exception:
            _log.debug("batch repo index refresh failed", exc_info=True)
    return updated


def notify_repo_file_changed(file_path: str | Path) -> int:
    """Incrementally re-index ``file_path`` across already-open pooled indices without cold spawns."""
    return notify_repo_files_changed([file_path])


def source_lines(file_path: str | Path, text: str) -> list[str]:
    """The lines symbol line numbers count, each with its terminator.

    Python's parser also ends a line at a lone carriage return, the others
    only at a newline. ``str.splitlines`` would break at a form feed and at
    U+2028 too.
    """
    universal = Path(file_path).suffix.lower() in {".py", ".pyi"}
    return list(io.StringIO(text, newline="" if universal else "\n"))


def _line_texts(file_path: str | Path, text: str) -> list[str]:
    return [line.rstrip("\r\n") for line in source_lines(file_path, text)]


def _iter_code_chars(
    lines: list[str],
    start_idx: int = 0,
    start_col: int = 0,
    *,
    is_rust: bool = False,
    is_go: bool = False,
):
    """Yield ``(line_idx, col, ch)`` for non-string, non-comment code characters.

    Preserves multi-line ``/* ... */`` block comments and multi-line backtick
    strings (JS/TS template literals with ``\\`` escapes and Go raw strings
    without ``\\`` escapes) across lines, and skips Rust lifetimes (``'a``).
    """
    in_block_comment = False
    in_backtick = False
    for cur_idx in range(start_idx, len(lines)):
        line = lines[cur_idx]
        i = start_col if cur_idx == start_idx else 0
        n = len(line)
        quote = ""
        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""
            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue
            if in_backtick:
                if not is_go and ch == "\\":
                    i += 2
                    continue
                if ch == "`":
                    in_backtick = False
                i += 1
                continue
            if quote:
                if ch == "\\":
                    i += 2
                    continue
                if ch == quote:
                    quote = ""
                i += 1
                continue
            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block_comment = True
                i += 2
                continue
            if ch == "`" and not is_rust:
                in_backtick = True
                i += 1
                continue
            if ch == "'":
                if is_rust:
                    if nxt == "\\" and i + 2 < n:
                        close_idx = line.find("'", i + 2)
                        if close_idx != -1 and close_idx - i <= 12:
                            i = close_idx + 1
                            continue
                    elif i + 2 < n and line[i + 2] == "'":
                        i += 3
                        continue
                    else:
                        i += 1
                        continue
                quote = ch
                i += 1
                continue
            if ch == '"':
                quote = ch
                i += 1
                continue
            yield cur_idx, i, ch
            i += 1


def _brace_balanced_end_line(
    lines: list[str],
    start_line: int,
    *,
    start_col: int = 0,
    is_rust: bool = False,
    is_go: bool = False,
) -> int:
    """Find 1-based closing brace line for a C/TS/JS/Go/Rust block starting at *(start_line, start_col)*."""
    idx = max(0, int(start_line) - 1)
    depth = 0
    seen_open = False
    for cur_idx, _col, ch in _iter_code_chars(lines, idx, start_col, is_rust=is_rust, is_go=is_go):
        if ch == "{":
            depth += 1
            seen_open = True
        elif ch == "}":
            depth -= 1
            if seen_open and depth <= 0:
                return cur_idx + 1
    return start_line


def find_symbol_span(
    file_path: str | Path,
    symbol_name: str,
    *,
    content: str | None = None,
) -> tuple[int, int, str] | None:
    """Resolve 1-based inclusive ``(start_line, end_line, qualname)`` for a symbol in *file_path*."""
    target = str(symbol_name or "").strip()
    if not target:
        return None
    p = Path(file_path)
    src = content
    if src is None:
        try:
            src = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
    ext = p.suffix.lower()
    if ext in {".py", ".pyi"}:
        try:
            tree = ast.parse(src, filename=str(p))
        except SyntaxError:
            return None
        py_matches: list[tuple[int, int, str, str]] = []
        scope: list[str] = []

        def _visit_py(node: ast.AST) -> None:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                nm = node.name
                qn = ".".join([*scope, nm]) if scope else nm
                dec_lines = [int(d.lineno) for d in getattr(node, "decorator_list", ()) or () if getattr(d, "lineno", None)]
                start_l = min([int(node.lineno), *dec_lines])
                end_l = int(getattr(node, "end_lineno", None) or node.lineno)
                py_matches.append((start_l, end_l, qn, nm))
                scope.append(nm)
                for ch in ast.iter_child_nodes(node):
                    _visit_py(ch)
                scope.pop()
                return
            for ch in ast.iter_child_nodes(node):
                _visit_py(ch)

        _visit_py(tree)
        exact = [(s_l, e_l, qn) for s_l, e_l, qn, _nm in py_matches if qn == target]
        if not exact and "." not in target:
            exact = [(s_l, e_l, qn) for s_l, e_l, qn, nm in py_matches if nm == target]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            opts = ", ".join(f"{qn}:{s_l}" for s_l, _e_l, qn in exact[:8])
            raise ValueError(f"ambiguous symbol {target!r}: matches {opts}")
        return None

    lang = _SUPPORTED_SUFFIXES.get(ext, "")
    syms: list[RepoSymbol] = []
    if lang:
        ts_res = _try_tree_sitter_extract(str(p), src, lang)
        if ts_res is not None:
            syms = ts_res[0]
        elif lang in {"typescript", "javascript"}:
            syms = _extract_ts_js(str(p), src)[0]
        elif lang == "go":
            syms = _extract_go(str(p), src)[0]
        elif lang == "rust":
            syms = _extract_rust(str(p), src)[0]
        elif lang in {"java", "cpp"}:
            syms = _extract_c_java(str(p), src, lang)[0]

    exact_hits = [s for s in syms if s.qualname == target]
    if not exact_hits and "." not in target:
        exact_hits = [s for s in syms if s.name == target]
    if not exact_hits:
        return None
    if len(exact_hits) > 1:
        opts = ", ".join(f"{s.qualname}:{s.line}" for s in exact_hits[:8])
        raise ValueError(f"ambiguous symbol {target!r}: matches {opts}")
    hit = exact_hits[0]
    s_line = max(1, int(hit.line))
    lines = _line_texts(str(p), src)
    if hit.end_line is not None and int(hit.end_line) >= s_line:
        e_line = min(len(lines), int(hit.end_line))
    else:
        e_line = _declaration_end_line(lines, s_line, lang=lang, kind=hit.kind)
    return s_line, max(s_line, e_line), hit.qualname


def _declaration_end_line(
    lines: list[str],
    start_line: int,
    *,
    lang: str = "",
    kind: str = "",
    is_rust: bool = False,
    stop_before: int | None = None,
) -> int:
    """Resolve 1-based inclusive end line for a brace-language declaration.

    Tracks ``paren_depth`` / ``bracket_depth`` so destructured parameters and
    wrapped calls (e.g. ``export const X = memo(function X({ a }: { a: number }) { ... })``)
    do not close prematurely; skips inline object return/variable types (e.g.
    ``): { ok: boolean } {`` or ``struct{ A int } {``); and preserves strings,
    block comments, and multi-line backtick literals across lines.
    """
    idx = max(0, int(start_line) - 1)
    is_rust = is_rust or lang == "rust"
    is_go = lang == "go"
    is_ts_js = lang in {"typescript", "javascript"}

    header_limit = min(len(lines), idx + 12)
    if stop_before is not None:
        header_limit = min(header_limit, max(idx + 1, int(stop_before) - 1))

    tokens = _iter_code_chars(lines, idx, 0, is_rust=is_rust, is_go=is_go)
    buffered: tuple[int, int, str] | None = None

    def _next_tok() -> tuple[int, int, str] | None:
        nonlocal buffered
        if buffered is not None:
            tok = buffered
            buffered = None
            return tok
        return next(tokens, None)

    def _peek_non_ws() -> tuple[int, int, str] | None:
        nonlocal buffered
        while True:
            tok = _next_tok()
            if tok is None:
                return None
            if not tok[2].isspace():
                buffered = tok
                return tok

    paren_depth = 0
    bracket_depth = 0
    in_type_annotation = kind == "type"
    last_close_line: int | None = None

    while True:
        tok = _next_tok()
        if tok is None:
            break
        cur_idx, _col, ch = tok
        if paren_depth == 0 and bracket_depth == 0 and cur_idx >= header_limit:
            break
        if ch.isspace():
            continue

        if ch == "(":
            paren_depth += 1
            continue
        if ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
                if paren_depth == 0:
                    last_close_line = cur_idx + 1
                    # After closing a multi-line parameter list or wrapper call,
                    # allow a few lines for a return type / opening brace, unless
                    # the statement already ends on this line or on the next declaration.
                    if cur_idx >= header_limit:
                        nxt = _peek_non_ws()
                        if nxt is None:
                            return cur_idx + 1
                        if nxt[0] == cur_idx and nxt[2] == ";":
                            return cur_idx + 1
                        if nxt[2] not in {"{", ":", "=", "-", ">"}:
                            return cur_idx + 1
                        header_limit = min(len(lines), cur_idx + 12)
            continue
        if ch == "[":
            bracket_depth += 1
            continue
        if ch == "]":
            if bracket_depth > 0:
                bracket_depth -= 1
            continue

        if paren_depth > 0 or bracket_depth > 0:
            continue

        if ch == ":" and is_ts_js:
            in_type_annotation = True
            continue
        if ch == "=" and is_ts_js:
            nxt = _peek_non_ws()
            if nxt is not None and nxt[0] == cur_idx and nxt[2] == ">":
                _next_tok()  # consume '>' of '=>'
                in_type_annotation = False
            elif kind != "type":
                in_type_annotation = False
            continue
        if ch == ";":
            return cur_idx + 1
        if ch == "{":
            # Balance this brace block directly from the shared scanner so multi-line
            # comments and backtick strings remain synchronized.
            depth = 1
            close_idx = cur_idx
            while depth > 0:
                inner = _next_tok()
                if inner is None:
                    return start_line
                if inner[2] == "{":
                    depth += 1
                elif inner[2] == "}":
                    depth -= 1
                    if depth == 0:
                        close_idx = inner[0]
            nxt = _peek_non_ws()
            if nxt is not None:
                n_idx, _n_col, n_ch = nxt
                # Inline object type / struct type / C++ initializer immediately followed by body '{'.
                if n_ch == "{" and (n_idx == close_idx or in_type_annotation):
                    continue
                # Inline TS type literal continuing with union/intersection/generic/array/assignment/arrow.
                if in_type_annotation and (
                    n_ch in {"|", "&", "=", ">", ","}
                    or (n_ch in {"[", "?"} and n_idx == close_idx)
                ):
                    continue
            return close_idx + 1

    return last_close_line if last_close_line is not None else start_line


def _extract_ts_exports(
    relpath: str,
    lines: list[str],
    existing_lines: set[int],
) -> list[RepoSymbol]:
    """Extract top-level JS/TS export declarations not already represented as classes/functions/types."""
    exports: list[RepoSymbol] = []
    line_deltas = [0] * len(lines)
    for cur_idx, _col, ch in _iter_code_chars(lines):
        if ch == "{":
            line_deltas[cur_idx] += 1
        elif ch == "}":
            line_deltas[cur_idx] -= 1

    brace_depth = 0
    for idx, raw in enumerate(lines):
        lineno = idx + 1
        if brace_depth == 0 and lineno not in existing_lines:
            vm = _TS_EXPORT_VAR_RE.match(raw)
            if vm:
                name = vm.group(1)
                exports.append(RepoSymbol(relpath=relpath, name=name, qualname=name, kind="export", line=lineno))
            else:
                lm = _TS_EXPORT_LIST_RE.match(raw)
                if lm:
                    names = [part.strip() for part in lm.group(1).split(",") if part.strip()]
                    label = ", ".join(names[:6]) + (", …" if len(names) > 6 else "")
                    if label:
                        exports.append(RepoSymbol(relpath=relpath, name=label, qualname=label, kind="export", line=lineno))
                else:
                    sm = _TS_EXPORT_STAR_RE.match(raw)
                    if sm:
                        alias, src_mod = sm.group(1), sm.group(2)
                        label = f"* as {alias} from {src_mod}" if alias else f"* from {src_mod}"
                        exports.append(RepoSymbol(relpath=relpath, name=label, qualname=label, kind="export", line=lineno))
                    else:
                        dm = _TS_EXPORT_DEFAULT_RE.match(raw)
                        if dm:
                            target = dm.group(1) or "default"
                            label = f"default {target}" if target != "default" else "default"
                            exports.append(RepoSymbol(relpath=relpath, name=label, qualname=label, kind="export", line=lineno))
        brace_depth = max(0, brace_depth + line_deltas[idx])
    return exports


SUPPORTED_OUTLINE_SUFFIXES: tuple[str, ...] = tuple(sorted({".pyi", *_SUPPORTED_SUFFIXES.keys()}))


def extract_file_outline(
    file_path: str | Path,
    *,
    content: str | None = None,
) -> tuple[str | None, list[RepoSymbol], str | None]:
    """Extract structural symbols with 1-based inclusive line ranges for *file_path*.

    Returns ``(language, symbols, error_note)``:
    - ``language`` is ``None`` when the file extension is unsupported.
    - ``error_note`` is non-``None`` on parse failure (e.g. Python ``SyntaxError``).
    """
    p = Path(file_path)
    ext = p.suffix.lower()
    if ext in {".py", ".pyi"}:
        lang = "python"
    else:
        lang = _SUPPORTED_SUFFIXES.get(ext) or None
    if lang is None:
        return None, [], None

    src = content
    if src is None:
        try:
            src = p.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return lang, [], f"{type(exc).__name__}: {exc}"

    if lang == "python":
        try:
            tree = ast.parse(src, filename=str(p))
        except SyntaxError as exc:
            line_hint = f" at line {exc.lineno}" if exc.lineno else ""
            return lang, [], f"syntax error{line_hint}"
        v = _PythonASTExtractor(str(p))
        v.visit(tree)
        symbols = list(v.symbols)
        for node in getattr(tree, "body", ()):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "__all__":
                        symbols.append(RepoSymbol(
                            relpath=str(p),
                            name="__all__",
                            qualname="__all__",
                            kind="export",
                            line=int(node.lineno),
                            end_line=int(getattr(node, "end_lineno", None) or node.lineno),
                        ))
        symbols.sort(key=lambda s: (s.line, s.qualname.count("."), s.qualname))
        return lang, symbols, None

    ts_res = _try_tree_sitter_extract(str(p), src, lang)
    if ts_res is not None:
        syms = list(ts_res[0])
    elif lang in {"typescript", "javascript"}:
        syms = list(_extract_ts_js(str(p), src)[0])
    elif lang == "go":
        syms = list(_extract_go(str(p), src)[0])
    elif lang == "rust":
        syms = list(_extract_rust(str(p), src)[0])
    elif lang in {"java", "cpp"}:
        syms = list(_extract_c_java(str(p), src, lang)[0])
    else:
        return None, [], None

    lines = _line_texts(str(p), src)
    if lang in {"typescript", "javascript"}:
        syms.extend(_extract_ts_exports(str(p), lines, {s.line for s in syms}))
    syms.sort(key=lambda s: (s.line, s.qualname.count("."), s.qualname))

    resolved: list[RepoSymbol] = []
    for idx, sym in enumerate(syms):
        s_line = max(1, int(sym.line))
        if sym.end_line is not None and int(sym.end_line) >= s_line:
            e_line = min(len(lines), int(sym.end_line)) if lines else s_line
        else:
            next_line = syms[idx + 1].line if idx + 1 < len(syms) else None
            e_line = _declaration_end_line(
                lines, s_line, lang=lang, kind=sym.kind, stop_before=next_line,
            )
            if lines:
                e_line = min(len(lines), max(s_line, e_line))
        resolved.append(RepoSymbol(
            relpath=sym.relpath,
            name=sym.name,
            qualname=sym.qualname,
            kind=sym.kind,
            line=s_line,
            end_line=e_line,
            signature=sym.signature,
        ))
    return lang, resolved, None


def list_file_symbol_names(
    file_path: str | Path,
    *,
    content: str | None = None,
    limit: int = 24,
) -> list[str]:
    """Return top-level/qualified symbol names discovered in *file_path*."""
    p = Path(file_path)
    src = content
    if src is None:
        try:
            src = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
    ext = p.suffix.lower()
    if ext in {".py", ".pyi"}:
        try:
            tree = ast.parse(src, filename=str(p))
        except SyntaxError:
            return []
        v = _PythonASTExtractor(str(p))
        v.visit(tree)
        return [s.qualname for s in v.symbols[:limit]]
    lang = _SUPPORTED_SUFFIXES.get(ext, "")
    if not lang:
        return []
    ts_res = _try_tree_sitter_extract(str(p), src, lang)
    if ts_res is not None:
        return [s.qualname for s in ts_res[0][:limit]]
    if lang in {"typescript", "javascript"}:
        return [s.qualname for s in _extract_ts_js(str(p), src)[0][:limit]]
    if lang == "go":
        return [s.qualname for s in _extract_go(str(p), src)[0][:limit]]
    if lang == "rust":
        return [s.qualname for s in _extract_rust(str(p), src)[0][:limit]]
    if lang in {"java", "cpp"}:
        return [s.qualname for s in _extract_c_java(str(p), src, lang)[0][:limit]]
    return []


__all__ = [
    "DEFAULT_MAX_FILES",
    "DenseCodeEmbeddingClient",
    "LocalSemanticCodeEmbedder",
    "RepoCodeIndex",
    "RepoSymbol",
    "SUPPORTED_OUTLINE_SUFFIXES",
    "check_tree_sitter_syntax",
    "clear_repo_map_cache",
    "clear_tree_sitter_languages",
    "close_pooled_repo_indices",
    "default_semantic_embed_text_fn",
    "extract_file_outline",
    "find_symbol_span",
    "get_pooled_repo_index",
    "invalidate_repo_map_for_root",
    "list_file_symbol_names",
    "load_ignore_matcher",
    "notify_repo_file_changed",
    "notify_repo_files_changed",
    "register_tree_sitter_language",
    "resolve_configured_embed_fn",
]
