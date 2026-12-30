"""Unit tests for read unchanged-file re-read deduplication and AST outline=True mode."""
from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from openprogram.models.providers.schema.strict import fixup_for_strict
from openprogram.programs.tools.files import read as read_mod
from openprogram.programs.tools.files.read import execute as read_execute
from openprogram.programs.tools.files.read import read as read_tool
from openprogram.runtime.agent.runtime import _adapt_tools
from openprogram.state.store import SessionNodeWriter, SessionStore, _current_turn_id, _store
from openprogram.state.store.session.files import spill
from openprogram.state.store.session.nodes import Call
from openprogram.state.store.snapshot import read_tracking


@contextmanager
def _active_branch(
    tmp_path,
    monkeypatch,
    *,
    session_id: str = "sess-dedup",
    chain: list[dict] | None = None,
    summaries: list[Call] | None = None,
    anchor: str = "a1",
):
    """Bind a real SessionStore + branch ledger with controllable DAG chain & summaries."""
    store = SessionStore(tmp_path / "sessions")
    store.create_session(session_id, "main")
    state = {
        "chain": list(chain or [{"id": "u1", "role": "user"}, {"id": "a1", "role": "assistant"}]),
        "summaries": list(summaries or []),
        "anchor": anchor,
    }

    def _get_branch_ids(_sid, _anchor):
        return [row["id"] for row in state["chain"]]

    def _get_node(_sid, nid):
        for row in state["chain"]:
            if row["id"] == nid:
                return row
        return None

    def _graph(_sid):
        return SimpleNamespace(summaries=lambda: list(state["summaries"]))

    monkeypatch.setattr("openprogram.state.store.current.current_store", lambda: store)
    monkeypatch.setattr(store, "get_branch_ids", _get_branch_ids)
    monkeypatch.setattr(store, "get_node", _get_node)
    monkeypatch.setattr(store, "graph", _graph)

    st_tok = _store.set(SessionNodeWriter(store, session_id))
    turn_tok = _current_turn_id.set(anchor)

    def _set_anchor(new_anchor: str) -> None:
        state["anchor"] = new_anchor
        _current_turn_id.set(new_anchor)

    try:
        yield state, _set_anchor, store
    finally:
        read_tracking.forget_session(session_id)
        _current_turn_id.reset(turn_tok)
        _store.reset(st_tok)
        store.close()


# ---- Unchanged-file re-read deduplication --------------------------------


def test_unchanged_reread_returns_stub_and_force_bypasses(tmp_path, monkeypatch):
    target = tmp_path / "sample.py"
    lines = [f"line_{i} = {i}" for i in range(1, 51)]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with _active_branch(tmp_path, monkeypatch):
        first = read_execute(str(target))
        assert f"# {target} (lines 1-50 of 50)" in first
        assert "line_1 = 1" in first and "line_50 = 50" in first

        second = read_execute(str(target))
        assert second == (
            f"# {target} (lines 1-50 of 50 unchanged since earlier read "
            "in this context; pass force=true to re-read verbatim)"
        )
        assert "line_1 = 1" not in second

        forced = read_execute(str(target), force=True)
        assert forced == first


def test_subset_and_merged_adjacent_ranges_deduplicate(tmp_path, monkeypatch):
    target = tmp_path / "big.txt"
    target.write_text("\n".join(f"row-{i}" for i in range(1, 201)) + "\n", encoding="utf-8")

    with _active_branch(tmp_path, monkeypatch):
        p1 = read_execute(str(target), offset=1, limit=60)
        assert "(lines 1-60 of 200)" in p1

        # Strict subset of [1, 60] returns a 1-line stub naming the subset range.
        sub = read_execute(str(target), offset=15, limit=20)
        assert "lines 15-34 of 200 unchanged since earlier read" in sub
        assert "row-15" not in sub

        # Overlapping range extending beyond 60 is NOT covered -> full read of 50..109.
        p2 = read_execute(str(target), offset=50, limit=60)
        assert "(lines 50-109 of 200)" in p2
        assert "row-109" in p2

        # Union [1, 60] U [50, 109] = [1, 109] now covers [10, 99]!
        merged_hit = read_execute(str(target), offset=10, limit=90)
        assert "lines 10-99 of 200 unchanged since earlier read" in merged_hit

        # Adjacent range [110, 150] reads verbatim and extends union to [1, 150].
        p3 = read_execute(str(target), offset=110, limit=41)
        assert "(lines 110-150 of 200)" in p3
        adjacent_hit = read_execute(str(target), offset=1, limit=150)
        assert "lines 1-150 of 200 unchanged since earlier read" in adjacent_hit

        # Out-of-range offset still produces normal empty range, not a stub.
        past = read_execute(str(target), offset=500, limit=10)
        assert "(empty range)" in past


