"""CLI commands for inspecting, diagnosing, and maintaining OpenProgram Memory.

Supports ``--project <id|name>`` and ``--all`` across workspaces (personal,
registered project workspaces, and Agent memory spaces).
"""
from __future__ import annotations

import datetime as _dt
import inspect as _py_inspect
import json
import logging
import os
import re
import tarfile
from collections import Counter
from pathlib import Path
from typing import Any

from openprogram.host._platform import locking
from openprogram.host._platform.language import said, tr

logger = logging.getLogger(__name__)

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_SAFE_AGENT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_BLOCK_ID_TAIL = re.compile(r"\s\^([A-Za-z0-9~_-]+)\s*$")


def resolve_workspaces(
    *,
    project: str | None = None,
    all_workspaces: bool = False,
    ensure_personal: bool = True,
) -> list[tuple[str, Path, bool]]:
    """Resolve CLI target workspace(s) as ``(label, root_path, is_project)``."""
    from openprogram.state.memory import project_layer, store
    from openprogram.state.paths import get_state_dir
    from openprogram.state.store.project.layout import DEFAULT_PROJECT_ID
    from openprogram.state.store.project.project_store import get_project, list_projects

    if all_workspaces:
        out: list[tuple[str, Path, bool]] = [
            ("personal", store.ensure() if ensure_personal else store.root(), False),
        ]
        for proj in list_projects():
            if proj.is_default:
                continue
            proot = project_layer.project_memory_root(proj.id)
            if proot.exists():
                out.append((f"project:{proj.id}", proot, True))
        agents_dir = get_state_dir() / "memory-spaces" / "agents"
        if agents_dir.is_dir():
            for entry in sorted(agents_dir.iterdir(), key=lambda p: p.name.casefold()):
                if entry.is_dir() and _SAFE_AGENT_ID.fullmatch(entry.name):
                    out.append((f"agent:{entry.name}", entry.resolve(), False))
        return out

    raw = (project or "").strip()
    if not raw or raw.casefold() in (DEFAULT_PROJECT_ID, "personal", "home"):
        return [("personal", store.ensure() if ensure_personal else store.root(), False)]

    if raw.startswith("agent:"):
        agent_id = raw[len("agent:"):].strip()
        if not _SAFE_AGENT_ID.fullmatch(agent_id) or agent_id in (".", ".."):
            raise ValueError(tr(f"invalid agent memory space: {agent_id!r}", f"无效的 Agent 记忆空间：{agent_id!r}"))
        agent_root = (get_state_dir() / "memory-spaces" / "agents" / agent_id).resolve()
        if not agent_root.is_dir():
            raise ValueError(tr(f"agent memory space not found: {agent_id!r}", f"未找到 Agent 记忆空间：{agent_id!r}"))
        return [(f"agent:{agent_id}", agent_root, False)]

    proj = get_project(raw)
    if proj is None:
        # Fallback: match by project name (case-insensitive).
        matches = [
            p for p in list_projects()
            if not p.is_default and (p.name or "").strip().casefold() == raw.casefold()
        ]
        if len(matches) == 1:
            proj = matches[0]
        elif len(matches) > 1:
            ids = ", ".join(sorted(p.id for p in matches))
            raise ValueError(tr(
                f"multiple projects match {raw!r} ({ids}); pass --project <id>",
                f"有多个项目匹配 {raw!r}（{ids}）；请使用 --project <id>",
            ))
    if proj is None:
        raise ValueError(tr(f"unknown project: {raw!r}", f"未找到项目：{raw!r}"))
    if proj.is_default:
        return [("personal", store.ensure() if ensure_personal else store.root(), False)]
    return [(f"project:{proj.id}", project_layer.project_memory_root(proj.id), True)]


def _load_pinned_blocks(root: Path) -> list[str]:
    try:
        from openprogram.state.memory.runtime import core_pins

        return list(core_pins.load_pinned(root))
    except ImportError:
        pass
    from openprogram.state.memory.workspace_layout import runtime_dir

    path = runtime_dir(root) / "core-pins.json"
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw = payload.get("pinned") if isinstance(payload, dict) else payload
    if not isinstance(raw, list):
        return []
    return [str(x).strip().lstrip("^") for x in raw if str(x or "").strip()]


