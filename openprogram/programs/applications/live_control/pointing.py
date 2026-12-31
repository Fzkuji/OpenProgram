"""Resolve a spoken pointer command on one picture and describe the evidence after dispatch."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
import shlex

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import ocr
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.pictures import Grid, Picture

from .commands import (Command, CoordinateSpace, Rejected, _decode_escapes, _parse_tokens, parse_element_ref, parse_line,
                       to_frame_pixels)
from .elements import ElementEntry, ElementTracker
from .frames import Frame


def _entries(frame: Frame, elements: ElementTracker | None) -> tuple[ElementEntry, ...]:
    snap = elements.snapshot if elements else None
    if not snap or snap.frame_seq != frame.seq or (frame.window and snap.window.key != frame.window.key):
        return ()
    return snap.entries


def _read(frame: Frame) -> list[ocr.TextBox]:
    try:
        return ocr.recognize(frame.jpeg, frame.width, frame.height)
    except Exception:
        return []


@dataclass(frozen=True)
class Named:
    """A pointer line that gives a target by its visible label or a description. ``terms`` are (ref, text)."""

    line: str
    verb: str
    options: str
    terms: tuple[tuple[str | None, str], ...]


def words(line: str) -> list[str]:
    """The words and quoted texts of a line; none where its quotes do not match."""
    try:
        return [_decode_escapes(word) for word in _parse_tokens(line)]
    except ValueError:
        return []


def parse_input(line: str) -> Command | Named | Rejected | None:
    # The shared pixel parser removes quotes. Keep literal names such as "#1" distinct from numbered controls.
    verb, *rest = line.split() or [""]
    verb = verb.lower()
    if verb not in ("click", "double", "drag") or not (
            '"' in line or "'" in line or verb == "drag" and any(map(parse_element_ref, rest))):
        return parse_line(line)
    bad = Rejected(line, f"{verb} takes a quoted label or description, #ID, or X Y"
                         + (" for each end, both of the same kind" if verb == "drag" else ""))
    try:
        args = shlex.split(line, posix=False)[1:]
    except ValueError:
        return bad
    count = 2 if verb == "drag" else 1
    terms: list[tuple[str | None, str]] = []
    for raw in args[:count]:
        ref = parse_element_ref(raw)
        if not ref and not (len(raw) > 2 and raw[0] in ('"', "'") and raw[-1] == raw[0] and raw[1:-1].strip()):
            return bad
        terms.append((ref, ref or raw[1:-1].strip()))
    options = " ".join(args[count:])
    if len(terms) != count or isinstance(parse_line(f"{verb} {' 0' * 2 * count} {options}"), Rejected):
        return bad
    return Named(line, verb, options, tuple(terms))


Point = tuple[float, float] | str


def target_command(verb: str, options: str, points: list[Point | None], frame: Frame,
                   space: CoordinateSpace) -> Command | Rejected:
    parts = [verb]
    for point in points:
        if point is None:
            return Rejected(verb, "Target missing.")
        if isinstance(point, str):
            parts.append(point)
            continue
        x, y = point
        if space == "norm1000":
            x, y = 1000 * x / frame.width, 1000 * y / frame.height
        parts.extend((str(x), str(y)))
    return parse_line(" ".join([*parts, options]).strip())


def local_targets(named: Named, frame: Frame, elements: ElementTracker | None) -> list[Point | None] | Rejected:
    """Use a current element first, and read missing labels only once. None marks a text that was not found."""
    entries = _entries(frame, elements)
    boxes = None
    points: list[Point | None] = []
    for ref, label in named.terms:
        name = label.casefold()
        hits = [(e.pixel_center, e.ref) for e in entries if (e.ref == ref if ref else e.label.casefold() == name)]
        if not hits and not ref:
            if boxes is None:
                boxes = _read(frame)
            hits = [(box.center, "") for box in boxes if box.text.strip().casefold() == name]
        if not hits:
            if not ref:
                points.append(None)
                continue
            return Rejected(named.line, f"{label!r} not found in {frame.surface}. Locate it again in the new picture.")
        if len(hits) != 1:
            choices = ", ".join(f"{key} ({x},{y})".strip() for (x, y), key in hits[:8])
            return Rejected(named.line, f"Multiple matches for {label!r} in {frame.surface}: {choices}. Choose by ref or position.")
        (x, y), key = hits[0]
        if key and named.verb != "drag":
            # The executor verifies the live control at dispatch, including moves and role changes.
            points.append(key)
            continue
        if key and elements:
            live = elements.resolve_ref(key, frame)
            if not live.ok or not live.screen_point or not live.entry or live.entry.pixel_center != (x, y):
                return Rejected(named.line, "Drag target changed. Locate both ends in the new picture.")
            target = frame.to_screen_point(x, y)
            if any(abs(a - b) > 1 for a, b in zip(target, live.screen_point)):
                return Rejected(named.line, "Drag target moved. Locate both ends in the new picture.")
        points.append((x, y))
    return points


def input_pixels(cmd: Command, frame: Frame, space: CoordinateSpace) -> list[tuple[float, float]]:
    """Actual contacts in the picture used for dispatch, in gesture order."""
    if cmd.verb not in ("click", "double", "drag") or "ref" in cmd.args:
        return []
    return [to_frame_pixels(cmd.args["x" + suffix], cmd.args["y" + suffix], frame.width, frame.height, space)
            for suffix in (("1", "2") if cmd.verb == "drag" else ("",))]


def _patch_changed(a: Grid, b: Grid, point: tuple[float, float], radius: int = 6) -> bool:
    w, h, cols, rows, cells = a
    col, row = int(point[0] * cols / w), int(point[1] * rows / h)
    left, right = max(0, col - radius), min(cols, col + radius + 1)
    top, end = max(0, row - radius), min(rows, row + radius + 1)
    changed = sum(abs(cells[i] - b[4][i]) > 24 for r in range(top, end)
                  for i in range(r * cols + left, r * cols + right))
    return changed > (right - left) * (end - top) / 6


def _near(point: tuple[float, float], contacts: list[tuple[float, float]], reach: float) -> bool:
    """Whether ``point`` lies where an earlier line clicked, or along the way it dragged."""
    (ax, ay), (bx, by) = contacts[0], contacts[-1]
    length = (bx - ax) ** 2 + (by - ay) ** 2
    t = max(0.0, min(1.0, ((point[0] - ax) * (bx - ax) + (point[1] - ay) * (by - ay)) / length)) if length else 0.0
    return math.dist(point, (ax + t * (bx - ax), ay + t * (by - ay))) <= reach


def target_changed(before: Frame, after: Frame, cmd: Command, space: CoordinateSpace,
                   touched: Sequence[list[tuple[float, float]]] = ()) -> bool:
    """Recheck a small patch at each contact before dispatch. Ignore changes elsewhere, and what the lines before it
    (``touched``: the contacts of each) changed themselves."""
    if before.jpeg == after.jpeg:
        return False
    a, b = Picture(before.jpeg).grid, Picture(after.jpeg).grid
    if not a or not b or a[:4] != b[:4]:
        return True
    reach = 8 * a[0] / a[2]
    return any(_patch_changed(a, b, xy) for xy in input_pixels(cmd, before, space)
               if not any(_near(xy, contacts, reach) for contacts in touched))


def _below_menu(a: Grid, b: Grid, top: float) -> bool:
    width = a[2]
    start = int(a[3] * top / a[1]) * width
    for offset in range(start, len(a[4]), width):
        row, now = a[4][offset:offset + width], b[4][offset:offset + width]
        if row != now and any(abs(x - y) > 12 for x, y in zip(row, now)):
            return True
    return False


def _compare(before: Frame, after: Frame, points: list[tuple[float, float]], *, skip_top: float = 0) -> dict:
    """Report what changed near the actual input separately from the rest of the picture."""
    if before.jpeg == after.jpeg:
        return {"effect": "unchanged"}
    first, last = Picture(before.jpeg), Picture(after.jpeg)
    a, b = first.grid, last.grid
    if a is None or b is None or a[:4] != b[:4]:
        return {"effect": "unknown", "status": "Input dispatched. No comparable picture. Inspect before continuing."}
    if not first.differs(last) or (skip_top and not _below_menu(a, b, skip_top)):
        return {"effect": "unchanged"}
    info: dict = {"effect": "changed", "status": "Input dispatched. Picture changed. Check the new view against the goal."}
    if not points:
        return info
    near = [_patch_changed(a, b, point) for point in points]
    if len(points) == 2:
        # A dropped object can cover the edge of the destination but leave its center intact.
        # Bound the wider patches by the distance between contacts so the two cannot overlap.
        (x, y), (u, v) = points
        radius = min(32, int(max(abs(x - u) * a[2] / a[0], abs(y - v) * a[3] / a[1]) / 3))
        if radius > 6:
            near = [hit or _patch_changed(a, b, point, radius) for hit, point in zip(near, points)]
        if any(near):
            area = "both the start and drop point" if all(near) else ("the start only" if near[0] else "the drop point only")
            info["status"] = f"Drag dispatched. Visual change near {area}."
    info["changed_near_input"] = near
    if not any(near):
        info.update(effect="changed_elsewhere", status=(
            "Input dispatched. The picture changed away from the target. No clear change at the contact point. "
            "Check the intended result in the new view."))
    return info


def drag_evidence(info: dict, destination: str | None = None) -> dict:
    """A gesture can change the image without the receiving application accepting the drop."""
    observation = info.get("status") or "Drag dispatched."
    if info.get("effect") == "unchanged":
        observation = "Drag dispatched. Picture unchanged."
    hints = {
        "absent": "No item at the destination yet. For a requested file transfer look with read, "
                  "then act copy_into, or move_into if a move was requested, with the two refs.",
        "appeared": "An item with this name appeared. Check its contents before claiming success.",
        "already_present": "This name existed at the destination before this gesture. Check the item.",
    }
    return {**info, "verified": False, "dispatched": True,
            **({"destination_state": destination} if destination in hints else {}),
            "status": f"{observation} Drop unverified. {hints.get(destination, 'Inspect the destination.')}"}



def outcome(before: Frame | None, after: Frame | None, cmd: Command,
            elements: ElementTracker | None, space: CoordinateSpace, cursor: tuple[float, float] | None = None) -> dict:
    """A changed picture is evidence for the model to check, not proof of success."""
    if before and after and before.geometry != after.geometry:
        return {"effect": "view_changed", "status": f"Input dispatched. Now showing {after.surface}. Locate targets anew."}
    if not before or not after:
        return {"effect": "unknown", "status": "Input dispatched. No comparable picture. Look before continuing."}
    points = input_pixels(cmd, before, space)
    if not points and cursor is not None:
        # Native reference actions give the screen point, not frame pixels.
        x0, y0 = before.origin
        x1, y1 = before.to_screen_point(before.width, before.height)
        if x0 <= cursor[0] < x1 and y0 <= cursor[1] < y1:
            points = [((cursor[0] - x0) * before.width / (x1 - x0), (cursor[1] - y0) * before.height / (y1 - y0))]
    top = min(40 * before.scale, before.height * 0.04)
    skip = not before.window and bool(points) and all(y >= top for _, y in points)
    info = _compare(before, after, points, skip_top=top if skip else 0)
    if points:
        info["input_pixels"] = points
    if info["effect"] != "unchanged":
        return info
    info["status"] = "Input dispatched. Picture unchanged. Check the target in the latest view."
    if "ref" not in cmd.args:
        suffix = "2" if cmd.verb == "drag" else ""
        x, y = to_frame_pixels(cmd.args["x" + suffix], cmd.args["y" + suffix], after.width, after.height, space)
        targets = [(e.pixel_center, e.ref, e.label) for e in _entries(after, elements) if e.label]
        if not targets:
            targets = [(box.center, "", box.text) for box in _read(after)]
        targets.sort(key=lambda t: (t[0][0] - x) ** 2 + (t[0][1] - y) ** 2)
        if targets:
            info["nearby"] = [{"pixels": pos, "ref": ref, "label": text[:80]} for pos, ref, text in targets[:6]]
    return info


def window_outcome(before: Frame | None, after: Frame | None,
                   points: list[tuple[float, float]] | None = None) -> dict:
    """Background frames are of the window alone, including changes in its title bar."""
    if not before or not after:
        return {"effect": "unknown", "status": "Input dispatched. No new window picture. Check the window."}
    if before.geometry != after.geometry:
        return {"effect": "view_changed", "status": "Input dispatched. Window moved or changed. Locate targets anew."}
    info = _compare(before, after, points or [])
    if info["effect"] == "unchanged":
        info["status"] = "Window unchanged. Check the controls before any further action."
    return info