def test_file_edit_invalidates_dedup_even_if_reverted(tmp_path, monkeypatch):
    target = tmp_path / "mutated.py"
    v1 = "alpha = 1\nbeta = 2\n"
    v2 = "alpha = 1\nbeta = 99\n"
    target.write_text(v1, encoding="utf-8")

    with _active_branch(tmp_path, monkeypatch):
        first = read_execute(str(target))
        assert "beta = 2" in first
        assert "unchanged since earlier read" in read_execute(str(target))

        # External edit changes sha1 -> re-reads verbatim.
        target.write_text(v2, encoding="utf-8")
        after_edit = read_execute(str(target))
        assert "beta = 99" in after_edit
        assert "unchanged since earlier read" not in after_edit

        # Unchanged re-read of v2 now stubs.
        assert "unchanged since earlier read" in read_execute(str(target))

        # Write/edit tool marks a newer hash v2, then file reverts to v1:
        # prior v1 range before v2 was invalidated so v1 re-reads verbatim.
        target.write_text(v1, encoding="utf-8")
        reverted = read_execute(str(target))
        assert "beta = 2" in reverted
        assert "unchanged since earlier read" not in reverted


def test_post_compaction_invalidation_side_and_inline_summaries(tmp_path, monkeypatch):
    target = tmp_path / "compacted.py"
    target.write_text("x = 1\ny = 2\n", encoding="utf-8")

    with _active_branch(tmp_path, monkeypatch) as (state, set_anchor, _store_obj):
        first = read_execute(str(target))
        assert "x = 1" in first
        assert "unchanged since earlier read" in read_execute(str(target))

        # Case 1: side-branch compaction summary covering a1.
        state["summaries"].append(
            Call(
                id="summary_1",
                role="llm",
                created_at=time.time(),
                predecessor="a1",
                metadata={"covers_ids": ["u1", "a1"], "compacted_at": time.time()},
            )
        )
        state["chain"].extend([{"id": "u2", "role": "user"}, {"id": "a2", "role": "assistant"}])
        set_anchor("a2")

        post_compact = read_execute(str(target))
        assert "x = 1" in post_compact
        assert "unchanged since earlier read" not in post_compact
        # A subsequent read in the same post-compaction epoch stubs again.
        assert "unchanged since earlier read" in read_execute(str(target))

        # Case 2: inline summary node on the chain invalidates a2 even with empty covers_ids.
        state["chain"].extend([
            {"id": "summary_2", "role": "assistant", "timestamp": time.time(), "covers_ids": []},
            {"id": "u3", "role": "user"},
            {"id": "a3", "role": "assistant"},
        ])
        set_anchor("a3")

        post_inline = read_execute(str(target))
        assert "x = 1" in post_inline
        assert "unchanged since earlier read" not in post_inline


def test_branch_rewind_invalidates_retracted_turns_but_keeps_ancestors(tmp_path, monkeypatch):
    file_a = tmp_path / "ancestor.py"
    file_b = tmp_path / "retracted.py"
    file_a.write_text("a = 1\n", encoding="utf-8")
    file_b.write_text("b = 2\n", encoding="utf-8")

    with _active_branch(tmp_path, monkeypatch) as (state, set_anchor, _store_obj):
        # Turn a1 reads file_a.
        assert "a = 1" in read_execute(str(file_a))

        # Turn a2 extends the branch and reads file_b.
        state["chain"].extend([{"id": "u2", "role": "user"}, {"id": "a2", "role": "assistant"}])
        set_anchor("a2")
        assert "b = 2" in read_execute(str(file_b))
        assert "unchanged since earlier read" in read_execute(str(file_b))

        # Rewind to a1 and start new branch turn a3 (retracting u2/a2).
        state["chain"] = [
            {"id": "u1", "role": "user"},
            {"id": "a1", "role": "assistant"},
            {"id": "u3", "role": "user"},
            {"id": "a3", "role": "assistant"},
        ]
        set_anchor("a3")
        read_tracking.forget_session("sess-dedup")

        # file_b from retracted a2 MUST re-read verbatim.
        b_after_rewind = read_execute(str(file_b))
        assert "b = 2" in b_after_rewind
        assert "unchanged since earlier read" not in b_after_rewind

        # file_a from surviving ancestor a1 is still on the branch and unchanged -> stubs.
        a_after_rewind = read_execute(str(file_a))
        assert "unchanged since earlier read" in a_after_rewind