def _map_stats(root: Path) -> dict[str, Any]:
    from openprogram.state.memory.markdown.parser import read_topic_text
    from openprogram.state.memory.runtime import memory_guide

    if hasattr(memory_guide, "map_stats"):
        try:
            stats = memory_guide.map_stats(root)
            if isinstance(stats, dict):
                return stats
        except Exception as exc:  # noqa: BLE001
            logger.debug("memory_guide.map_stats fallback for %s: %s", root, exc)
    try:
        guide_text = read_topic_text(root / memory_guide.GUIDE_FILE, lossy=True)
    except OSError:
        guide_text = ""
    map_text, _ = memory_guide.split(guide_text)
    map_bytes = len(map_text.encode("utf-8"))
    budget = memory_guide.map_budget(root)
    shown = memory_guide.map_region(root)
    dropped: list[str] = []
    match = re.search(r"left out here, read MEMORY\.md for them:\s*([^)\n]+)\)", shown)
    if match:
        dropped = [s.strip() for s in match.group(1).split(";") if s.strip()]
    truncated = bool(
        dropped
        or "the rest of this section is in MEMORY.md" in shown
        or "MEMORY.md continues; read it for the rest" in shown
        or map_bytes > budget
    )
    return {
        "map_bytes": map_bytes,
        "budget_bytes": budget,
        "truncated": truncated,
        "dropped_sections": dropped,
    }


def _rendered_block_ids(rendered_core_raw: str) -> set[str]:
    """Extract trailing ``^block-id`` anchors from rendered core lines (never ``#^id`` links)."""
    ids: set[str] = set()
    for line in rendered_core_raw.splitlines():
        tail = re.search(r"((?:[ \t]+\^[A-Za-z0-9~_-]+)+)\s*$", line)
        if tail:
            ids.update(re.findall(r"\^([A-Za-z0-9~_-]+)", tail.group(1)))
    return ids


def _core_report(label: str, root: Path) -> dict[str, Any]:
    from openprogram.state.memory.management.config import load_memory_config
    from openprogram.state.memory.markdown.parser import read_topic_file, read_topic_text
    from openprogram.state.memory.runtime import memory_guide
    from openprogram.state.tokenizer import o200k

    config = load_memory_config()
    enc = o200k()
    master = root / "topics" / "core.md"
    if not master.is_file() and (root / "core.md").is_file():
        master = root / "core.md"
    guide = root / memory_guide.GUIDE_FILE
    master_text = read_topic_text(master, lossy=True) if master.is_file() else ""
    guide_text = read_topic_text(guide, lossy=True) if guide.is_file() else ""
    _map_part, rendered_core_raw = memory_guide.split(guide_text)
    rendered_core_clean = memory_guide.without_evidence(rendered_core_raw)
    master_clean = memory_guide.without_evidence(master_text)
    rendered_ids = _rendered_block_ids(rendered_core_raw)
    pinned = _load_pinned_blocks(root)
    pinned_set = set(pinned)

    blocks: list[dict[str, Any]] = []
    if master.is_file():
        try:
            units, _ = read_topic_file(master, root / "topics")
        except Exception:  # noqa: BLE001
            units = []
        seen: set[str] = set()
        for unit in units:
            if unit.memory_id in seen:
                continue
            seen.add(unit.memory_id)
            clean = _BLOCK_ID_TAIL.sub("", memory_guide.without_evidence(unit.content)).strip()
            blocks.append({
                "memory_id": unit.memory_id,
                "headings": list(unit.headings),
                "preview": clean[:120] + ("…" if len(clean) > 120 else ""),
                "tokens": len(enc.encode(clean, disallowed_special=())),
                "kept": (unit.memory_id in rendered_ids) if rendered_core_raw.strip() else False,
                "pinned": unit.memory_id in pinned_set,
            })

    dropped = [b["memory_id"] for b in blocks if not b["kept"]]
    kept = [b["memory_id"] for b in blocks if b["kept"]]
    return {
        "workspace": label,
        "workspace_path": str(root),
        "injection_enabled": config.core_inject,
        "budget_tokens": config.core_max_tokens,
        "master_raw_tokens": len(enc.encode(master_text, disallowed_special=())),
        "master_stripped_tokens": len(enc.encode(master_clean, disallowed_special=())),
        "rendered_raw_tokens": len(enc.encode(rendered_core_raw, disallowed_special=())),
        "rendered_stripped_tokens": len(enc.encode(rendered_core_clean, disallowed_special=())),
        "total_blocks": len(blocks),
        "kept_count": len(kept),
        "dropped_count": len(dropped),
        "pinned_blocks": pinned,
        "dropped_blocks": dropped,
        "blocks": blocks,
        "map": _map_stats(root),
    }


def _ensure_runtime_ports() -> None:
    """Register runtime lower-layer ports (notably ``agent_registry``) lazily.

    Standalone CLI commands run without pre-importing ``openprogram.runtime``;
    leaving ``state.facts.execution.agent_registry`` unregistered causes
    ``writer_status.pending_turn_count`` to raise and fall back to ``None``
    whenever agent-scoped sessions exist.
    """
    from openprogram.state.facts import execution as execution_facts

    if execution_facts._provider("agent_registry") is not None:
        return
    import openprogram.runtime  # noqa: F401 - registers lower-layer ports on first import

    if execution_facts._provider("agent_registry") is None:
        from openprogram.runtime import lower_layers

        lower_layers.register()


