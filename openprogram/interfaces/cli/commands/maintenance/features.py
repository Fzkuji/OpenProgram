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


def _amount(used: int) -> str:
    for unit, size in (("GB", 1 << 30), ("MB", 1 << 20), ("KB", 1 << 10)):
        if used >= size:
            return f"{used / size:.1f} {unit}" if used < 10 * size else f"{used // size} {unit}"
    return f"{used} B"


def _state(row: dict[str, Any]) -> str:
    if row.get("outdated"):
        return "an earlier version's · `openprogram features update` downloads it again"
    if row["state"] == "installed":
        return "installed" + (f" · {_amount(row['used'])}" if row.get("used") is not None else "")
    if row["unavailable"]:
        return f"not available: {row['unavailable']}"
    if row["state"] == "installing":
        done = row.get("progress")
        return ("updating" if row.get("updating") else "downloading") + (
            f" {round(done * 100)}%" if done is not None else "")
    if row.get("covered"):
        # Something already on this computer does the job; a download is still possible.
        return f"not needed · {row['detail']}" + (f" · download {row['size']}" if row["size"] else "")
    words = "failed: " + row["error"] if row["state"] == "failed" else "not installed"
    if row["size"]:
        words += f" · download {row['size']}"
    if row["detail"]:
        words += f" · {row['detail']}"
    return words


def cmd_features_list(as_json: bool = False) -> int:
    from openprogram.interfaces.server import optional_features as features
    report = features.report(wait_for_sizes=True)
    if as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    width = max((len(row["id"]) for row in report["features"]), default=0)
    for number, group in enumerate(report.get("groups") or []):
        print(("\n" if number else "") + group["label"])
        for row in report["features"]:
            if row.get("group") == group["id"]:
                print(f"  {row['id']:<{width}}  {row['label']}: {_state(row)}")
                if row.get("warning"):
                    print(f"  {'':<{width}}  {row['warning']}")
    if report["browsers"]:
        print("\nYour browsers")
        for browser in report["browsers"]:
            ready = "ready" if browser["ready"] else "extension not installed"
            if browser["engine"] == "chromium" and browser["ready"]:
                ready = "extension installed"
            print(f"  {browser['label']}: {ready}")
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
        print("  every feature is this version's")
        return 0
    failed = 0
    for identifier in outdated:
        shown = [-1]
        try:
            features.download_now(identifier, _progress(shown, f"updating {identifier}"), update=True)
        except KeyboardInterrupt:
            print("\n  stopped", file=sys.stderr)
            return 130
        except Exception as exc:  # noqa: BLE001 - the reason is the whole answer
            print(("\n" if shown[0] >= 0 else "") + f"[error] {identifier}: {exc}", file=sys.stderr)
            failed += 1
            continue
        print(("\n" if shown[0] >= 0 else "") + f"  {identifier}: updated")
    return 1 if failed else 0


def cmd_features_install(identifier: str) -> int:
    from openprogram.interfaces.server import optional_features as features
    shown = [-1]
    progress = _progress(shown, "downloading")

    try:
        downloaded = features.download_now(identifier, progress)
    except features.UnknownFeature:
        print(f"[error] no feature is called {identifier!r}; `openprogram features list` names them",
              file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n  stopped", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - the reason is the whole answer
        print(f"\n[error] {exc}" if shown[0] >= 0 else f"[error] {exc}", file=sys.stderr)
        return 1
    if shown[0] >= 0:
        print()
    print(f"  {identifier}: {'installed' if downloaded else 'already installed'}")
    # What still keeps it from working, such as Chromium's system libraries on Linux.
    warning = next((row.get("warning") for row in features.report()["features"] if row["id"] == identifier), "")
    if warning:
        print(f"  {warning}")
    return 0


def cmd_features_uninstall(identifier: str) -> int:
    from openprogram.interfaces.server import optional_features as features
    try:
        features.uninstall(identifier)
    except features.UnknownFeature:
        print(f"[error] no feature is called {identifier!r}; `openprogram features list` names them",
              file=sys.stderr)
        return 2
    except features.NotRemovable as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1
    print(f"  {identifier}: uninstalled")
    return 0