def test_held_back_early_read_only_records_delivery_when_committed(tmp_path, monkeypatch):
    target = tmp_path / "speculative.py"
    target.write_text("val = 42\n", encoding="utf-8")

    with _active_branch(tmp_path, monkeypatch):
        held: read_tracking.Held = []
        with read_tracking.held_back(held):
            first = read_execute(str(target))
            assert "val = 42" in first

        # Discarded / uncommitted early read must NOT cause a stub!
        second = read_execute(str(target))
        assert "val = 42" in second
        assert "unchanged since earlier read" not in second

        # Now test committing a held-back read on a fresh file.
        target2 = tmp_path / "committed.py"
        target2.write_text("ok = True\n", encoding="utf-8")
        held2: read_tracking.Held = []
        with read_tracking.held_back(held2):
            assert "ok = True" in read_execute(str(target2))
        read_tracking.record(held2)
        assert "unchanged since earlier read" in read_execute(str(target2))


def test_truncation_mismatch_does_not_falsely_stub(tmp_path, monkeypatch):
    # Case 1: Page-budget truncation records only [1, shown_end], not [1, limit].
    long_file = tmp_path / "paged.py"
    long_file.write_text(
        "\n".join(f"def fn_{i}(): return {'x' * 60}" for i in range(1, 301)) + "\n",
        encoding="utf-8",
    )
    # Case 2: Line-length truncation under a tiny window does not stub under a large window.
    wide_file = tmp_path / "wide.txt"
    wide_file.write_text("a" * 1500 + "\nsecond\n", encoding="utf-8")

    with _active_branch(tmp_path, monkeypatch):
        tok = spill.set_window(2_000)
        try:
            paged_first = read_execute(str(long_file), offset=1, limit=300)
            assert "to continue" in paged_first
            # Re-requesting full 1..300 must NOT falsely stub since only a prefix was delivered.
            paged_again = read_execute(str(long_file), offset=1, limit=300)
            assert "unchanged since earlier read" not in paged_again
            # Requesting a subset within the actually delivered first 10 lines DOES stub.
            paged_sub = read_execute(str(long_file), offset=1, limit=10)
            assert "lines 1-10 of 300 unchanged since earlier read" in paged_sub

            wide_small = read_execute(str(wide_file))
            assert "…[truncated]" in wide_small
            # Same small window -> stubs.
            assert "unchanged since earlier read" in read_execute(str(wide_file))
        finally:
            spill.reset_window(tok)

        # Larger window increases line_cap -> must re-read full untruncated line!
        tok_big = spill.set_window(200_000)
        try:
            wide_big = read_execute(str(wide_file))
            assert "…[truncated]" not in wide_big
            assert "a" * 1500 in wide_big
            # Subsequent read at large window now stubs.
            assert "unchanged since earlier read" in read_execute(str(wide_file))
        finally:
            spill.reset_window(tok_big)


def test_binary_and_image_reads_never_return_unchanged_stub(tmp_path, monkeypatch):
    bin_file = tmp_path / "data.bin"
    bin_file.write_bytes(b"\x00\x01\x02binary-payload")

    # Minimal valid 1x1 PNG
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    img_file = tmp_path / "pixel.png"
    img_file.write_bytes(png_bytes)

    with _active_branch(tmp_path, monkeypatch):
        b1 = read_execute(str(bin_file))
        b2 = read_execute(str(bin_file))
        assert "(binary," in b1 and b2 == b1
        assert "unchanged since earlier read" not in b2

        i1 = read_execute(str(img_file))
        i2 = read_execute(str(img_file))
        assert hasattr(i1, "content") and hasattr(i2, "content")
        assert "unchanged since earlier read" not in str(i2.content[0].text)