def cmd_status(args) -> int:
    from openprogram.state.memory.retrieval import inspect as _inspect

    try:
        targets = resolve_workspaces(
            project=getattr(args, "project", None),
            all_workspaces=bool(getattr(args, "all", False)),
        )
    except ValueError as exc:
        print(str(exc))
        return 1

    _ensure_runtime_ports()

    as_json = bool(getattr(args, "json", False))
    if len(targets) == 1 and not bool(getattr(args, "all", False)):
        label, root, _ = targets[0]
        payload = _inspect.status(root, include_path=True, wait_s=5.0)
        if as_json:
            print(json.dumps({"workspace_label": label, **payload}, indent=2, ensure_ascii=False))
        else:
            print(tr(f"memory root:     {root}", f"记忆目录：       {root}"))
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    rows = []
    for label, root, _ in targets:
        try:
            st = _inspect.status(root, include_path=True, wait_s=5.0)
            rows.append({"workspace_label": label, **st})
        except Exception as exc:  # noqa: BLE001
            rows.append({"workspace_label": label, "workspace_path": str(root), "error": str(exc)})
    if as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        for row in rows:
            lbl = row["workspace_label"]
            if "error" in row:
                print(f"[{lbl}] ERROR: {row['error']}")
                continue
            w = row.get("writer") or {}
            outcome = w.get("last_outcome") or "never"
            fail = (w.get("last_failure") or {}).get("reason_code") if outcome == "failure" else ""
            fail_s = f" ({fail})" if fail else ""
            print(
                f"[{lbl}] topics={row.get('topic_files', 0)} blocks={row.get('blocks', 0)} "
                f"core={'yes' if row.get('core_exists') else 'no'} "
                f"writer={outcome}{fail_s} pending={w.get('pending_turns')}"
            )
    return 0


def cmd_core(args) -> int:
    try:
        targets = resolve_workspaces(
            project=getattr(args, "project", None),
            all_workspaces=bool(getattr(args, "all", False)),
        )
    except ValueError as exc:
        print(str(exc))
        return 1

    reports = [_core_report(label, root) for label, root, _ in targets]
    if getattr(args, "json", False):
        print(json.dumps(reports[0] if len(reports) == 1 else reports, indent=2, ensure_ascii=False))
        return 0

    for rep in reports:
        m = rep["map"]
        print(f"=== Core [{rep['workspace']}] ===")
        print(
            f"  injection: {'on' if rep['injection_enabled'] else 'off'}  "
            f"budget: {rep['budget_tokens']} tokens"
        )
        print(
            f"  master:    {rep['master_stripped_tokens']} stripped tokens "
            f"({rep['master_raw_tokens']} raw with footnotes)"
        )
        print(
            f"  rendered:  {rep['rendered_stripped_tokens']} stripped tokens "
            f"({rep['rendered_raw_tokens']} raw) · "
            f"{rep['kept_count']} kept, {rep['dropped_count']} dropped, "
            f"{len(rep['pinned_blocks'])} pinned"
        )
        print(
            f"  map:       {m['map_bytes']} / {m['budget_bytes']} bytes"
            + (" [TRUNCATED]" if m["truncated"] else "")
        )
        if m.get("dropped_sections"):
            print("  dropped map sections: " + ", ".join(m["dropped_sections"]))
        if rep["blocks"]:
            print("  blocks:")
            for b in rep["blocks"]:
                status_tag = "KEPT" if b["kept"] else "DROPPED"
                pin_tag = " [PINNED]" if b["pinned"] else ""
                print(
                    f"    - ^{b['memory_id']} [{status_tag}{pin_tag}] "
                    f"({b['tokens']} tok) {b['preview']}"
                )
        print()
    return 0


