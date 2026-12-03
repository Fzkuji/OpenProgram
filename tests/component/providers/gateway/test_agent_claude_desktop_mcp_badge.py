"""Claude Desktop given OpenProgram's MCP servers as its profile's
managedMcpServers, and the isolated copy's launcher icon badged, after
yetone/magpie's ``internal/library/desktop_managed_test.go`` and
``internal/desktopiso/desktopiso_test.go``."""
from __future__ import annotations

import json
import plistlib
import struct
import sys
import zlib

import pytest

from .test_agent_claude_desktop import _json, _off, _on, _tree, _write, home  # noqa: F401 - fixture

KEY = "managedMcpServers"


def _servers(entries: dict) -> None:
    """OpenProgram's MCP page set up with ``entries`` (mcp_servers.json's shape)."""
    from openprogram.extensions.mcp.config import parse_entry, save_configs
    save_configs([parse_entry(name, entry) for name, entry in entries.items()])


LINEAR = {"type": "http", "url": "https://mcp.linear.app/mcp", "headers": {"X-Tenant": "acme"},
          "auth": {"kind": "oauth", "client_name": "OpenProgram"}}
INTERNAL = {"type": "http", "url": "https://mcp.example.com/mcp", "auth": {"kind": "bearer", "token": "abc"}}


def _edit_prof(paths, change) -> None:
    doc = _json(paths.prof)
    change(doc)
    paths.prof.write_text(json.dumps(doc, indent=2))


# managedMcpServers (desktop_managed_test.go)

def test_remote_servers_go_to_the_profile_and_come_out_again(home) -> None:
    from openprogram.models.gateway.agents import engine
    home.dir.mkdir(parents=True)
    before = _tree(home)
    _servers({
        "linear": LINEAR, "internal": INTERNAL,
        "drawio": {"type": "local", "command": ["npx", "-y", "@drawio/mcp"], "env": {"TOKEN": "x"}},
        "off": {"type": "http", "url": "https://off.example/mcp", "enabled": False},
        "plain": {"type": "http", "url": "http://mcp.example.com/mcp"},
        "here": {"type": "sse", "url": "http://localhost:9000/sse"},
    })
    row = _on()
    assert _json(home.prof)[KEY] == [
        {"name": "linear", "transport": "http", "url": "https://mcp.linear.app/mcp", "headers": {"X-Tenant": "acme"}},
        {"name": "internal", "transport": "http", "url": "https://mcp.example.com/mcp",
         "headers": {"Authorization": "Bearer abc"}},
        {"name": "here", "transport": "sse", "url": "http://localhost:9000/sse"},
    ]
    assert not row["config"]["drift"] and engine.owned("claude_desktop")
    _off()
    assert _tree(home) == before


def test_the_users_own_entries_stay_and_openprograms_follow_its_servers(home) -> None:
    from openprogram.models.gateway.agents import engine
    home.dir.mkdir(parents=True)
    _servers({"linear": LINEAR, "internal": INTERNAL})
    _on()

    def desktop_edits(doc) -> None:
        doc[KEY].insert(0, {"name": "mine", "transport": "http", "url": "https://mine.example/mcp"})
        doc[KEY][1]["toolPolicy"] = {"create_issue": "ask"}
    _edit_prof(home, desktop_edits)
    assert not engine.status("claude_desktop")["config"]["drift"]
    engine.sync("claude_desktop")
    names = [entry["name"] for entry in _json(home.prof)[KEY]]
    assert names == ["mine", "linear", "internal"]
    assert _json(home.prof)[KEY][1]["toolPolicy"] == {"create_issue": "ask"}  # Desktop's own field kept

    # a server changed or taken out in OpenProgram: its entry follows, in its place
    _servers({"linear": {**LINEAR, "url": "https://mcp.linear.app/v2"}})
    engine.sync("claude_desktop")
    listed = _json(home.prof)[KEY]
    assert [entry["name"] for entry in listed] == ["mine", "linear"]
    assert listed[1]["url"] == "https://mcp.linear.app/v2" and listed[1]["toolPolicy"] == {"create_issue": "ask"}

    # off: OpenProgram's go, the user's own come back with the profile on the next connect
    _off()
    assert not home.prof.exists()
    _servers({})
    _on()
    assert _json(home.prof)[KEY] == [{"name": "mine", "transport": "http", "url": "https://mine.example/mcp"}]
    _servers({"internal": INTERNAL})
    engine.sync("claude_desktop")
    assert [entry["name"] for entry in _json(home.prof)[KEY]] == ["mine", "internal"]
    _servers({})
    engine.sync("claude_desktop")
    assert [entry["name"] for entry in _json(home.prof)[KEY]] == ["mine"]


