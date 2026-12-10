"""Incremental AST & call-graph repository index backed by WAL SQLite."""
from __future__ import annotations

import ast
import atexit
from collections import OrderedDict
import contextlib
from dataclasses import asdict, dataclass
import hashlib
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import struct
import threading
import time
from typing import Any, Callable, Sequence

_log = logging.getLogger(__name__)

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
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s*\*?\s*([A-Za-z_]\w*)\s*\(([^)]*)\)"
)
_TS_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*(?:async\s+)?\(([^)]*)\)\s*(?::[^=]+)?=>"
)
_TS_METHOD_RE = re.compile(
    r"^\s*(?:public\s+|private\s+|protected\s+|static\s+|async\s+|readonly\s+|override\s+)*([A-Za-z_]\w*)\s*\(([^)]*)\)\s*(?::[^{;]+)?\{"
)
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
    """Zero-dependency local dense semantic code embedder with concept & subword hashing."""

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
        for tok in tokens:
            idx, sign = self._hash_feature(f"tok:{tok}")
            vec[idx % self.dim] += sign * 2.0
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
    lines = text.splitlines()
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
    lines = text.splitlines()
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
            class_depth = brace_depth + max(1, raw.count("{") - raw.count("}"))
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
        brace_depth += raw.count("{") - raw.count("}")
        if current_class is not None and brace_depth < class_depth:
            current_class = None
    return symbols, sorted(set(imports)), _extract_brace_calls(lines, symbols)


