#!/usr/bin/env python3
"""Refuse a release whose Python lacks more than one security release.

product-runtime.json pins the exact CPython that every App carries. A minor
version in its security phase gets releases with fixes only, some months
apart, and nothing reminds anyone of them: 3.12.10 shipped until 3.12.16 was
out. python.org's folder of releases is the list; ``--versions`` reads a
stored copy of it.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import time
import urllib.request

PRODUCT = Path(__file__).resolve().parent / "product-runtime.json"
RELEASES = "https://www.python.org/ftp/python/"
MAY_LACK = 1


def published(listing: str, minor: str) -> list[int]:
    """The patch numbers of ``minor`` (``3.12``) named in python.org's folder listing, in order."""
    return sorted({int(patch) for patch in re.findall(rf'(?<![\d.]){re.escape(minor)}\.(\d+)/', listing)})


def problem(pin: str, listing: str) -> str | None:
    minor, _, patch = pin.rpartition(".")
    missing = [found for found in published(listing, minor) if found > int(patch)]
    if not published(listing, minor):
        return f"python.org's list names no release of Python {minor}"
    if len(missing) <= MAY_LACK:
        return None
    return (f"product-runtime.json pins Python {pin}, which lacks {len(missing)} releases "
            f"({minor}.{missing[0]} to {minor}.{missing[-1]}); move the pin, and uv's when it does not know that version")


def _fetch() -> str:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(RELEASES, timeout=30) as reply:
                return reply.read().decode("utf-8", "replace")
        except OSError:
            if attempt == 2:
                raise
            time.sleep(5)
    raise AssertionError


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--versions", type=Path, help="a stored copy of the list instead of python.org's")
    parser.add_argument("--pin", help="this version instead of the one in product-runtime.json")
    options = parser.parse_args(arguments)
    pin = options.pin or json.loads(PRODUCT.read_text(encoding="utf-8"))["python"]
    listing = options.versions.read_text(encoding="utf-8") if options.versions else _fetch()
    found = problem(pin, listing)
    print(found or f"Python {pin} lacks at most {MAY_LACK} release", file=sys.stderr if found else sys.stdout)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