def cmd_recall(args) -> int:
    from openprogram.state.memory.management.config import load_memory_config
    from openprogram.state.memory.retrieval import embedding_model, inspect as _inspect

    try:
        targets = resolve_workspaces(
            project=getattr(args, "project", None),
            all_workspaces=bool(getattr(args, "all", False)),
        )
    except ValueError as exc:
        print(str(exc))
        return 1

    q = " ".join(args.query).strip()
    if not q:
        print(tr("query is required.", "请输入检索词。"))
        return 1

    config = load_memory_config()
    raw_method = (getattr(args, "method", None) or config.retrieval_method or "auto").strip().lower()
    effective_method = "bm25" if raw_method == "agent" else raw_method
    top_k = max(1, min(int(getattr(args, "top_k", None) or 8), 10))
    explain = bool(getattr(args, "explain", False))
    as_json = bool(getattr(args, "json", False))

    params = _py_inspect.signature(_inspect.search).parameters
    spec = embedding_model.resolve_model_spec()

    outputs: list[dict[str, Any]] = []
    for label, root, _ in targets:
        kwargs: dict[str, Any] = {"method": effective_method, "top_k": top_k}
        if explain and "explain" in params:
            kwargs["explain"] = True
        try:
            found = _inspect.search(root, q, **kwargs)
        except Exception as exc:  # noqa: BLE001
            outputs.append({"workspace": label, "error": str(exc), "results": []})
            continue
        results = list(found.get("results") or [])
        filtered_out = list(found.get("filtered_out") or [])
        if explain and "explain" not in params:
            best = max(
                (float(h.get("final_score", h.get("score", h.get("similarity", 0.0))) or 0.0) for h in results),
                default=0.0,
            )
            annotated = []
            for h in results:
                score = float(h.get("final_score", h.get("score", h.get("similarity", 0.0))) or 0.0)
                cov = h.get("coverage")
                passed = True
                reason = ""
                if cov is not None and float(cov) < 0.35:
                    passed = False
                    reason = f"coverage {float(cov):.2f} < 0.35"
                elif best > 0 and score < best * 0.6:
                    passed = False
                    reason = f"score {score:.3f} < 0.6 * top ({best:.3f})"
                row = {**h, "passed_recall": passed, "filter_reason": reason}
                annotated.append(row)
                if not passed:
                    filtered_out.append(row)
            results = annotated
        outputs.append({
            "workspace": label,
            "query": q,
            "method": raw_method,
            "resolved_method": found.get("resolved_method") or found.get("method") or effective_method,
            "embedding_model": found.get("embedding_model") or spec.model_id,
            "multilingual": found.get("multilingual", spec.multilingual),
            "cjk_bypassed": found.get("cjk_bypassed", False),
            "results": results,
            "filtered_out": filtered_out,
        })

    if as_json:
        print(json.dumps(outputs[0] if len(outputs) == 1 else outputs, indent=2, ensure_ascii=False))
        return 0

    any_hits = False
    for out in outputs:
        if "error" in out:
            print(f"[{out['workspace']}] error: {out['error']}")
            continue
        results = out["results"]
        if explain:
            print(
                f"=== Recall [{out['workspace']}] method={out['resolved_method']} "
                f"encoder={out['embedding_model']} multilingual={out['multilingual']} "
                f"cjk_bypassed={out['cjk_bypassed']} ==="
            )
        elif len(outputs) > 1:
            print(f"=== [{out['workspace']}] ===")
        if not results:
            if len(outputs) == 1:
                print(tr(f"No memories matched {q!r}.", f"没有与 {q!r} 匹配的记忆。"))
            continue
        any_hits = True
        for hit in results:
            block = hit.get("event_id")
            head = hit.get("path", "?") + (f"#^{block}" if block else "")
            if explain:
                parts = []
                if hit.get("matched_by"):
                    parts.append("by=" + ",".join(hit["matched_by"]))
                if hit.get("final_score") is not None:
                    parts.append(f"final={float(hit['final_score']):.4f}")
                elif hit.get("score") is not None:
                    parts.append(f"score={float(hit['score']):.4f}")
                if "coverage" in hit and hit["coverage"] is not None:
                    parts.append(f"cov={float(hit['coverage']):.2f}")
                if "similarity" in hit and hit["similarity"] is not None:
                    parts.append(f"sim={float(hit['similarity']):.3f}")
                status_s = "PASS" if hit.get("passed_recall", True) else f"FILTERED({hit.get('filter_reason')})"
                parts.append(status_s)
                print(f"--- {head}  [{' · '.join(parts)}]")
            else:
                print(f"--- {head}")
            print(hit.get("content", "").strip())
            print()
        if explain and out["filtered_out"]:
            print(f"  filtered_out: {len(out['filtered_out'])} hit(s)")
    if not any_hits and len(outputs) > 1:
        print(tr(f"No memories matched {q!r}.", f"没有与 {q!r} 匹配的记忆。"))
    return 0


def _is_legacy_session_lock(lock_path: Path) -> bool:
    """True for legacy per-session ``writer-<id>.lock`` files; excludes the
    permanent 64-slot ``writer-slot-00..63.lock`` pool."""
    name = lock_path.name
    return name.startswith("writer-") and name.endswith(".lock") and not name.startswith("writer-slot-")


def _is_lock_inactive(lock_path: Path) -> bool:
    """True when ``lock_path`` is not currently held by any live process."""
    try:
        with lock_path.open("r+b") as fh:
            try:
                locking.flock(fh.fileno(), locking.LOCK_EX | locking.LOCK_NB)
            except OSError:
                return False
            try:
                return True
            finally:
                locking.flock(fh.fileno(), locking.LOCK_UN)
    except OSError:
        return False