def _extract_go(relpath: str, text: str) -> tuple[list[RepoSymbol], list[str], list[tuple[str, str, int]]]:
    lines = text.splitlines()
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
    lines = text.splitlines()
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
    lines = text.splitlines()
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
        self._embed_fn = embed_fn
        self._embedder = LocalSemanticCodeEmbedder()
        self._embedding_model_name = (
            f"custom:{getattr(embed_fn, '__qualname__', 'fn')}:{id(embed_fn)}"
            if embed_fn is not None
            else self._embedder.model_name
        )
        if db_path is None:
            from openprogram.state.paths import get_state_dir

            repo_hash = hashlib.sha256(str(self.root).encode("utf-8")).hexdigest()[:16]
            self.db_path = get_state_dir() / "repo_index" / f"{repo_hash}.sqlite"
        else:
            self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._closed = False
        self._in_use = 0
        self._close_pending = False
        self._last_refresh_at = 0.0
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS indexed_files (
                    relpath TEXT PRIMARY KEY,
                    mtime_ns INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    lang TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS symbols (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    relpath TEXT NOT NULL,
                    name TEXT NOT NULL,
                    qualname TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    line INTEGER NOT NULL,
                    end_line INTEGER,
                    signature TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
                CREATE INDEX IF NOT EXISTS idx_symbols_relpath ON symbols(relpath);
                CREATE TABLE IF NOT EXISTS imports (
                    relpath TEXT NOT NULL,
                    target TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_imports_target ON imports(target);
                CREATE TABLE IF NOT EXISTS call_edges (
                    caller TEXT NOT NULL,
                    callee TEXT NOT NULL,
                    relpath TEXT NOT NULL,
                    line INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_calls_caller ON call_edges(caller);
                CREATE INDEX IF NOT EXISTS idx_calls_callee ON call_edges(callee);
                CREATE TABLE IF NOT EXISTS symbol_chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    relpath TEXT NOT NULL,
                    qualname TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    line INTEGER NOT NULL,
                    end_line INTEGER,
                    docstring TEXT NOT NULL DEFAULT '',
                    snippet TEXT NOT NULL DEFAULT '',
                    vector_blob BLOB NOT NULL,
                    embedding_model TEXT NOT NULL DEFAULT 'local-code-v1'
                );
                CREATE INDEX IF NOT EXISTS idx_chunks_relpath ON symbol_chunks(relpath);
                """
            )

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

    def _iter_source_files(self, *, max_files: int, max_bytes: int) -> list[tuple[str, Path, str, int, int]]:
        found: list[tuple[str, Path, str, int, int]] = []
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if d in _SKIP_DIRS or d.startswith("."):
                    continue
                dp = Path(dirpath) / d
                if dp.is_symlink():
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for fname in sorted(filenames):
                if len(found) >= max_files:
                    return found
                p = Path(dirpath) / fname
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
                rel = p.relative_to(self.root).as_posix()
                found.append((rel, p, lang, int(st.st_mtime_ns), int(st.st_size)))
        return found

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

    def _embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        if self._embed_fn is not None:
            try:
                raw = self._embed_fn(texts)
            except Exception:
                _log.warning("custom embed_fn failed; degrading to lexical/graph ranking", exc_info=True)
                return []
            out: list[list[float]] = []
            for row in raw:
                vec: list[float] = []
                for x in row:
                    val = float(x)
                    vec.append(val if math.isfinite(val) else 0.0)
                out.append(vec)
            return out
        return self._embedder.embed_texts(texts)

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
        vectors = self._embed_texts([c[6] for c in chunk_specs])
        model_name = self._embedding_model_name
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
        existed = self._conn.execute(
            "SELECT 1 FROM indexed_files WHERE relpath = ? LIMIT 1",
            (rel,),
        ).fetchone() is not None
        self._conn.execute("DELETE FROM symbols WHERE relpath = ?", (rel,))
        self._conn.execute("DELETE FROM imports WHERE relpath = ?", (rel,))
        self._conn.execute("DELETE FROM call_edges WHERE relpath = ?", (rel,))
        self._conn.execute("DELETE FROM symbol_chunks WHERE relpath = ?", (rel,))
        self._conn.execute("DELETE FROM indexed_files WHERE relpath = ?", (rel,))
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
        self._conn.execute("DELETE FROM symbols WHERE relpath = ?", (rel,))
        self._conn.execute("DELETE FROM imports WHERE relpath = ?", (rel,))
        self._conn.execute("DELETE FROM call_edges WHERE relpath = ?", (rel,))
        self._conn.execute("DELETE FROM symbol_chunks WHERE relpath = ?", (rel,))
        if syms:
            self._conn.executemany(
                "INSERT INTO symbols (relpath, name, qualname, kind, line, end_line, signature) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(s.relpath, s.name, s.qualname, s.kind, s.line, s.end_line, s.signature) for s in syms],
            )
            if chunk_rows is None:
                chunk_rows = self._build_chunk_rows(rel, self.root / rel, lang, syms)
            if chunk_rows:
                self._conn.executemany(
                    "INSERT INTO symbol_chunks (relpath, qualname, kind, line, end_line, docstring, snippet, vector_blob, embedding_model) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    chunk_rows,
                )
        if imps:
            self._conn.executemany("INSERT INTO imports (relpath, target) VALUES (?, ?)", [(rel, t) for t in imps])
        if calls:
            self._conn.executemany(
                "INSERT INTO call_edges (caller, callee, relpath, line) VALUES (?, ?, ?, ?)",
                [(caller, callee, rel, line) for caller, callee, line in calls],
            )
        self._conn.execute(
            """
            INSERT INTO indexed_files (relpath, mtime_ns, size, lang) VALUES (?, ?, ?, ?)
            ON CONFLICT(relpath) DO UPDATE SET mtime_ns = excluded.mtime_ns, size = excluded.size, lang = excluded.lang
            """,
            (rel, mtime_ns, size, lang),
        )

    def refresh(self, *, max_files: int = 5000, max_bytes: int = 1_000_000) -> dict[str, int]:
        """Incrementally index modified/added files and prune deleted files."""
        files = self._iter_source_files(max_files=max_files, max_bytes=max_bytes)
        disk_map = {rel: (path, lang, mtime_ns, size) for rel, path, lang, mtime_ns, size in files}
        with self._lock:
            existing_rows = {
                str(r["relpath"]): (int(r["mtime_ns"]), int(r["size"]))
                for r in self._conn.execute("SELECT relpath, mtime_ns, size FROM indexed_files").fetchall()
            }
        stale_rels = set(existing_rows) - set(disk_map)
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
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for old_rel in stale_rels:
                    self._delete_relpath_locked(old_rel)
                    removed += 1
                for rel, lang, mtime_ns, size, syms, imps, calls, chunk_rows in parsed_updates:
                    self._upsert_parsed_locked(rel, lang, mtime_ns, size, syms, imps, calls, chunk_rows=chunk_rows)
                    reindexed += 1
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._last_refresh_at = time.monotonic()
        if reindexed or removed:
            invalidate_repo_map_for_root(self.root)
        return {"reindexed": reindexed, "skipped": skipped, "removed": removed}

    def refresh_if_stale(
        self,
        *,
        min_interval_s: float = 2.0,
        max_files: int = 5000,
        max_bytes: int = 1_000_000,
    ) -> dict[str, int]:
        """Refresh only when ``min_interval_s`` has elapsed since the previous scan."""
        now = time.monotonic()
        if self._last_refresh_at > 0.0 and (now - self._last_refresh_at) < max(0.0, float(min_interval_s)):
            return {"reindexed": 0, "skipped": 0, "removed": 0, "cached": 1}
        return self.refresh(max_files=max_files, max_bytes=max_bytes)

    def refresh_file(self, file_path: Path | str, *, max_bytes: int = 1_000_000) -> str:
        """Surgically re-index or remove a single mutated workspace file."""
        raw_path = Path(file_path)
        try:
            abs_path = raw_path if raw_path.is_absolute() else (self.root / raw_path)
            resolved_root = self.root
            resolved_parent = abs_path.parent.resolve()
            if not (resolved_parent == resolved_root or resolved_parent.is_relative_to(resolved_root)):
                return "ignored"
            rel = (resolved_parent / abs_path.name).relative_to(resolved_root).as_posix()
        except Exception:
            return "ignored"
        parts = Path(rel).parts
        if any(part in _SKIP_DIRS or part.startswith(".") for part in parts[:-1]):
            return "ignored"
        lang = _SUPPORTED_SUFFIXES.get(abs_path.suffix.lower())
        if lang is None:
            return "ignored"

        removed = False
        reindexed = False
        with self._borrow():
            try:
                is_sym = abs_path.is_symlink()
                exists = abs_path.exists()
                is_f = abs_path.is_file()
            except OSError:
                is_sym, exists, is_f = False, False, False

            delete_only = False
            parsed_data: tuple[int, int, list[RepoSymbol], list[str], list[tuple[str, str, int]], list[tuple[Any, ...]]] | None = None
            if is_sym or not exists or not is_f:
                delete_only = True
            else:
                try:
                    resolved_file = abs_path.resolve()
                    if not resolved_file.is_relative_to(resolved_root):
                        delete_only = True
                    else:
                        st = abs_path.stat(follow_symlinks=False)
                        if st.st_size > max_bytes:
                            delete_only = True
                        else:
                            syms, imps, calls = self._parse_file(rel, abs_path, lang)
                            chunk_rows = self._build_chunk_rows(rel, abs_path, lang, syms)
                            parsed_data = (int(st.st_mtime_ns), int(st.st_size), syms, imps, calls, chunk_rows)
                except OSError:
                    delete_only = True

            with self._lock:
                if self._closed:
                    return "ignored"
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    if delete_only or parsed_data is None:
                        removed = self._delete_relpath_locked(rel)
                    else:
                        mtime_ns, size_bytes, syms, imps, calls, chunk_rows = parsed_data
                        self._upsert_parsed_locked(rel, lang, mtime_ns, size_bytes, syms, imps, calls, chunk_rows=chunk_rows)
                        reindexed = True
                    self._conn.execute("COMMIT")
                except Exception:
                    self._conn.execute("ROLLBACK")
                    raise
                self._last_refresh_at = time.monotonic()
        if reindexed or removed:
            invalidate_repo_map_for_root(self.root)
        if reindexed:
            return "reindexed"
        if removed:
            return "removed"
        return "ignored"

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
        with self._lock:
            rows = self._conn.execute(
                "SELECT relpath, mtime_ns, size FROM indexed_files ORDER BY relpath ASC"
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
        for r in imp_rows:
            src = str(r["relpath"])
            tgt = str(r["target"])
            dst = self._resolve_import_target(src, tgt, file_set, module_to_file)
            if dst and dst != src and dst in file_set:
                out_edges[src].add(dst)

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
        return ranks, file_symbols

    def compute_pagerank(self, *, focus_paths: Sequence[str] = ()) -> dict[str, float]:
        """Compute deterministic file-level PageRank weights over indexed imports and call edges."""
        with self._lock:
            file_rows = self._conn.execute("SELECT relpath FROM indexed_files ORDER BY relpath ASC").fetchall()
            sym_rows = self._conn.execute(
                "SELECT relpath, name, qualname, kind, line FROM symbols ORDER BY relpath ASC, line ASC"
            ).fetchall()
            imp_rows = self._conn.execute("SELECT relpath, target FROM imports").fetchall()
            call_rows = self._conn.execute("SELECT relpath, callee FROM call_edges").fetchall()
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

        with self._lock:
            file_rows = self._conn.execute(
                "SELECT relpath FROM indexed_files ORDER BY relpath ASC"
            ).fetchall()
            sym_rows = self._conn.execute(
                "SELECT relpath, name, qualname, kind, line FROM symbols ORDER BY relpath ASC, line ASC"
            ).fetchall()
            imp_rows = self._conn.execute("SELECT relpath, target FROM imports").fetchall()
            call_rows = self._conn.execute("SELECT relpath, callee FROM call_edges").fetchall()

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
        sql = "SELECT relpath, name, qualname, kind, line, end_line, signature FROM symbols WHERE (name LIKE ? ESCAPE '\\' OR qualname LIKE ? ESCAPE '\\')"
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
        with self._borrow():
            with self._lock:
                file_rows = self._conn.execute("SELECT relpath FROM indexed_files ORDER BY relpath ASC").fetchall()
                all_sym_rows = self._conn.execute(
                    "SELECT relpath, name, qualname, kind, line, end_line, signature FROM symbols"
                ).fetchall()
                imp_rows = self._conn.execute("SELECT relpath, target FROM imports").fetchall()
                call_rows = self._conn.execute("SELECT relpath, callee FROM call_edges").fetchall()

        sym_rows = [r for r in all_sym_rows if str(r["kind"]) == kind] if kind else all_sym_rows
        if not sym_rows:
            return []
        files = [str(r["relpath"]) for r in file_rows]
        ranks, _ = self._compute_pagerank_from_rows(
            files, all_sym_rows, imp_rows, call_rows, focus_paths=focus_paths
        )
        max_pr = max(ranks.values(), default=1.0) or 1.0
        focus_set = {str(p).strip().replace("\\", "/") for p in focus_paths if str(p).strip()}

        clean_query = query.strip()
        q_lower = clean_query.lower()
        q_tokens = list(dict.fromkeys(_tokenize_identifier(clean_query)))
        if not q_tokens and clean_query:
            q_tokens = [q_lower]

        docs: list[tuple[sqlite3.Row, list[str]]] = []
        df: dict[str, int] = {}
        total_len = 0
        for row in sym_rows:
            doc_tokens = (
                _tokenize_identifier(str(row["name"]))
                + _tokenize_identifier(str(row["qualname"]))
                + _tokenize_identifier(str(row["relpath"]))
                + _tokenize_identifier(str(row["signature"]))
            )
            docs.append((row, doc_tokens))
            total_len += max(1, len(doc_tokens))
            for tok in set(doc_tokens):
                df[tok] = df.get(tok, 0) + 1

        n_docs = len(docs)
        avgdl = (total_len / float(n_docs)) if n_docs else 1.0
        k1 = 1.5
        b = 0.75

        scored: list[tuple[float, dict[str, Any]]] = []
        bm25_values: list[float] = []
        raw_items: list[tuple[sqlite3.Row, float, float, float]] = []
        for row, doc_tokens in docs:
            name_low = str(row["name"]).lower()
            qual_low = str(row["qualname"]).lower()
            rel = str(row["relpath"])
            dl = float(max(1, len(doc_tokens)))
            bm25 = 0.0
            if q_tokens:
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
                # Keep substring hits when camelCase/snake split didn't catch exact fragment
                if bm25 == 0.0 and q_lower and (q_lower in name_low or q_lower in qual_low):
                    bm25 = 0.25
                if bm25 <= 0.0:
                    continue
            exact_bonus = 0.0
            if q_lower:
                if name_low == q_lower or qual_low == q_lower:
                    exact_bonus = 0.35
                elif name_low.startswith(q_lower):
                    exact_bonus = 0.15
            if rel in focus_set:
                exact_bonus += 0.10
            pr_val = ranks.get(rel, 0.0)
            bm25_values.append(bm25)
            raw_items.append((row, bm25, pr_val, exact_bonus))

        max_bm25 = max(bm25_values, default=0.0)
        for row, bm25, pr_val, exact_bonus in raw_items:
            bm25_norm = (bm25 / max_bm25) if max_bm25 > 0.0 else 0.0
            pr_norm = (pr_val / max_pr) if max_pr > 0.0 else 0.0
            if q_tokens:
                combined = 0.72 * bm25_norm + 0.28 * pr_norm + exact_bonus
            else:
                combined = pr_norm + exact_bonus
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
            item["bm25_score"] = round(bm25, 6)
            item["pagerank_score"] = round(pr_val, 8)
            scored.append((combined, item))

        scored.sort(key=lambda pair: (-pair[0], pair[1]["relpath"], int(pair[1]["line"])))
        return [item for _, item in scored[:max_results]]

    def _ensure_chunks_current(self) -> None:
        model_name = self._embedding_model_name
        with self._lock:
            missing = self._conn.execute(
                """
                SELECT DISTINCT f.relpath, f.lang
                FROM indexed_files f
                INNER JOIN symbols s ON s.relpath = f.relpath
                LEFT JOIN symbol_chunks c ON c.relpath = f.relpath AND c.embedding_model = ?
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
                    "SELECT relpath, name, qualname, kind, line, end_line, signature FROM symbols WHERE relpath = ?",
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
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for rel, rows_to_insert in built:
                    self._conn.execute("DELETE FROM symbol_chunks WHERE relpath = ?", (rel,))
                    self._conn.executemany(
                        "INSERT INTO symbol_chunks (relpath, qualname, kind, line, end_line, docstring, snippet, vector_blob, embedding_model) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        rows_to_insert,
                    )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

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
        q_vecs = self._embed_texts([clean_query]) if clean_query else []
        q_vec = q_vecs[0] if q_vecs else []

        with self._borrow():
            self._ensure_chunks_current()
            with self._lock:
                file_rows = self._conn.execute("SELECT relpath FROM indexed_files ORDER BY relpath ASC").fetchall()
                all_sym_rows = self._conn.execute(
                    "SELECT relpath, name, qualname, kind, line, end_line, signature FROM symbols"
                ).fetchall()
                imp_rows = self._conn.execute("SELECT relpath, target FROM imports").fetchall()
                call_rows = self._conn.execute("SELECT relpath, callee FROM call_edges").fetchall()
                chunk_rows = self._conn.execute(
                    "SELECT relpath, qualname, line, docstring, snippet, vector_blob FROM symbol_chunks WHERE embedding_model = ?",
                    (self._embedding_model_name,),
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
        with self._lock:
            rows = self._conn.execute(
                "SELECT caller, callee, relpath, line FROM call_edges WHERE callee = ? OR caller = ? ORDER BY relpath ASC, line ASC LIMIT ?",
                (target, target, max(1, min(int(limit), 500))),
            ).fetchall()
            return [dict(r) for r in rows]

    def call_graph(self, symbol: str, *, depth: int = 2) -> dict[str, Any]:
        visited: set[str] = set()
        frontier = [symbol.strip()]
        edges: list[dict[str, Any]] = []
        with self._lock:
            for _ in range(max(1, min(int(depth), 5))):
                next_frontier: list[str] = []
                for caller in frontier:
                    if not caller or caller in visited:
                        continue
                    visited.add(caller)
                    rows = self._conn.execute(
                        "SELECT caller, callee, relpath, line FROM call_edges WHERE caller = ? OR caller LIKE ? ESCAPE '\\'",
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
        with self._lock:
            file_rows = self._conn.execute("SELECT relpath FROM indexed_files ORDER BY relpath ASC").fetchall()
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
            sym_rows = self._conn.execute("SELECT relpath, name, qualname FROM symbols").fetchall()
            imp_rows = self._conn.execute("SELECT relpath, target FROM imports").fetchall()
            call_rows = self._conn.execute("SELECT caller, callee, relpath FROM call_edges").fetchall()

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
    max_files: int = 5000,
    max_bytes: int = 1_000_000,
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
            idx.refresh_if_stale(min_interval_s=min_interval_s, max_files=max_files, max_bytes=max_bytes)
        else:
            idx.refresh(max_files=max_files, max_bytes=max_bytes)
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


def notify_repo_file_changed(file_path: str | Path) -> int:
    """Incrementally re-index ``file_path`` across already-open pooled indices without cold spawns."""
    try:
        raw = Path(file_path)
        resolved = (raw.parent.resolve() / raw.name) if raw.is_absolute() else (Path.cwd() / raw)
    except OSError:
        return 0
    with _INDEX_POOL_LOCK:
        pooled = [idx for idx in _INDEX_POOL.values() if not idx._closed]
    updated = 0
    for idx in pooled:
        try:
            res = idx.refresh_file(resolved)
            if res in {"reindexed", "removed"}:
                updated += 1
        except Exception:
            _log.debug("surgical repo index refresh failed for %s", file_path, exc_info=True)
    return updated


def _brace_balanced_end_line(lines: list[str], start_line: int, *, is_rust: bool = False) -> int:
    """Find 1-based closing brace line for a C/TS/JS/Go/Rust declaration starting at *start_line*."""
    idx = max(0, int(start_line) - 1)
    depth = 0
    seen_open = False
    in_block_comment = False
    for cur_idx in range(idx, len(lines)):
        line = lines[cur_idx]
        i = 0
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
            if quote:
                if ch == "\\" and quote != "`":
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
            if ch == "'":
                # Do not treat Rust lifetimes ('a, 'static, '_) as string delimiters.
                if is_rust or (nxt != "" and (nxt.isalpha() or nxt == "_") and (i + 2 >= n or line[i + 2] != "'")):
                    if is_rust and nxt == "\\" and i + 2 < n:
                        # Char escape literal like '\n' or '\''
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
            if ch in {'"', "`"}:
                quote = ch
                i += 1
                continue
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth <= 0:
                    return cur_idx + 1
            i += 1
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
    lines = src.splitlines()
    if hit.end_line is not None and int(hit.end_line) >= s_line:
        e_line = min(len(lines), int(hit.end_line))
    else:
        e_line = _brace_balanced_end_line(lines, s_line, is_rust=(lang == "rust"))
    return s_line, max(s_line, e_line), hit.qualname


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
    "LocalSemanticCodeEmbedder",
    "RepoCodeIndex",
    "RepoSymbol",
    "check_tree_sitter_syntax",
    "clear_repo_map_cache",
    "clear_tree_sitter_languages",
    "close_pooled_repo_indices",
    "find_symbol_span",
    "get_pooled_repo_index",
    "invalidate_repo_map_for_root",
    "list_file_symbol_names",
    "notify_repo_file_changed",
    "register_tree_sitter_language",
]
