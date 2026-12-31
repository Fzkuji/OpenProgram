"""The commands of Live Control, one per line, and how their coordinates map to the screen."""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from typing import Any, Literal

CoordinateSpace = Literal["pixels", "norm1000"]

MUTATING = frozenset({
    "move",
    "click",
    "double",
    "drag",
    "scroll",
    "type",
    "press",
    "hold",
    "release",
    "open",
    "page",
})
# What ``mac_apps`` does to a whole application.
APP_ACTIONS = ("restart", "force_restart", "dock_menu", "dock_select", "quit", "force_quit")
_PAGE_REF = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,40}$")

_BUTTONS = frozenset({"left", "right", "middle"})
_MODIFIERS = frozenset({
    "cmd", "command", "super", "win", "windows", "meta",
    "ctrl", "control",
    "opt", "option", "alt",
    "shift",
})
_KEY_ALIASES = {
    "command": "cmd",
    "super": "cmd",
    "win": "cmd",
    "windows": "cmd",
    "meta": "cmd",
    "control": "ctrl",
    "option": "opt",
    "alt": "opt",
    "enter": "return",
    "esc": "escape",
    "del": "delete",
    "pgup": "page_up",
    "pgdn": "page_down",
    "pageup": "page_up",
    "pagedown": "page_down",
}
_COUNT_RE = re.compile(r"^x([1-9]\d*)$", re.I)
_FENCE_RE = re.compile(r"^```")
_ELEMENT_REF_RE = re.compile(r"^(#[0-9]+|[Tt][1-9][0-9]*)$")


def parse_element_ref(token: str) -> str | None:
    """Parse an element reference token (``#12`` or ``T1``) into its canonical form, else ``None``."""
    raw = str(token or "").strip()
    if not _ELEMENT_REF_RE.match(raw):
        return None
    if raw[0] in ("t", "T"):
        return "T" + raw[1:]
    return raw


@dataclass(frozen=True)
class Command:
    """A validated command parsed from one line."""

    verb: str
    args: dict[str, Any] = field(default_factory=dict)
    raw: str = ""


@dataclass(frozen=True)
class Rejected:
    """A line that could not be parsed into a valid command."""

    line: str
    reason: str


def _num(token: str, *, integer: bool = False) -> int | float:
    value = float(token)
    if integer:
        return int(round(value))
    return int(value) if value.is_integer() else value


def _normalize_key(part: str) -> str:
    key = part.strip().lower()
    if not key:
        raise ValueError("empty key name")
    return _KEY_ALIASES.get(key, key)


def _split_chord(token: str) -> list[str]:
    parts = [_normalize_key(p) for p in token.split("+")]
    if not parts or any(not p for p in parts):
        raise ValueError(f"invalid key chord {token!r}")
    return parts


def _decode_escapes(text: str) -> str:
    return (
        text.replace("\\\\", "\x00")
        .replace("\\n", "\n")
        .replace("\\t", "\t")
        .replace("\\r", "\r")
        .replace("\x00", "\\")
    )


def _parse_tokens(raw: str) -> list[str]:
    lex = shlex.shlex(raw, posix=True)
    lex.whitespace_split = True
    lex.commenters = ""
    return list(lex)


_OVERLAY_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,40}$")
_OVERLAY_KINDS = frozenset({"text", "card", "circle", "box", "arrow", "pin"})
_OVERLAY_COLOR_RE = re.compile(
    r"^(#[0-9a-fA-F]{3,8}|rgba?\([0-9.,%\s]+\)|hsla?\([0-9.,%\s]+\)|[a-zA-Z]{3,24})$"
)


def _overlay_id(token: str) -> str:
    raw = str(token or "").strip()
    if not _OVERLAY_ID_RE.match(raw):
        raise ValueError(f"invalid overlay id {token!r}")
    return raw


def _overlay_color(token: str) -> str:
    raw = str(token or "").strip()
    if not _OVERLAY_COLOR_RE.match(raw):
        raise ValueError(f"invalid color {token!r}")
    return raw


_QUOTED = "\x01"  # stands before a word that began with a quote