def _try_unlink_inactive_lock(lock_path: Path) -> bool:
    """Acquire ``LOCK_EX | LOCK_NB``, verify the path still resolves to the
    locked inode (preventing POSIX TOCTOU unlink races), and unlink *while*
    still holding the lock. Returns True only if unlinked."""
    try:
        with lock_path.open("r+b") as fh:
            try:
                locking.flock(fh.fileno(), locking.LOCK_EX | locking.LOCK_NB)
            except OSError:
                return False
            try:
                if os.name == "posix":
                    try:
                        fd_stat = os.fstat(fh.fileno())
                        path_stat = os.stat(lock_path)
                    except OSError:
                        return False
                    if fd_stat.st_ino != path_stat.st_ino or fd_stat.st_dev != path_stat.st_dev:
                        return False
                lock_path.unlink(missing_ok=True)
                return True
            except OSError:
                return False
            finally:
                locking.flock(fh.fileno(), locking.LOCK_UN)
    except OSError:
        return False


def _workspace_has_cjk(root: Path, *, sample_limit: int = 30) -> bool:
    topics = root / "topics"
    if not topics.is_dir():
        return False
    checked = 0
    for path in topics.rglob("*.md"):
        if not path.is_file():
            continue
        checked += 1
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")[:2048]
        except OSError:
            continue
        if _CJK_RE.search(text):
            return True
        if checked >= sample_limit:
            break
    return False


def _recent_agent_history_errors(rdir: Path, *, tail: int = 50) -> dict[str, Any]:
    path = rdir / "agent-history.jsonl"
    if not path.is_file():
        return {"checked": 0, "errors": 0, "error_types": {}}
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-tail:]
    except OSError:
        return {"checked": 0, "errors": 0, "error_types": {}}
    checked = 0
    errors = 0
    types: Counter[str] = Counter()
    for line in lines:
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        checked += 1
        if d.get("error"):
            errors += 1
            types[str(d["error"]).split(":", 1)[0][:60]] += 1
    return {"checked": checked, "errors": errors, "error_types": dict(types)}


def _diagnose_workspace(label: str, root: Path, *, fix: bool = False) -> dict[str, Any]:
    _ensure_runtime_ports()
    from openprogram.state.memory.markdown import read_topic_tree
    from openprogram.state.memory.retrieval import embedding_model, inspect as _inspect
    from openprogram.state.memory.workspace_layout import runtime_dir

    issues: list[dict[str, Any]] = []
    fixed: list[str] = []
    rdir = runtime_dir(root)

    # 1. Topic parse / non-text files
    tree = read_topic_tree(root / "topics")
    if tree.problems:
        issues.append({
            "severity": "error",
            "code": "TOPIC_PARSE_PROBLEMS",
            "count": len(tree.problems),
            "message": f"{len(tree.problems)} topic file(s) failed to parse or are not UTF-8 text.",
        })

    # 2. Leaked inactive legacy writer-*.lock files (skip permanent writer-slot-*.lock pool)
    lock_files = (
        [p for p in sorted(rdir.glob("writer-*.lock")) if _is_legacy_session_lock(p)]
        if rdir.is_dir() else []
    )
    if lock_files:
        if fix:
            removed = sum(1 for lp in lock_files if _try_unlink_inactive_lock(lp))
            if removed:
                fixed.append(f"removed {removed} inactive writer-*.lock file(s)")
        else:
            inactive_locks = [p for p in lock_files if _is_lock_inactive(p)]
            if inactive_locks:
                issues.append({
                    "severity": "warn",
                    "code": "LEAKED_WRITER_LOCKS",
                    "count": len(inactive_locks),
                    "message": f"{len(inactive_locks)} stale writer-*.lock file(s) in {rdir.name}/ (run with --fix to clean).",
                })

    # 3. Stale legacy facts.db
    facts_db = root / "facts.db"
    if facts_db.is_file():
        if fix:
            try:
                facts_db.unlink(missing_ok=True)
                fixed.append("removed stale legacy facts.db")
            except OSError:
                pass
        else:
            issues.append({
                "severity": "warn",
                "code": "STALE_FACTS_DB",
                "bytes": facts_db.stat().st_size,
                "message": "Legacy facts.db found (incompatible with current Topic Markdown; run with --fix to remove).",
            })

    # 4. English-only embedding model with CJK topics
    spec = embedding_model.resolve_model_spec()
    if not spec.multilingual and embedding_model.semantic_available() and _workspace_has_cjk(root):
        issues.append({
            "severity": "warn",
            "code": "ENGLISH_ONLY_EMBEDDING_WITH_CJK",
            "model": spec.model_id,
            "message": (
                f"Active embedding model {spec.model_id} is English-only while this workspace "
                "contains CJK topics. Consider switching memory.retrieval.embedding_model to "
                "multilingual-e5-small or bge-small-zh."
            ),
        })

    # 5. Core dropped ratio & footnote overhead
    core = _core_report(label, root)
    if core["dropped_count"] > 0:
        issues.append({
            "severity": "warn",
            "code": "CORE_BLOCKS_DROPPED",
            "dropped_count": core["dropped_count"],
            "total_blocks": core["total_blocks"],
            "rendered_stripped_tokens": core["rendered_stripped_tokens"],
            "budget_tokens": core["budget_tokens"],
            "message": (
                f"{core['dropped_count']} of {core['total_blocks']} core block(s) are dropped "
                f"(rendered {core['rendered_stripped_tokens']} / {core['budget_tokens']} tok)."
            ),
        })

    # 6. MEMORY.md map truncation
    if core["map"]["truncated"]:
        issues.append({
            "severity": "warn",
            "code": "MAP_TRUNCATED",
            "map_bytes": core["map"]["map_bytes"],
            "budget_bytes": core["map"]["budget_bytes"],
            "message": (
                f"MEMORY.md map ({core['map']['map_bytes']} B) exceeds prompt budget "
                f"({core['map']['budget_bytes']} B); some sections are omitted."
            ),
        })

    # 7. Writer status & recent agent-history failure rate
    st = _inspect.status(root, include_path=False)
    writer = st.get("writer") or {}
    if writer.get("paused"):
        issues.append({
            "severity": "error",
            "code": "WRITER_PAUSED",
            "reason_code": writer["paused"].get("reason_code"),
            "message": f"Background writing is paused ({writer['paused'].get('reason_code')}).",
        })
    elif writer.get("last_outcome") == "failure":
        reason = (writer.get("last_failure") or {}).get("reason_code", "UNKNOWN")
        issues.append({
            "severity": "error",
            "code": "WRITER_LAST_FAILED",
            "reason_code": reason,
            "message": f"Last background write failed ({reason}).",
        })

    recent_hist = _recent_agent_history_errors(rdir)
    if recent_hist["checked"] >= 5 and recent_hist["errors"] / recent_hist["checked"] >= 0.25:
        issues.append({
            "severity": "warn",
            "code": "HIGH_WRITER_ERROR_RATE",
            "errors": recent_hist["errors"],
            "checked": recent_hist["checked"],
            "message": (
                f"{recent_hist['errors']}/{recent_hist['checked']} recent background memory "
                "agent runs errored."
            ),
        })

    return {
        "workspace": label,
        "workspace_path": str(root),
        "topic_files": st.get("topic_files", 0),
        "blocks": st.get("blocks", 0),
        "ok": not any(i["severity"] == "error" for i in issues),
        "issues": issues,
        "fixed": fixed,
        "recent_history": recent_hist,
    }