def test_standalone_read_without_session_does_not_dedup(tmp_path):
    target = tmp_path / "standalone.txt"
    target.write_text("hello\nworld\n", encoding="utf-8")
    first = read_execute(str(target))
    second = read_execute(str(target))
    assert first == second
    assert "hello" in second and "unchanged since earlier read" not in second


def test_strict_schema_allows_null_outline_and_force(tmp_path):
    adapted = _adapt_tools([read_tool])[0]
    schema = fixup_for_strict(adapted.parameters)
    for field in ("outline", "force"):
        assert field in schema["required"]
        assert "null" in schema["properties"][field]["type"]
        assert "boolean" in schema["properties"][field]["type"]

    target = tmp_path / "null_flags.py"
    target.write_text("def greet(name):\n    return name\n", encoding="utf-8")
    res = asyncio.run(
        adapted.execute("c-null", {"file_path": str(target), "outline": None, "force": None}, None, None)
    )
    assert not res.is_error
    assert "def greet(name):" in res.content[0].text


# ---- AST outline=True mode -----------------------------------------------


def test_outline_python_classes_methods_functions_and_exports(tmp_path, monkeypatch):
    py_file = tmp_path / "service.py"
    py_file.write_text(
        '"""Service module."""\n'
        "\n"
        "class Worker:\n"
        "    def __init__(self, name: str):\n"
        "        self.name = name\n"
        "\n"
        "    async def run(self, task_id: int) -> bool:\n"
        "        def _inner():\n"
        "            return True\n"
        "        return _inner()\n"
        "\n"
        "def bootstrap(cfg, verbose=False):\n"
        "    return Worker(cfg)\n"
        "\n"
        '__all__ = ["Worker", "bootstrap"]\n',
        encoding="utf-8",
    )

    with _active_branch(tmp_path, monkeypatch):
        out = read_execute(str(py_file), outline=True)
        assert f"# {py_file} (outline, 15 lines, python, 6 symbols)" in out
        assert "L3-L10  class Worker" in out
        assert "  L4-L5  method Worker.__init__(self, name)" in out
        assert "  L7-L10  method Worker.run(self, task_id)" in out
        assert "    L8-L9  method Worker.run._inner()" in out
        assert "L12-L13  function bootstrap(cfg, verbose)" in out
        assert "L15  export __all__" in out

        # Outline does NOT suppress a subsequent full read via dedup,
        # and does NOT satisfy the read-before-edit baseline.
        assert read_tracking.check_fresh(str(py_file), py_file.read_bytes()) == read_tracking.NEVER_READ
        full = read_execute(str(py_file))
        assert "class Worker:" in full
        assert "unchanged since earlier read" not in full

        # Filtering outline by offset/limit returns only intersecting symbols.
        partial = read_execute(str(py_file), offset=11, limit=5, outline=True)
        assert "function bootstrap" in partial
        assert "export __all__" in partial
        assert "class Worker" not in partial


def test_outline_typescript_interfaces_types_classes_methods_and_exports(tmp_path):
    ts_file = tmp_path / "client.ts"
    ts_file.write_text(
        'import { fetch } from "undici";\n'
        "\n"
        "export interface ClientConfig {\n"
        "  baseUrl: string;\n"
        "  timeoutMs: number;\n"
        "}\n"
        "\n"
        'export type RetryMode = "none" | "exp";\n'
        "\n"
        "export enum State {\n"
        "  Idle = 0,\n"
        "  Busy = 1,\n"
        "}\n"
        "\n"
        "export class ApiClient {\n"
        "  async get<T>(path: string): Promise<T> {\n"
        "    return fetch(path) as unknown as T;\n"
        "  }\n"
        "}\n"
        "\n"
        "export function createClient<T>(cfg: ClientConfig): ApiClient {\n"
        "  return new ApiClient();\n"
        "}\n"
        "\n"
        "export const formatUrl = (base: string, p: string): string => `${base}/${p}`;\n"
        "\n"
        "export const DEFAULT_TIMEOUT = 5000;\n"
        "\n"
        "export { fetch };\n"
        "export default ApiClient;\n",
        encoding="utf-8",
    )

    out = read_execute(str(ts_file), outline=True)
    assert f"# {ts_file} (outline, 30 lines, typescript," in out
    assert "L3-L6  interface ClientConfig" in out
    # Single-line type alias must NOT steal the brace range of the following enum.
    assert "L8  type RetryMode" in out
    assert "L10-L13  enum State" in out
    assert "L15-L19  class ApiClient" in out
    assert "  L16-L18  method ApiClient.get(path: string)" in out
    assert "L21-L23  function createClient(cfg: ClientConfig)" in out
    assert "L25  function formatUrl(base: string, p: string)" in out
    assert "L27  export DEFAULT_TIMEOUT" in out
    assert "L29  export fetch" in out
    assert "L30  export default ApiClient" in out