def _parse_overlay_kv(tokens: list[str]) -> tuple[dict[str, Any], list[str]]:
    """Split trailing ``key=value`` options from positional text. A text in quotes is no option: "x=3"."""
    opts: dict[str, Any] = {}
    positional: list[str] = []
    for tok in tokens:
        quoted, tok = tok.startswith(_QUOTED), tok.replace(_QUOTED, "")
        if "=" in tok and not quoted:
            key, val = tok.split("=", 1)
            k = key.strip().lower()
            v = val.strip()
            if k in ("size", "fontsize", "font_size"):
                opts["fontSize"] = max(12, min(600, int(round(float(v)))))
                continue
            if k == "scale":
                opts["scale"] = max(0.1, min(10.0, float(v)))
                continue
            if k in ("x", "y", "w", "h", "width", "height", "r", "radius", "x2", "y2"):
                canon = {"width": "w", "height": "h", "radius": "r"}.get(k, k)
                if canon in ("x", "y") and v.lower() == "center":
                    opts["center"] = True
                else:
                    opts[canon] = _num(v)
                continue
            if k == "color":
                opts["color"] = _overlay_color(v)
                continue
            if k in ("bg", "background"):
                opts["bg"] = v.lower() if v.lower() in ("none", "transparent", "glass") else _overlay_color(v)
                continue
            if k == "opacity":
                opts["opacity"] = max(0.05, min(1.0, float(v)))
                continue
            if k == "weight":
                opts["weight"] = max(300, min(900, int(round(float(v)))))
                continue
            if k == "title":
                opts["title"] = _decode_escapes(v)[:120]
                continue
            if k in ("text", "label"):
                opts[k] = _decode_escapes(v)[:1200]
                continue
            if k == "pos" and v.lower() == "center":
                opts["center"] = True
                continue
        positional.append(tok)
    return opts, positional