def cmd_doctor(args) -> int:
    from openprogram.state.paths import get_state_dir

    try:
        targets = resolve_workspaces(
            project=getattr(args, "project", None),
            all_workspaces=bool(getattr(args, "all", False)),
        )
    except ValueError as exc:
        print(str(exc))
        return 1

    fix = bool(getattr(args, "fix", False))
    as_json = bool(getattr(args, "json", False))
    reports = [_diagnose_workspace(label, root, fix=fix) for label, root, _ in targets]

    # Also check legacy <state>/memory/facts.db when inspecting personal or --all.
    global_fixed: list[str] = []
    global_issues: list[dict[str, Any]] = []
    if any(lbl == "personal" for lbl, _, _ in targets):
        legacy_facts = get_state_dir() / "memory" / "facts.db"
        if legacy_facts.is_file():
            if fix:
                try:
                    legacy_facts.unlink(missing_ok=True)
                    global_fixed.append(f"removed legacy {legacy_facts}")
                except OSError:
                    pass
            else:
                global_issues.append({
                    "severity": "warn",
                    "code": "STALE_LEGACY_FACTS_DB",
                    "message": f"Stale legacy facts.db found at {legacy_facts} (run with --fix to remove).",
                })

    if as_json:
        print(json.dumps({
            "workspaces": reports,
            "global_issues": global_issues,
            "global_fixed": global_fixed,
        }, indent=2, ensure_ascii=False))
        return 0 if all(r["ok"] for r in reports) else 1

    for rep in reports:
        badge = "OK" if not rep["issues"] else ("ERROR" if not rep["ok"] else "WARN")
        print(f"[{badge}] {rep['workspace']} ({rep['topic_files']} topics, {rep['blocks']} blocks)")
        for item in rep["fixed"]:
            print(f"  fixed: {item}")
        for issue in rep["issues"]:
            print(f"  {issue['severity'].upper()} [{issue['code']}]: {issue['message']}")
    for item in global_fixed:
        print(f"  fixed: {item}")
    for issue in global_issues:
        print(f"  {issue['severity'].upper()} [{issue['code']}]: {issue['message']}")
    return 0 if all(r["ok"] for r in reports) else 1