def test_outline_go_and_rust(tmp_path):
    go_file = tmp_path / "server.go"
    go_file.write_text(
        "package main\n\n"
        "type Server struct {\n\tAddr string\n}\n\n"
        "func (s *Server) Start() error {\n\treturn nil\n}\n\n"
        "func main() {\n\t_ = &Server{}\n}\n",
        encoding="utf-8",
    )
    go_out = read_execute(str(go_file), outline=True)
    assert "go," in go_out
    assert "L3-L5  class Server" in go_out
    assert "L7-L9  method Server.Start()" in go_out
    assert "L11-L13  function main()" in go_out

    rs_file = tmp_path / "lib.rs"
    rs_file.write_text(
        "pub struct Engine {\n    pub id: u32,\n}\n\n"
        "impl Engine {\n    pub fn run(&self) -> bool {\n        true\n    }\n}\n",
        encoding="utf-8",
    )
    rs_out = read_execute(str(rs_file), outline=True)
    assert "rust," in rs_out
    assert "L1-L3  class Engine" in rs_out
    assert "L6-L8  method Engine.run(&self)" in rs_out


def test_outline_graceful_fallbacks(tmp_path):
    # Unsupported text file (.txt, .json, extensionless)
    txt = tmp_path / "notes.txt"
    txt.write_text("hello\nworld\n", encoding="utf-8")
    out_txt = read_execute(str(txt), outline=True)
    assert "outline unavailable" in out_txt
    assert "unsupported file type '.txt'" in out_txt
    assert "2 lines" in out_txt
    assert "without outline=true" in out_txt

    no_ext = tmp_path / "Makefile"
    no_ext.write_text("all:\n\techo ok\n", encoding="utf-8")
    out_no_ext = read_execute(str(no_ext), outline=True)
    assert "outline unavailable" in out_no_ext
    assert "'<none>'" in out_no_ext

    # Python file with SyntaxError
    broken = tmp_path / "broken.py"
    broken.write_text("def broken(:\n    pass\n", encoding="utf-8")
    out_broken = read_execute(str(broken), outline=True)
    assert "outline unavailable" in out_broken
    assert "syntax error at line 1" in out_broken

    # Supported code file with 0 symbols
    empty_py = tmp_path / "consts.py"
    empty_py.write_text("X = 1\nY = 2\n", encoding="utf-8")
    out_empty = read_execute(str(empty_py), outline=True)
    assert "0 symbols" in out_empty
    assert "without outline=true" in out_empty

    # Binary file with outline=True
    raw_bin = tmp_path / "blob.bin"
    raw_bin.write_bytes(b"\x00\x01\x02\x03")
    out_bin = read_execute(str(raw_bin), outline=True)
    assert "outline unavailable: binary file" in out_bin


def test_outline_respects_page_budget_on_huge_symbol_files(tmp_path):
    huge = tmp_path / "many.py"
    huge.write_text(
        "\n".join(f"def func_{i}(arg_{i}):\n    return {i}" for i in range(1, 501)) + "\n",
        encoding="utf-8",
    )
    tok = spill.set_window(None, 500)  # 2000 ASCII chars max
    try:
        out = read_execute(str(huge), outline=True)
    finally:
        spill.reset_window(tok)
    assert len(out) <= 2_100
    assert "more symbols omitted; continue with offset=" in out
    assert "L1-L2  function func_1(arg_1)" in out