def _parse_overlay(rest: list[str], stripped: str) -> Command | Rejected:
    if not rest:
        return Rejected(stripped, "overlay requires subcommand (text|card|circle|box|arrow|update|remove|clear)")
    sub = rest[0].lower()
    args = rest[1:]

    if sub == "clear":
        if args:
            return Rejected(stripped, "overlay clear takes no arguments")
        return Command("overlay", {"op": "clear"}, stripped)

    if sub in ("remove", "delete", "hide"):
        if len(args) != 1:
            return Rejected(stripped, f"overlay {sub} requires ID")
        return Command("overlay", {"op": "remove", "id": _overlay_id(args[0])}, stripped)

    if sub == "update":
        if len(args) < 2:
            return Rejected(stripped, "overlay update requires ID and at least one property")
        oid = _overlay_id(args[0])
        opts, pos = _parse_overlay_kv(args[1:])
        if pos:
            if len(pos) == 1 and pos[0].lower() == "center":
                opts["center"] = True
            elif len(pos) == 1 and "text" not in opts:
                opts["text"] = _decode_escapes(pos[0])[:1200]
            else:
                return Rejected(stripped, "overlay update accepts key=value options and optional quoted text")
        if not opts:
            return Rejected(stripped, "overlay update requires at least one key=value property")
        return Command("overlay", {"op": "update", "id": oid, **opts}, stripped)

    if sub not in _OVERLAY_KINDS:
        return Rejected(stripped, f"unknown overlay subcommand {sub!r}")
    if len(args) < 2:
        return Rejected(stripped, f"overlay {sub} requires ID and geometry")

    oid = _overlay_id(args[0])
    opts, pos = _parse_overlay_kv(args[1:])

    if sub == "text":
        # overlay text ID center "Hello" [size=160 color=#fff]
        # overlay text ID X Y "Hello" [size=160 color=#fff]
        if pos and pos[0].lower() == "center":
            if len(pos) < 2 and "text" not in opts:
                return Rejected(stripped, 'overlay text ID center "text" requires text')
            txt = _decode_escapes(pos[1])[:1200] if len(pos) >= 2 else str(opts.pop("text", ""))
            return Command("overlay", {"op": "upsert", "kind": "text", "id": oid, "center": True, "text": txt, **opts}, stripped)
        if len(pos) >= 3:
            txt = _decode_escapes(pos[2])[:1200]
            return Command(
                "overlay",
                {"op": "upsert", "kind": "text", "id": oid, "x": _num(pos[0]), "y": _num(pos[1]), "text": txt, **opts},
                stripped,
            )
        if len(pos) == 1 and (opts.get("center") or ("x" in opts and "y" in opts)):
            return Command(
                "overlay",
                {"op": "upsert", "kind": "text", "id": oid, "text": _decode_escapes(pos[0])[:1200], **opts},
                stripped,
            )
        return Rejected(stripped, 'overlay text requires ID (X Y | center) "text" [size=N] [color=C]')

    if sub == "card":
        # overlay card ID center W H "body" [title="..."]
        # overlay card ID X Y W H "body" [title="..."]
        if pos and pos[0].lower() == "center" and len(pos) >= 4:
            return Command(
                "overlay",
                {
                    "op": "upsert",
                    "kind": "card",
                    "id": oid,
                    "center": True,
                    "w": max(80, _num(pos[1])),
                    "h": max(48, _num(pos[2])),
                    "text": _decode_escapes(pos[3])[:1200],
                    **opts,
                },
                stripped,
            )
        if len(pos) >= 5:
            return Command(
                "overlay",
                {
                    "op": "upsert",
                    "kind": "card",
                    "id": oid,
                    "x": _num(pos[0]),
                    "y": _num(pos[1]),
                    "w": max(80, _num(pos[2])),
                    "h": max(48, _num(pos[3])),
                    "text": _decode_escapes(pos[4])[:1200],
                    **opts,
                },
                stripped,
            )
        return Rejected(stripped, 'overlay card requires ID (X Y | center) W H "text" [title="..."]')

    if sub == "circle":
        # overlay circle ID #REF ["label"] | overlay circle ID X Y R ["label"]
        if pos and (ref := parse_element_ref(pos[0])):
            label = _decode_escapes(pos[1])[:160] if len(pos) >= 2 else str(opts.pop("label", ""))
            return Command("overlay", {"op": "upsert", "kind": "circle", "id": oid, "ref": ref, "label": label, **opts}, stripped)
        if len(pos) >= 3:
            r = max(8, _num(pos[2]))
            label = _decode_escapes(pos[3])[:160] if len(pos) >= 4 else str(opts.pop("label", ""))
            return Command(
                "overlay",
                {"op": "upsert", "kind": "circle", "id": oid, "x": _num(pos[0]), "y": _num(pos[1]), "r": r, "label": label, **opts},
                stripped,
            )
        return Rejected(stripped, 'overlay circle requires ID X Y R ["label"] or ID #REF ["label"]')

    if sub == "box":
        # overlay box ID #REF ["label"] | overlay box ID X Y W H ["label"]
        if pos and (ref := parse_element_ref(pos[0])):
            label = _decode_escapes(pos[1])[:160] if len(pos) >= 2 else str(opts.pop("label", ""))
            return Command("overlay", {"op": "upsert", "kind": "box", "id": oid, "ref": ref, "label": label, **opts}, stripped)
        if len(pos) >= 4:
            label = _decode_escapes(pos[4])[:160] if len(pos) >= 5 else str(opts.pop("label", ""))
            return Command(
                "overlay",
                {
                    "op": "upsert",
                    "kind": "box",
                    "id": oid,
                    "x": _num(pos[0]),
                    "y": _num(pos[1]),
                    "w": max(4, _num(pos[2])),
                    "h": max(4, _num(pos[3])),
                    "label": label,
                    **opts,
                },
                stripped,
            )
        return Rejected(stripped, 'overlay box requires ID X Y W H ["label"] or ID #REF ["label"]')

    if sub == "arrow":
        # overlay arrow ID X1 Y1 X2 Y2 ["label"]
        if len(pos) >= 4:
            label = _decode_escapes(pos[4])[:160] if len(pos) >= 5 else str(opts.pop("label", ""))
            return Command(
                "overlay",
                {
                    "op": "upsert",
                    "kind": "arrow",
                    "id": oid,
                    "x": _num(pos[0]),
                    "y": _num(pos[1]),
                    "x2": _num(pos[2]),
                    "y2": _num(pos[3]),
                    "label": label,
                    **opts,
                },
                stripped,
            )
        return Rejected(stripped, 'overlay arrow requires ID X1 Y1 X2 Y2 ["label"]')

    # pin
    if pos and (ref := parse_element_ref(pos[0])):
        label = _decode_escapes(pos[1])[:160] if len(pos) >= 2 else str(opts.pop("label", ""))
        return Command("overlay", {"op": "upsert", "kind": "pin", "id": oid, "ref": ref, "label": label, **opts}, stripped)
    if len(pos) >= 2:
        label = _decode_escapes(pos[2])[:160] if len(pos) >= 3 else str(opts.pop("label", ""))
        return Command("overlay", {"op": "upsert", "kind": "pin", "id": oid, "x": _num(pos[0]), "y": _num(pos[1]), "label": label, **opts}, stripped)
    return Rejected(stripped, 'overlay pin requires ID X Y ["label"] or ID #REF ["label"]')