def cmd_flush(args) -> int:
    import openprogram.runtime  # noqa: F401 - registers memory writer agent
    from openprogram.state.memory import project_layer
    from openprogram.state.memory.backend import (
        WriteFailure,
        classify_memory_write_failure,
    )
    from openprogram.state.memory.management.config import load_memory_config
    from openprogram.state.memory.runtime.writer_status import _existing_workspace_id
    from openprogram.state.memory.waiting_turns import waiting_counts
    from openprogram.state.memory.writing import write as write_memory
    from openprogram.state.store.current import current_store

    def _flush_one(session_id: str) -> WriteFailure | None:
        try:
            return write_memory(
                session_id,
                None,
                token_threshold=load_memory_config().write_batch_tokens,
                force=True,
            )
        except Exception as exc:  # noqa: BLE001
            failure = classify_memory_write_failure(exc)
            return WriteFailure(
                str(exc),
                retryable=failure.retryable,
                reason_code=failure.reason_code,
            )

    as_json = bool(getattr(args, "json", False))
    explicit_session = (getattr(args, "session", None) or "").strip()
    if explicit_session:
        res = _flush_one(explicit_session)
        ok = res is None or not getattr(res, "reason_code", None)
        payload = {
            "ok": ok,
            "flushed_sessions": [explicit_session] if ok else [],
            "errors": [] if ok else [{
                "session_id": explicit_session,
                "reason_code": str(getattr(res, "reason_code", res)),
                "message": str(getattr(res, "reason", None) or getattr(res, "message", "") or ""),
            }],
        }
        if as_json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
        else:
            if ok:
                print(tr(f"Flushed session {explicit_session}.", f"已写入对话 {explicit_session}。"))
            else:
                print(tr(f"Failed flushing {explicit_session}: {payload['errors'][0]['reason_code']}",
                         f"写入对话 {explicit_session} 失败：{payload['errors'][0]['reason_code']}"))
        return 0 if ok else 1

    try:
        targets = resolve_workspaces(
            project=getattr(args, "project", None),
            all_workspaces=bool(getattr(args, "all", False)),
        )
    except ValueError as exc:
        print(str(exc))
        return 1

    db = current_store()
    rows = db.list_sessions(limit=500, include_archived=False) or []
    summary = []
    any_error = False

    for label, root, is_project in targets:
        ws_id = _existing_workspace_id(root)
        candidates: list[str] = []
        for row in rows:
            sid = str(row.get("id") or "")
            if not sid or row.get("agent_trial") or row.get("private"):
                continue
            if is_project:
                proot = project_layer.project_root(sid)
                if proot is None or proot.resolve() != root.resolve():
                    continue
            elif label == "personal":
                if project_layer.write_root(sid) is not None:
                    continue
            else:
                continue
            candidates.append(sid)
        facts = db.facts_for(candidates, wait=3.0) if candidates else {}
        groups = {sid: (f["memory"] if f else None) for sid, f in facts.items()}
        counts = waiting_counts(groups, ws_id) if groups else {}
        pending_sids = [sid for sid in candidates if (counts.get(sid) or 0) > 0]

        flushed: list[str] = []
        errors: list[dict[str, str]] = []
        for sid in pending_sids:
            res = _flush_one(sid)
            if res is not None and getattr(res, "reason_code", None):
                any_error = True
                errors.append({
                    "session_id": sid,
                    "reason_code": str(res.reason_code),
                    "message": str(getattr(res, "reason", None) or getattr(res, "message", "") or ""),
                })
            else:
                flushed.append(sid)
        summary.append({
            "workspace": label,
            "checked": len(candidates),
            "pending_found": len(pending_sids),
            "flushed_sessions": flushed,
            "errors": errors,
        })

    if as_json:
        print(json.dumps(summary[0] if len(summary) == 1 else summary, indent=2, ensure_ascii=False))
    else:
        for row in summary:
            print(
                f"[{row['workspace']}] flushed {len(row['flushed_sessions'])} / "
                f"{row['pending_found']} pending session(s) (checked {row['checked']})"
            )
            for err in row["errors"]:
                print(f"  ERROR {err['session_id']}: {err['reason_code']}")
    return 1 if any_error else 0


