"""``openprogram logs`` — inspect the various log files.

OpenProgram writes three log files under the active profile's state directory
(``~/.openprogram`` by default, or ``~/.openprogram-<profile>``):

* ``worker.log`` — backend webui + worker stdout/stderr
* ``logs/runtime.log`` — provider probe / detect /
  agent runtime diagnostic chatter (silent on the terminal,
  always written here so it's findable)
* ``logs/ink-startup.log`` — Python startup chatter
  during Ink TUI launch (warnings, provider probes that ran
  while stdio was dup2'd into this file)

Verbs:

  openprogram logs                 # default: tail worker.log
  openprogram logs list            # show all log files with size + mtime
  openprogram logs path [name]     # print absolute path (for piping)
  openprogram logs tail [name] [-n N] [-f]   # tail (optionally follow)

``name`` is fuzzy: ``worker`` / ``runtime`` / ``ink`` all match.
Cross-platform — no tail / less / head dependency; written in
pure Python.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Optional
from openprogram.host._platform.filesystem import format_byte_size
from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import terminal


def _log_targets() -> list[tuple[str, Path]]:
    """Return ``[(name, path), ...]`` for every known log.

    All are under the active profile state dir. ``worker.log`` sits at its
    root; runtime/Ink logs live in ``logs/``.
    """
    from openprogram.operations.diagnostics.bundle import log_files
    return log_files()


def _resolve(name: Optional[str]) -> Optional[Path]:
    """Fuzzy-match ``name`` to a known log. ``None`` → worker.log
    (the most useful default for "what's the server doing?")."""
    targets = _log_targets()
    if not name:
        return targets[0][1]
    needle = name.lower()
    for tag, path in targets:
        if tag == needle or tag.startswith(needle) or needle in tag:
            return path
    return None


def _human_age(seconds: float) -> str:
    if seconds < 60:
        return tr(f"{int(seconds)}s ago", f"{int(seconds)} 秒前")
    if seconds < 3600:
        return tr(f"{int(seconds // 60)}m ago", f"{int(seconds // 60)} 分钟前")
    if seconds < 86400:
        return tr(f"{int(seconds // 3600)}h ago", f"{int(seconds // 3600)} 小时前")
    return tr(f"{int(seconds // 86400)}d ago", f"{int(seconds // 86400)} 天前")


def _cmd_logs_list() -> int:
    rows = []
    now = time.time()
    for tag, path in _log_targets():
        if path.exists():
            stat = path.stat()
            rows.append((tag, str(path), format_byte_size(stat.st_size),
                         _human_age(now - stat.st_mtime)))
        else:
            rows.append((tag, str(path), tr("(missing)", "不存在"), ""))
    if not rows:
        print(tr("No logs known.", "没有日志。"))
        return 0
    head = (tr("name", "名称"), tr("path", "路径"), tr("size", "大小"), tr("updated", "更新"))
    name_w, size_w, age_w = (max(terminal.cells(r[i]) for r in rows) for i in (0, 2, 3))
    for name, path, size, age in (head, *rows):
        # A heading wider than its column is written out, not cut.
        print("  ".join([_padded(name, name_w), _padded(size, size_w, right=True), _padded(age, age_w), path]))
    return 0


def _padded(text: str, width: int, *, right: bool = False) -> str:
    return terminal.fit(text, max(width, terminal.cells(text)), right=right)


def _cmd_logs_path(name: Optional[str]) -> int:
    path = _resolve(name)
    if path is None:
        print(tr(f"Unknown log: {name!r}. Try `openprogram logs list`.", f"没有日志 {name!r}。运行 `openprogram logs list` 查看可用的日志。"),
              file=sys.stderr)
        return 2
    print(str(path))
    return 0


def _cmd_logs_tail(name: Optional[str], lines: int, follow: bool) -> int:
    """Last ``lines`` lines, then optionally follow appends."""
    path = _resolve(name)
    if path is None:
        print(tr(f"Unknown log: {name!r}. Try `openprogram logs list`.", f"没有日志 {name!r}。运行 `openprogram logs list` 查看可用的日志。"),
              file=sys.stderr)
        return 2
    if not path.exists():
        print(tr(f"Log file does not exist yet: {path}", f"日志文件还不存在：{path}"), file=sys.stderr)
        return 1

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            # Tail: read all, keep last N lines. For huge files we
            # could seek to EOF and back, but log files here are
            # rotated at ~MB scale so reading all is fine and simpler.
            all_lines = f.readlines()
            tail_lines = all_lines[-lines:] if lines > 0 else all_lines
            sys.stdout.write("".join(tail_lines))
            if not follow:
                return 0
            # Follow: poll for appends. inotify / kqueue would be
            # platform-specific; polling is portable + good enough
            # for a log viewer (~500ms latency).
            f.seek(0, 2)  # to EOF
            try:
                while True:
                    line = f.readline()
                    if line:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                    else:
                        time.sleep(0.5)
            except KeyboardInterrupt:
                return 0
    except OSError as e:
        print(tr(f"Failed to read {path}: {e}", f"无法读取 {path}：{e}"), file=sys.stderr)
        return 1


__all__ = ["_cmd_logs_list", "_cmd_logs_path", "_cmd_logs_tail"]