def parse_line(line: str) -> Command | Rejected | None:
    """Parse one line into a ``Command``, ``Rejected``, or ``None`` if blank/comment."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or _FENCE_RE.match(stripped):
        return None
    try:
        tokens = _parse_tokens(stripped)
    except ValueError as exc:
        return Rejected(stripped, f"syntax error: {exc}")
    if not tokens:
        return None
    verb = tokens[0].lower()
    rest = tokens[1:]

    try:
        if verb == "move":
            if len(rest) != 2:
                return Rejected(stripped, "move requires X Y")
            return Command(verb, {"x": _num(rest[0]), "y": _num(rest[1])}, stripped)

        if verb == "double":
            if len(rest) == 1 and (ref := parse_element_ref(rest[0])):
                return Command("double", {"ref": ref}, stripped)
            if len(rest) != 2:
                return Rejected(stripped, "double requires X Y or #ID")
            return Command("double", {"x": _num(rest[0]), "y": _num(rest[1])}, stripped)

        if verb == "click":
            if rest and (ref := parse_element_ref(rest[0])):
                if len(rest) > 3:
                    return Rejected(stripped, "click #ID accepts optional [left|right|middle] [xN]")
                button = "left"
                count = 1
                for extra in rest[1:]:
                    low = extra.lower()
                    if low in _BUTTONS:
                        button = low
                    elif (m := _COUNT_RE.match(low)):
                        count = min(5, int(m.group(1)))
                    else:
                        return Rejected(stripped, f"unexpected click option {extra!r}")
                return Command("click", {"ref": ref, "button": button, "count": count}, stripped)
            if len(rest) < 2 or len(rest) > 4:
                return Rejected(stripped, "click requires X Y [left|right|middle] [xN]")
            x, y = _num(rest[0]), _num(rest[1])
            button = "left"
            count = 1
            for extra in rest[2:]:
                low = extra.lower()
                if low in _BUTTONS:
                    button = low
                elif (m := _COUNT_RE.match(low)):
                    count = min(5, int(m.group(1)))
                else:
                    return Rejected(stripped, f"unexpected click option {extra!r}")
            return Command("click", {"x": x, "y": y, "button": button, "count": count}, stripped)

        if verb == "drag":
            if len(rest) != 4:
                return Rejected(stripped, "drag requires X1 Y1 X2 Y2")
            return Command(
                "drag",
                {"x1": _num(rest[0]), "y1": _num(rest[1]), "x2": _num(rest[2]), "y2": _num(rest[3])},
                stripped,
            )

        if verb == "scroll":
            if len(rest) == 3 and (ref := parse_element_ref(rest[0])):
                return Command(
                    "scroll",
                    {"ref": ref, "dx": _num(rest[1]), "dy": _num(rest[2])},
                    stripped,
                )
            if len(rest) != 4:
                return Rejected(stripped, "scroll requires X Y DX DY or #ID DX DY")
            return Command(
                "scroll",
                {"x": _num(rest[0]), "y": _num(rest[1]), "dx": _num(rest[2]), "dy": _num(rest[3])},
                stripped,
            )

        if verb == "type":
            if len(rest) != 1:
                return Rejected(stripped, 'type requires one quoted "text" argument')
            return Command("type", {"text": _decode_escapes(rest[0])}, stripped)

        if verb == "press":
            if len(rest) != 1:
                return Rejected(stripped, "press requires KEY[+KEY]")
            return Command("press", {"keys": _split_chord(rest[0])}, stripped)

        if verb == "hold":
            if not rest or len(rest) > 2:
                return Rejected(stripped, "hold requires KEY or mouse [button]")
            target = _normalize_key(rest[0])
            if target == "mouse":
                button = rest[1].lower() if len(rest) == 2 else "left"
                if button not in _BUTTONS:
                    return Rejected(stripped, f"invalid mouse button {button!r}")
                return Command("hold", {"key": "mouse", "button": button}, stripped)
            if len(rest) != 1 or target not in _MODIFIERS:
                return Rejected(stripped, f"hold only supports modifier keys or mouse, got {rest[0]!r}")
            return Command("hold", {"key": target}, stripped)

        if verb == "release":
            if not rest or len(rest) > 2:
                return Rejected(stripped, "release requires KEY, mouse, or all")
            target = _normalize_key(rest[0])
            if target == "mouse" and len(rest) == 2:
                button = rest[1].lower()
                if button not in _BUTTONS:
                    return Rejected(stripped, f"invalid mouse button {button!r}")
                return Command("release", {"key": "mouse", "button": button}, stripped)
            if len(rest) != 1:
                return Rejected(stripped, "unexpected arguments for release")
            return Command("release", {"key": target}, stripped)

        if verb == "wait":
            if len(rest) != 1:
                return Rejected(stripped, "wait requires MS")
            ms = max(0, min(10_000, int(_num(rest[0], integer=True))))
            return Command("wait", {"ms": ms}, stripped)

        if verb == "annotate":
            if len(rest) == 2 and (ref := parse_element_ref(rest[0])):
                return Command(
                    "annotate",
                    {"ref": ref, "label": rest[1]},
                    stripped,
                )
            if len(rest) == 3:
                return Command(
                    "annotate",
                    {"x": _num(rest[0]), "y": _num(rest[1]), "w": 0, "h": 0, "label": rest[2]},
                    stripped,
                )
            if len(rest) == 5:
                return Command(
                    "annotate",
                    {
                        "x": _num(rest[0]),
                        "y": _num(rest[1]),
                        "w": max(0, _num(rest[2])),
                        "h": max(0, _num(rest[3])),
                        "label": rest[4],
                    },
                    stripped,
                )
            return Rejected(stripped, 'annotate requires X Y [W H] "label" or #ID "label"')

        if verb == "overlay":
            words = _parse_tokens(re.sub(r"""(?<!\S)(["'])""", rf"\1{_QUOTED}", stripped))[1:]
            return _parse_overlay([word.replace(_QUOTED, "") for word in words[:2]] + words[2:], stripped)

        if verb in ("open", "show"):
            if len(rest) != 1 or not (app := rest[0].strip()):
                return Rejected(stripped, f'{verb} requires one quoted "App name" argument')
            if verb == "open":
                return Command("open", {"app": app}, stripped)
            if not app.isprintable() or "/" in app or app.casefold().startswith("pid:"):
                return Rejected(stripped, "expected one application name or bundle identifier")
            return Command("open", {"app": app, "foreground": True}, stripped)

        if verb in APP_ACTIONS:
            if len(rest) != (2 if verb == "dock_select" else 1):
                return Rejected(stripped, f'{verb} requires one quoted "App name" argument')
            return Command(verb, dict(zip(("app", "item"), rest)), stripped)

        if verb == "page":
            return _parse_page(rest, stripped)

        return Rejected(stripped, f"unknown command {verb!r}")
    except ValueError as exc:
        return Rejected(stripped, f"invalid argument: {exc}")