def cmd_reindex(args) -> int:
    from openprogram.state.memory.retrieval import bm25, embedding, embedding_model, inspect as _inspect
    from openprogram.state.memory.workspace_layout import runtime_dir

    try:
        targets = resolve_workspaces(
            project=getattr(args, "project", None),
            all_workspaces=bool(getattr(args, "all", False)),
        )
    except ValueError as exc:
        print(str(exc))
        return 1

    want_embeddings = bool(getattr(args, "embeddings", False))
    as_json = bool(getattr(args, "json", False))
    results = []

    for label, root, _ in targets:
        rdir = runtime_dir(root)
        # Drop cached in-process indexes and remove topics.sqlite so it rebuilds cleanly.
        _inspect._clear_search_index_cache_for_tests()
        topics_db = rdir / "topics.sqlite"
        for suffix in ("", "-wal", "-shm"):
            Path(str(topics_db) + suffix).unlink(missing_ok=True)
        bm25_idx = bm25.MemoryBM25Index(root)
        bm25_idx.refresh(wait=None)
        row: dict[str, Any] = {
            "workspace": label,
            "bm25_rebuilt": True,
            "embeddings_rebuilt": False,
        }
        if want_embeddings or embedding_model.semantic_available():
            emb_db = rdir / "embeddings.sqlite"
            for suffix in ("", "-wal", "-shm"):
                Path(str(emb_db) + suffix).unlink(missing_ok=True)
            if embedding_model.semantic_available():
                try:
                    emb_idx = embedding.MemoryEmbeddingIndex(root)
                    emb_idx.refresh(wait=None) if hasattr(emb_idx, "refresh") else emb_idx.search("warmup", top_k=1)
                    row["embeddings_rebuilt"] = True
                except Exception as exc:  # noqa: BLE001
                    row["embeddings_error"] = str(exc)
            elif want_embeddings:
                row["embeddings_error"] = "local embedding model/packages not installed"
        results.append(row)

    if as_json:
        print(json.dumps(results[0] if len(results) == 1 else results, indent=2, ensure_ascii=False))
    else:
        for row in results:
            emb_note = (
                "embeddings=rebuilt"
                if row["embeddings_rebuilt"]
                else (f"embeddings=error({row['embeddings_error']})" if row.get("embeddings_error") else "embeddings=skipped")
            )
            print(f"[{row['workspace']}] bm25=rebuilt · {emb_note}")
    return 0


def cmd_show(args) -> int:
    from openprogram.state.memory.retrieval import inspect as _inspect

    try:
        targets = resolve_workspaces(project=getattr(args, "project", None))
    except ValueError as exc:
        print(str(exc))
        return 1
    _label, root, _ = targets[0]
    try:
        found = _inspect.read_file(root, args.path)
    except Exception as exc:  # noqa: BLE001
        print(tr(f"Cannot read {args.path!r}: {exc}", f"无法读取 {args.path!r}：{said(exc)}"))
        return 1
    print(found.get("content", ""))
    return 0


def cmd_export(args) -> int:
    try:
        targets = resolve_workspaces(
            project=getattr(args, "project", None),
            all_workspaces=bool(getattr(args, "all", False)),
            ensure_personal=False,
        )
    except ValueError as exc:
        print(str(exc))
        return 1

    out = getattr(args, "out", None) or (
        f"./openprogram-memory-{_dt.date.today().isoformat()}.tar.gz"
    )
    with tarfile.open(out, "w:gz") as tar:
        if len(targets) == 1 and targets[0][0] == "personal":
            tar.add(str(targets[0][1]), arcname="memory")
        else:
            for label, root, _ in targets:
                if root.exists():
                    safe_arc = label.replace(":", "/")
                    tar.add(str(root), arcname=f"memory/{safe_arc}")
    print(tr(f"exported to {out}", f"已导出到 {out}"))
    return 0


def cmd_sleep(args) -> int:
    import openprogram.runtime  # noqa: F401 - registers the memory writer agent
    from openprogram.state.memory import project_layer
    from openprogram.state.memory.scheduler import reorganize_projects
    from openprogram.state.memory.writing import reorganize

    model = getattr(args, "model", None)
    project = getattr(args, "project", None)
    if project:
        try:
            targets = resolve_workspaces(project=project)
        except ValueError as exc:
            print(str(exc))
            return 1
        label, root, is_project = targets[0]
        if is_project or label.startswith("agent:"):
            with project_layer.use(root, write=True):
                report = reorganize(model=model)
        else:
            report = reorganize(model=model)
        print(json.dumps({"workspace": label, **report}, indent=2, ensure_ascii=False))
        return 0

    report = reorganize(model=model)
    projects = reorganize_projects(model=model)
    if projects:
        report = {**report, "projects": projects}
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


def cmd_regroup(args) -> int:
    from openprogram.state.memory.management import filing as _filing
    from openprogram.state.memory.writing import regroup as _regroup

    plan_file = getattr(args, "plan", None)
    dry_run = bool(getattr(args, "dry_run", False))
    root_arg = getattr(args, "root", None)
    project_arg = getattr(args, "project", None)
    if project_arg and not root_arg:
        try:
            targets = resolve_workspaces(project=project_arg)
            root_arg = str(targets[0][1])
        except ValueError as exc:
            print(str(exc))
            return 1
    if not plan_file and not dry_run:
        import openprogram.runtime  # noqa: F401 - registers the memory writer agent
    try:
        report = _regroup(
            root=root_arg,
            plan=_filing.load_plan(plan_file) if plan_file else None,
            dry_run=dry_run,
            model=getattr(args, "model", None),
        )
    except (OSError, ValueError) as exc:
        print(tr(f"Cannot regroup: {exc}", f"无法重新归类：{said(exc)}"))
        return 1
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0