def test_remote_read_supports_outline(monkeypatch):
    from openprogram.host.machines import Connection, Machine
    from openprogram.state.worktree.context import reset_worktree, set_worktree

    class _FS:
        machine = Machine("devbox", "devbox", Connection("ssh", {"target": "me@devbox"}))
        label = "devbox"

        def read_bytes(self, _path):
            return b"class Remote:\n    def ping(self):\n        return 1\n"

    monkeypatch.setattr("openprogram.programs.tools.files._remote.remote_target", lambda: _FS())
    monkeypatch.setattr("openprogram.programs.tools.files._remote.mark_seen", lambda *a: None)
    token = set_worktree("/srv/app")
    try:
        out = read_mod.execute("remote.py", outline=True)
    finally:
        reset_worktree(token)
    assert "# devbox:/srv/app/remote.py (outline, 3 lines, python, 2 symbols)" in out
    assert "L1-L3  class Remote" in out
    assert "  L2-L3  method Remote.ping(self)" in out


def test_outline_destructured_params_inline_types_backticks_and_string_braces(tmp_path):
    # 1. TSX memo-wrapped component with destructured props + inline object return type + TS arrow object return
    tsx_file = tmp_path / "component.tsx"
    tsx_file.write_text(
        'import { memo } from "react";\n'
        "\n"
        "export const Widget = memo(function Widget({\n"
        "  paintRows = true,\n"
        "}: {\n"
        "  paintRows?: boolean;\n"
        "}) {\n"
        "  const tpl = `\n"
        "  }\n"
        "  \\`{\n"
        "  `;\n"
        "  return paintRows ? tpl : null;\n"
        "});\n"
        "\n"
        "export function Foo({ a }: { a: string }): { ok: boolean } {\n"
        "  const x = a;\n"
        "  return { ok: Boolean(x) };\n"
        "}\n"
        "\n"
        "export function Bar(): {\n"
        "  ok: boolean;\n"
        "} {\n"
        "  return { ok: true };\n"
        "}\n"
        "\n"
        'const tricky = "{";\n'
        "// {\n"
        "/* { */\n"
        "const multi = `\n"
        "{\n"
        "`;\n"
        "export const AFTER_STRING_BRACE = 123;\n"
        "export { Foo };\n"
        "export default Widget;\n",
        encoding="utf-8",
    )
    tsx_out = read_execute(str(tsx_file), outline=True)
    assert "L3-L13  export Widget" in tsx_out
    assert "L15-L18  function Foo" in tsx_out
    assert "L20-L24  function Bar()" in tsx_out
    assert "L32  export AFTER_STRING_BRACE" in tsx_out
    assert "L33  export Foo" in tsx_out
    assert "L34  export default Widget" in tsx_out

    # offset/limit inside Widget's body must still include Widget (L3-L13).
    mid_out = read_execute(str(tsx_file), offset=8, limit=3, outline=True)
    assert "L3-L13  export Widget" in mid_out

    # 2. JS destructured parameter function
    js_file = tmp_path / "greet.js"
    js_file.write_text(
        "export function greet({ name }) {\n"
        "  const msg = `hello ${name}`;\n"
        "  return msg;\n"
        "}\n",
        encoding="utf-8",
    )
    js_out = read_execute(str(js_file), outline=True)
    assert "L1-L4  function greet" in js_out

    # 3. Go inline struct parameter, inline struct return, and multi-line raw backtick string with '{' and '\'
    go_file = tmp_path / "raw.go"
    go_file.write_text(
        "package demo\n"
        "\n"
        "func Raw() string {\n"
        "  s := `\n"
        "  {\n"
        "  \\`\n"
        "  return s\n"
        "}\n"
        "\n"
        "func (c *Config) Run(opts struct{ A int }) error {\n"
        "  _ = opts.A\n"
        "  return nil\n"
        "}\n"
        "\n"
        "func Make() struct{ A int } {\n"
        "  return struct{ A int }{A: 1}\n"
        "}\n",
        encoding="utf-8",
    )
    go_out = read_execute(str(go_file), outline=True)
    assert "L3-L8  function Raw()" in go_out
    assert "L10-L13  method Config.Run(opts struct{ A int })" in go_out
    assert "L15-L17  function Make()" in go_out