def _parse_page(rest: list[str], stripped: str) -> Command | Rejected:
    """``page ...``: a step in OpenProgram's own browser (``pages.py``)."""
    op, args = (rest[0].lower() if rest else ""), rest[1:]
    found: dict[str, Any] | None = None
    if op in ("tabs", "more", "back", "forward", "reload"):
        found = {} if not args else None
    elif op in ("open", "go"):
        found = {"url": args[0]} if len(args) == 1 else None
    elif op == "read":
        found = {} if not args else {"tab": args[0]} if len(args) == 1 else None
    elif op == "close":
        found = {"tab": args[0]} if len(args) == 1 else None
    elif op == "find":
        found = {"text": args[0]} if len(args) == 1 else None
    elif op == "click":
        found = {"element": args[0]} if len(args) == 1 and _PAGE_REF.match(args[0]) else None
    elif op == "type":
        submit = len(args) == 3 and args[2].lower() == "submit"
        found = {"element": args[0], "text": _decode_escapes(args[1]), "submit": submit} if (
            (len(args) == 2 or submit) and _PAGE_REF.match(args[0])) else None
    elif op == "press":
        found = {"keys": _split_chord(args[0])} if len(args) == 1 else None
    elif op == "scroll":
        found = {"direction": args[0].lower()} if (
            len(args) == 1 and args[0].lower() in ("up", "down", "left", "right")) else None
    if found is None:
        return Rejected(stripped, 'page requires tabs | open "URL" | go "URL" | read [TAB] | more | find "text" | click REF | '
                                  'type REF "text" [submit] | press KEY | scroll up|down | back | forward | reload | '
                                  'close TAB')
    return Command("page", {"op": op, **found}, stripped)


def to_frame_pixels(
    x: float,
    y: float,
    width: int,
    height: int,
    space: CoordinateSpace = "pixels",
) -> tuple[float, float]:
    """Convert model coordinates (pixels or 0..1000 norm1000) into frame pixels."""
    if space == "norm1000":
        return (x / 1000.0) * max(1, width), (y / 1000.0) * max(1, height)
    return float(x), float(y)
