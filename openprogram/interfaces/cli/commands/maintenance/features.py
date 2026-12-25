"""``openprogram features``: what is downloaded only when asked, from a terminal.

The same list as Settings > Features (``interfaces/server/optional_features``):
``list`` shows each feature and the browsers found here, ``install`` downloads
one on this terminal with its progress, ``update`` downloads again now what an
earlier version installed (the server does it 30 seconds after it starts),
``uninstall`` deletes one again. A server with no window downloads the
background browser this way.
"""
from __future__ import annotations

import json
import sys
from typing import Any

from openprogram.host._platform.language import read, said, tr


def _amount(used: int) -> str:
    for unit, size in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if used >= size:
            return f"{used / size:.1f} {unit}" if used < 10 * size else f"{used // size} {unit}"
    return f"{used} B"


def _state(row: dict[str, Any]) -> str:
    if row.get("outdated"):
        return tr("an earlier version's · `openprogram features update` downloads it again",
                  "来自较早的版本 · `openprogram features update` 可以重新下载")
    if row["state"] == "installed":
        return tr("installed", "已安装") + (f" · {_amount(row['used'])}" if row.get("used") is not None else "")
    if row["unavailable"]:
        return tr("not available: ", "不可用：") + read(row, "unavailable")
    if row["state"] == "installing":
        done = row.get("progress")
        return (tr("updating", "正在更新") if row.get("updating") else tr("downloading", "正在下载")) + (
            f" {round(done * 100)}%" if done is not None else "")
    download = tr(" · download ", " · 需要下载") + read(row, "size") if row["size"] else ""
    if row.get("covered"):
        # Something already on this computer does the job; a download is still possible.
        return tr("not needed", "不需要") + f" · {read(row, 'detail')}{download}"
    words = tr("failed: ", "失败：") + row["error"] if row["state"] == "failed" else tr("not installed", "未安装")
    return words + download + (f" · {read(row, 'detail')}" if row["detail"] else "")


def cmd_features_list(as_json: bool = False) -> int:
    from openprogram.interfaces.server import optional_features as features
    report = features.report(wait_for_sizes=True)
    if as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    width = max((len(row["id"]) for row in report["features"]), default=0)
    for number, group in enumerate(report.get("groups") or []):
        print(("\n" if number else "") + read(group, "label"))
        for row in report["features"]:
            if row.get("group") == group["id"]:
                print(f"  {row['id']:<{width}}  {read(row, 'label')}{tr(': ', '：')}{_state(row)}")
                if row.get("warning"):
                    print(f"  {'':<{width}}  {read(row, 'warning')}")
    if report["browsers"]:
        print(tr("\nYour browsers", "\n你的浏览器"))
        for browser in report["browsers"]:
            ready = tr("ready", "可用") if browser["ready"] else tr("extension not installed", "未安装扩展")
            if browser["engine"] == "chromium" and browser["ready"]:
                ready = tr("extension installed", "已安装扩展")
            print(f"  {browser['label']}{tr(': ', '：')}{ready}")
    return 0


def _progress(shown: list[int], words: str):
    def progress(fraction: float) -> None:
        percent = int(max(0.0, min(fraction, 1.0)) * 100)
        if sys.stdout.isatty():
            if percent != shown[0]:
                shown[0] = percent
                sys.stdout.write(f"\r  {words} {percent}%")
                sys.stdout.flush()
            return
        # A log or pipe gets a line every tenth instead of carriage returns run together.
        if percent // 10 != shown[0] // 10:
            if shown[0] >= 0:
                sys.stdout.write("\n")
            shown[0] = percent
            sys.stdout.write(f"  {words} {percent}%")
            sys.stdout.flush()
    return progress


def cmd_features_update() -> int:
    """Download again, here and now, each feature an earlier version installed."""
    from openprogram.interfaces.server import optional_features as features
    outdated = [row["id"] for row in features.report()["features"] if row.get("outdated")]
    if not outdated:
        print(tr("  every feature is this version's", "  所有功能都来自当前版本"))
        return 0
    failed = 0
    for identifier in outdated:
        shown = [-1]
        try:
            features.download_now(identifier, _progress(shown, tr(f"updating {identifier}", f"正在更新 {identifier}")), update=True)
        except KeyboardInterrupt:
            print(tr("\n  stopped", "\n  已停止"), file=sys.stderr)
            return 130
        except Exception as exc:  # noqa: BLE001 - the reason is the whole answer
            print(("\n" if shown[0] >= 0 else "") + tr("[error] ", "[错误] ") + f"{identifier}: {said(exc)}", file=sys.stderr)
            failed += 1
            continue
        print(("\n" if shown[0] >= 0 else "") + tr(f"  {identifier}: updated", f"  {identifier}：已更新"))
    return 1 if failed else 0


def _unknown(identifier: str) -> int:
    print(tr(f"[error] no feature is called {identifier!r}; `openprogram features list` names them",
             f"[错误] 没有名为 {identifier!r} 的功能；`openprogram features list` 可查看名称"), file=sys.stderr)
    return 2


def cmd_features_install(identifier: str) -> int:
    from openprogram.interfaces.server import optional_features as features
    shown = [-1]
    progress = _progress(shown, tr("downloading", "正在下载"))

    try:
        downloaded = features.download_now(identifier, progress)
    except features.UnknownFeature:
        return _unknown(identifier)
    except KeyboardInterrupt:
        print(tr("\n  stopped", "\n  已停止"), file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - the reason is the whole answer
        print(("\n" if shown[0] >= 0 else "") + tr("[error] ", "[错误] ") + said(exc), file=sys.stderr)
        return 1
    if shown[0] >= 0:
        print()
    print(tr(f"  {identifier}: {'installed' if downloaded else 'already installed'}",
             f"  {identifier}：{'已安装' if downloaded else '之前已安装'}"))
    # What still keeps it from working, such as Chromium's system libraries on Linux.
    warning = next((read(row, "warning") for row in features.report()["features"] if row["id"] == identifier), "")
    if warning:
        print(f"  {warning}")
    return 0


def cmd_features_uninstall(identifier: str) -> int:
    from openprogram.interfaces.server import optional_features as features
    try:
        features.uninstall(identifier)
    except features.UnknownFeature:
        return _unknown(identifier)
    except features.NotRemovable as exc:
        print(tr("[error] ", "[错误] ") + said(exc), file=sys.stderr)
        return 1
    print(tr(f"  {identifier}: uninstalled", f"  {identifier}：已卸载"))
    return 0