def test_a_server_the_user_has_by_that_name_is_not_given(home) -> None:
    from openprogram.models.gateway.agents import engine
    home.dir.mkdir(parents=True)
    _on()
    own = {"name": "linear", "transport": "http", "url": "https://their.linear/mcp"}
    _edit_prof(home, lambda doc: doc.__setitem__(KEY, [own]))
    _servers({"linear": LINEAR, "internal": INTERNAL})
    engine.sync("claude_desktop")
    listed = _json(home.prof)[KEY]
    assert listed[0] == own and [entry["name"] for entry in listed] == ["linear", "internal"]
    _off()
    _on()
    listed = _json(home.prof)[KEY]
    assert listed[0] == own and [entry["name"] for entry in listed] == ["linear", "internal"]
    _off()
    _servers({})
    _on()
    assert _json(home.prof)[KEY] == [own]  # the user's, never taken out


def test_a_list_desktop_keeps_as_a_json_string_is_read(home) -> None:
    from openprogram.models.gateway.agents import engine
    home.dir.mkdir(parents=True)
    _on()
    mine = {"name": "mine", "transport": "sse", "url": "https://mine.example/sse"}
    _edit_prof(home, lambda doc: doc.__setitem__(KEY, json.dumps([mine])))
    _servers({"internal": INTERNAL})
    engine.sync("claude_desktop")
    assert [entry["name"] for entry in _json(home.prof)[KEY]] == ["mine", "internal"]
    # one Desktop can't read is left as it is
    _edit_prof(home, lambda doc: doc.__setitem__(KEY, {"not": "a list"}))
    engine.sync("claude_desktop")
    assert _json(home.prof)[KEY] == {"not": "a list"}


def test_the_keeper_writes_a_change_to_openprograms_servers(home) -> None:
    from openprogram.models.gateway.agents import claude_desktop as cd
    home.dir.mkdir(parents=True)
    _on()
    assert KEY not in _json(home.prof)
    cd._keep()  # nothing changed: nothing written
    assert KEY not in _json(home.prof)
    _servers({"internal": INTERNAL})
    cd._keep()
    assert [entry["name"] for entry in _json(home.prof)[KEY]] == ["internal"]
    _servers({})
    cd._keep()
    assert KEY not in _json(home.prof)
    _off()
    _servers({"internal": INTERNAL})
    cd._keep()  # off the gateway: nothing
    assert not home.prof.exists()


def test_an_applied_profile_of_the_users_gets_no_servers(home) -> None:
    from openprogram.models.gateway.agents import engine
    home.dir.mkdir(parents=True)
    _on()
    theirs = home.library / "theirs.json"
    _write(theirs, json.dumps({"inferenceProvider": "gateway",
                               "inferenceGatewayBaseUrl": "http://127.0.0.1:18100/gateway/anthropic"}))
    meta = _json(home.meta)
    meta["entries"].append({"id": "theirs", "name": "Imported"})
    meta["appliedId"] = "theirs"
    _write(home.meta, json.dumps(meta))
    _servers({"internal": INTERNAL})
    engine.sync("claude_desktop")
    assert KEY not in _json(home.prof) and KEY not in _json(theirs)


def test_urls_desktop_takes() -> None:
    from openprogram.models.gateway.agents.desktop_managed import url_ok
    assert url_ok("https://x.example/mcp") and url_ok("http://127.0.0.1:9/mcp")
    assert url_ok("http://localhost/mcp") and url_ok("http://[::1]:8/mcp")
    assert not url_ok("http://x.example/mcp") and not url_ok("ftp://x") and not url_ok("https://")
    assert not url_ok(None) and not url_ok("not a url")


