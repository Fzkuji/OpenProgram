"""``openprogram upgrade`` on a version-store install: what it does, and what it prints.

The command line and the new version installing itself (``rescue``) run the
same function, so the App reads one kind of answer from both.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Optional

from openprogram.host._platform.language import read, said, tr

# Information only: an old pointer is still the newest one this install can verify.
STALE_POINTER_DAYS = 60


def _print_store_status(status: dict, *, as_json: bool, dry_run: bool) -> int:
    if as_json:
        print(json.dumps({"ok": True, "dry_run": dry_run, **status}, indent=2))
        return 0
    print(tr("  current        ", "  当前版本  ") + str(status["current_version"] or tr("unknown", "未知")))
    latest = status["latest_version"]
    if status.get("commit"):
        latest = tr(f"{latest} (build {status['commit']}, published {status['published_at']})",
                    f"{latest}（构建 {status['commit']}，发布于 {status['published_at']}）")
    print(tr(f"  latest         {latest}", f"  最新版本  {latest}"))
    if (status.get("published_days_ago") or 0) >= STALE_POINTER_DAYS:
        print(tr(f"  note           nothing has been published for {status['published_days_ago']} days",
                 f"  说明      已有 {status['published_days_ago']} 天没有发布新版本"))
    print(tr("  update         ", "  更新      ") + (tr("available", "有可用的更新") if status["update_available"]
                                                    else tr("up to date", "已是最新")))
    if status["update_available"] and status["can_apply"]:
        size = f"{status['download_bytes'] / (1024 ** 2):.1f} MB"
        print(tr(f"  download       {size}", f"  下载大小  {size}"))
    elif status["update_available"]:
        print(tr(f"  cannot apply   {status['detail']}", f"  无法应用  {status['detail']}"))
    if dry_run:
        print(tr("  dry run        no files or processes changed", "  试运行    没有更改文件或进程"))
    return 0


def run(
    directory: Optional[str], *, as_json: bool, check_only: bool = False, dry_run: bool = False,
    prepare: bool = False, apply_held: bool = False, rescue: bool = False, quiet: bool = False,
    screen: Any = None,
) -> int:
    """An official update on a version-store install: fetched or from a local copy, then through a switch.

    ``prepare`` downloads, builds and tries the update and holds it for a
    restart; the next plain run switches to the held update. ``rescue`` is the
    new version installing itself (``official.rescue``), which a run from the
    command line turns to when the installed updater could not do it; ``quiet``
    reports only a failure, for the first half of that. ``screen`` shows the
    update to a person: a context manager with ``phase(name, downloaded,
    total)``, ``finish(ok)`` and ``tell(ok, text)``.
    """
    from openprogram.operations.self_update.control import official_update
    from openprogram.operations.self_update.official import fetch
    from openprogram.operations.self_update.official.repository import ReleaseError
    from openprogram.operations.self_update.official import shell as shells
    from openprogram.operations.self_update.official.channel import Unreachable
    from openprogram.operations.self_update.official.replay import ABORTED, ACTIVATED, UP_TO_DATE, WAITING_FOR_RUNTIME
    from openprogram.operations.self_update.official.repository import current_platform

    # Whether the App that runs this can swap in a new App shell itself; the
    # App takes this answer instead of deciding again (update-service.js).
    swap = shells.running_app(current_platform()) is not None

    def say(ok: bool, reason: str, detail: str, **extra: Any) -> int:
        if quiet and ok:
            return 0
        if screen is not None:
            screen.tell(ok, detail)
            return 0 if ok else 1
        print(json.dumps({"ok": ok, "reason": reason, "outcome": reason, "detail": detail, "shell_swap": swap,
                          **extra}) if as_json else detail)
        return 0 if ok else 1

    def held() -> Optional[dict]:
        try:
            record = official_update.held_update()
        except Exception:  # noqa: BLE001 - an unreadable store just means none is reported.
            return None
        return official_update.describe_held(record) if record is not None else None

    def emit_progress(phase: str, downloaded: int = 0, total: int = 0) -> None:
        sys.stderr.write(
            "OPENPROGRAM_PROGRESS "
            + json.dumps({"phase": phase, "downloaded": int(downloaded), "total": int(total)}, separators=(",", ":"))
            + "\n"
        )
        sys.stderr.flush()

    def new_version_installs_itself(reason: str) -> Optional[int]:
        """The last route of a plain run; ``None`` where the App has its own or there is nothing newer."""
        if rescue or prepare or apply_held or os.environ.get("OPENPROGRAM_DESKTOP_MANAGED_UPDATES") == "1":
            return None
        from openprogram.operations.self_update.official import rescue as route

        try:
            layout = fetch._runtime_layout(None)
            found = fetch.discover(layout=layout, transport=transport)
            if found.published is None or found.done is not None or official_update._busy(official_update.SelfUpdateStore()):
                return None
            if not as_json:
                print(tr(f"The installed updater could not do it ({reason}). {found.target} now installs itself.",
                         f"已安装的更新程序无法完成更新（{reason}）。现在由 {found.target} 自行安装。"))
            return route.run_new_code(layout, found.published, found.transport, as_json=as_json, directory=directory)
        except Exception as exc:  # noqa: BLE001 - the first failure is the one to report.
            logging.getLogger(__name__).warning("the new version could not be started: %s", exc)
            return None

    progress_cb = emit_progress if as_json else screen.phase if screen is not None else None
    shown = screen if screen is not None else contextlib.nullcontext()
    about: dict = {}
    transport = None
    try:
        transport = fetch.from_directory(Path(directory).expanduser()) if directory else None
        if check_only or dry_run:
            status = {**fetch.check(transport=transport), "shell_swap": swap}
            prepared = held()
            if prepared is not None:
                status["prepared"] = prepared
            return _print_store_status(status, as_json=as_json, dry_run=dry_run)
        elif prepare:
            with shown:
                result, about = official_update.prepare_update(
                    say=None if as_json or quiet or screen else print, on_progress=progress_cb, transport=transport, rescue=rescue,
                )
                if screen is not None:
                    screen.finish(result.outcome != ABORTED)
        else:
            with shown:
                result, about = official_update.apply_update(
                    say=None if as_json or screen else print, on_progress=progress_cb, transport=transport,
                    apply_held=apply_held,
                )
                if screen is not None:
                    screen.finish(result.outcome != ABORTED)
    except Unreachable as exc:
        return say(False, "release-refused", said(exc), prepared=False, applied=False)
    except Exception as exc:  # noqa: BLE001 - whatever stopped the installed updater, the new version may not have it.
        refused = isinstance(exc, ReleaseError)
        if not refused:
            logging.getLogger(__name__).exception("the update stopped")
        detail = said(exc) if refused else tr(f"The update stopped: {type(exc).__name__}: {exc}",
                                              f"更新已停止：{type(exc).__name__}: {exc}")
        code = None if check_only or dry_run else new_version_installs_itself(detail)
        return code if code is not None else say(False, "release-refused", detail, prepared=False, applied=False)
    message = read(vars(result), "message")
    if result.outcome == ABORTED:
        code = new_version_installs_itself(message)
        if code is not None:
            return code
    if prepare:
        ok = result.outcome in (official_update.PREPARED, UP_TO_DATE, WAITING_FOR_RUNTIME)
        return say(ok, result.outcome, message, prepared=result.outcome == official_update.PREPARED,
                   applied=False, **about, result=result.to_dict())
    # ``applied``: this installation now runs the newest code it may take. False
    # while an update waits for its platform's runtime, which is no failure (``ok``),
    # and while it waits for Restart to update to swap in the new App it needs (``prepared``).
    staged = result.outcome == official_update.PREPARED
    return say(result.outcome in (ACTIVATED, UP_TO_DATE, WAITING_FOR_RUNTIME) or staged, result.outcome,
               message, applied=result.outcome in (ACTIVATED, UP_TO_DATE), prepared=staged, **about,
               result=result.to_dict())
