"""Leave out of the App's bundled docs what no bundled page shows.

``docs/_site`` is built for the public site, which also serves the landing
page and the README from it: the product tour videos and their posters, the
README's screenshots (together about 60 MB in 1.7.1). Pages in the App never
show them, so a release copies the site and then removes, here:

* ``reference/design/``: engineering records (about 66 MB); the App sends a
  reader who follows a link to one to the public site.
* every image or video that no remaining page, stylesheet, script or search
  index names.

A medium a page does name stays, whatever its size. Standard library only: the
staging scripts run it with whichever Python they have.

    python3 scripts/release/prune-bundled-docs.py <staged docs folder>
"""
from __future__ import annotations

from pathlib import Path
import shutil
import sys

MEDIA = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg", ".mp4", ".webm", ".ico"}
TEXT = {".html", ".css", ".js", ".json", ".md", ".svg", ".xml", ".txt", ".webmanifest"}


def prune(root: Path) -> tuple[int, int]:
    """Remove the design pages and unreferenced media; answer (files removed, bytes removed)."""
    removed = freed = 0
    design = root / "reference" / "design"
    if design.is_dir():
        for path in design.rglob("*"):
            if path.is_file():
                removed += 1
                freed += path.stat().st_size
        shutil.rmtree(design)
    media = [path for path in root.rglob("*") if path.is_file() and path.suffix.lower() in MEDIA]
    # One pass over the text: a medium is kept when any file names it, by its
    # file name, which is how pages, stylesheets and the search index refer to it.
    named = set()
    names = {path.name for path in media}
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in TEXT:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        named.update(name for name in names if name in text and name != path.name)
    for path in media:
        if path.name in named:
            continue
        removed += 1
        freed += path.stat().st_size
        path.unlink()
    return removed, freed


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not (Path(argv[1]) / "index.html").is_file():
        print("usage: prune-bundled-docs.py <staged docs folder with index.html>", file=sys.stderr)
        return 2
    removed, freed = prune(Path(argv[1]))
    print(f"left {removed} files ({freed / 1e6:.0f} MB) out of the bundled docs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