# The launcher's badge (desktopiso_test.go)

def _filtered(kind: int, line: bytes, prev: bytes, bpp: int) -> bytes:
    """``line`` as PNG filter ``kind`` writes it (the inverse of reading)."""
    out = bytearray(len(line))
    for i, x in enumerate(line):
        a = line[i - bpp] if i >= bpp else 0
        b = prev[i]
        c = prev[i - bpp] if i >= bpp else 0
        if kind == 0:
            pred = 0
        elif kind == 1:
            pred = a
        elif kind == 2:
            pred = b
        elif kind == 3:
            pred = (a + b) >> 1
        else:
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            pred = a if pa <= pb and pa <= pc else b if pb <= pc else c
        out[i] = (x - pred) & 0xFF
    return bytes(out)


def _png(width: int, height: int, samples: bytes, color: int, depth: int = 8, extra: bytes = b"") -> bytes:
    """A PNG of raw ``samples``, its rows filtered by each filter in turn."""
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    bpp = channels * depth // 8
    stride = width * bpp
    raw, prev = b"", bytes(stride)
    for y in range(height):
        line = samples[y * stride:(y + 1) * stride]
        raw += bytes([y % 5]) + _filtered(y % 5, line, prev, bpp)
        prev = line
    header = struct.pack(">IIBBBBB", width, height, depth, color, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + extra + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


def _rgba(width: int, height: int) -> bytes:
    return bytes((x * 7 + y * 13 + c * 51) & 0xFF for y in range(height) for x in range(width) for c in range(4))


def test_pngs_of_each_kind_and_filter_are_read() -> None:
    from openprogram.models.gateway.agents.desktop_badge import decode_png, encode_png
    w, h = 7, 10
    rgba = _rgba(w, h)
    assert bytes(decode_png(_png(w, h, rgba, 6)).pixels) == rgba
    rgb = bytes(v for i, v in enumerate(rgba) if i % 4 != 3)
    want = bytes(v if i % 4 != 3 else 255 for i, v in enumerate(rgba))
    assert bytes(decode_png(_png(w, h, rgb, 2)).pixels) == want
    grey = bytes(rgba[i] for i in range(0, len(rgba), 4))
    assert bytes(decode_png(_png(w, h, grey, 0)).pixels) == b"".join(bytes([g, g, g, 255]) for g in grey)
    ga = b"".join(bytes([rgba[i], rgba[i + 3]]) for i in range(0, len(rgba), 4))
    assert bytes(decode_png(_png(w, h, ga, 4)).pixels) == \
        b"".join(bytes([rgba[i]] * 3 + [rgba[i + 3]]) for i in range(0, len(rgba), 4))
    wide = b"".join(bytes([v, 0x5A]) for v in rgba)  # 16 bits: the high byte read
    assert bytes(decode_png(_png(w, h, wide, 6, depth=16)).pixels) == rgba
    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    palette = chunk(b"PLTE", bytes([255, 0, 0, 0, 255, 0])) + chunk(b"tRNS", bytes([128]))
    indexed = bytes((x + y) % 2 for y in range(h) for x in range(w))
    picture = decode_png(_png(w, h, indexed, 3, extra=palette))
    assert bytes(picture.pixels[:8]) == bytes([255, 0, 0, 128, 0, 255, 0, 255])
    # written and read back alike
    assert bytes(decode_png(encode_png(decode_png(_png(w, h, rgba, 6)))).pixels) == rgba
    for bad in (b"", b"\x89PNG\r\n\x1a\n", _png(w, h, rgba, 6)[:40]):
        with pytest.raises(ValueError):
            decode_png(bad)


def _solid(size: int, rgba: tuple[int, int, int, int]) -> bytes:
    from openprogram.models.gateway.agents.desktop_badge import Picture, encode_png
    return encode_png(Picture(size, size, bytearray(bytes(rgba) * size * size)))


def test_the_badge_sits_on_the_artworks_bottom_right() -> None:
    from openprogram.models.gateway.agents import desktop_badge as badge
    size = 128
    icns = badge.build_icns([("ic04", b"ARGB...."), ("ic07", _solid(size, (200, 100, 50, 255))),
                             ("ic05", _solid(16, (0, 0, 0, 255)))])
    made = badge.icon(icns, scale=lambda png, to: None)
    entries = badge.chunks(made)
    assert [kind for kind, _ in entries] == [b"ic07"]  # nothing scaled: the one size
    picture = badge.decode_png(entries[0][1])
    d, right = size * 38 // 100, size * 91 // 100
    left = right - d

    def at(x: int, y: int) -> tuple[int, ...]:
        i = (y * size + x) * 4
        return tuple(picture.pixels[i:i + 4])
    assert at(10, 10) == (200, 100, 50, 255) and at(left + 1, left + 1) == (200, 100, 50, 255)
    assert at(right + 2, right + 2) == (200, 100, 50, 255)
    # the disc's middle: the mark's violet disc; near its rim the tile's indigo
    r, g, b, a = at(left + d // 2, left + d // 2)
    assert a == 255 and (r, g, b) == badge.DISCS[1][2]
    r, g, b, a = at(left + d // 2, left + 4)
    assert a == 255 and b > r and b > g and b < 0xE0


def test_icon_sizes_scaled_and_a_small_base_scaled_up() -> None:
    from openprogram.models.gateway.agents import desktop_badge as badge
    asked = []

    def scale(png: bytes, size: int) -> bytes:
        asked.append(size)
        return _solid(size, (1, 2, 3, 255))
    icns = badge.build_icns([("ic07", _solid(128, (9, 9, 9, 255)))])
    made = badge.icon(icns, scale=scale)
    assert asked == [1024, 512, 256, 128]
    assert [(kind, badge.png_size(data)) for kind, data in badge.chunks(made)] == [
        (b"ic10", (1024, 1024)), (b"ic09", (512, 512)), (b"ic08", (256, 256)), (b"ic07", (128, 128))]
    with pytest.raises(ValueError):
        badge.icon(b"icns\x00\x00\x00\x08")
    with pytest.raises(ValueError):
        badge.icon(b"not an icns")


def test_the_launcher_gets_claudes_icon_badged(home, tmp_path, monkeypatch) -> None:
    from openprogram.models.gateway.agents import claude_desktop as cd
    from openprogram.models.gateway.agents import desktop_badge as badge
    monkeypatch.setattr(cd, "_register", lambda bundle: None)
    monkeypatch.setattr(badge, "_sips", lambda png, size: None)
    claude = tmp_path / "Claude.app"
    (claude / "Contents" / "Resources").mkdir(parents=True)
    (claude / "Contents" / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleExecutable": "Claude", "CFBundleIconFile": "electron", "CFBundleShortVersionString": "4.4"}))
    plain = badge.build_icns([("ic08", _solid(256, (200, 100, 50, 255)))])
    (claude / "Contents" / "Resources" / "electron.icns").write_bytes(plain)
    launcher = cd.add_launcher(claude, tmp_path / "folder")
    made = (launcher / "Contents" / "Resources" / f"{cd.LAUNCHER_EXE}.icns").read_bytes()
    assert made != plain and [kind for kind, _ in badge.chunks(made)] == [b"ic08"]
    # one this can't read: Claude's own, as it is
    (claude / "Contents" / "Resources" / "electron.icns").write_bytes(b"icns-unreadable")
    launcher = cd.add_launcher(claude, tmp_path / "folder")
    assert (launcher / "Contents" / "Resources" / f"{cd.LAUNCHER_EXE}.icns").read_bytes() == b"icns-unreadable"


@pytest.mark.skipif(sys.platform != "darwin", reason="sips is macOS's")
def test_sips_scales_the_badged_icon() -> None:
    from openprogram.models.gateway.agents import desktop_badge as badge
    made = badge._sips(_solid(256, (10, 20, 30, 255)), 128)
    assert made is not None and badge.png_size(made) == (128, 128)
    assert bytes(badge.decode_png(made).pixels[:4]) == bytes([10, 20, 30, 255])
