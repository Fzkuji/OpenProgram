"""Point the published site's download links at the newest release's files.

    python -m scripts.docs_site.resolve_downloads release.json _publish

``release.json`` is GitHub's answer for the newest release. Pages in the
repository link to ``latest.html?<name without version>`` so that none names a
release; in the assembled site each of those links becomes the file's own URL,
and one click downloads it without asking the GitHub API, which allows an
address 60 requests an hour. A link whose file the release lacks stays as it
is: latest.html then looks for it when it is opened. The same files are written
beside each latest.html as ``newest-release.json``, in the form of GitHub's
answer, for the READMEs' visitors whose address has used up its requests.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
import re
import sys

RELEASE_FILES = "https://github.com/Fzkuji/OpenProgram/releases/download/"
_ASSET = re.compile(r"(OpenProgram)-\d+\.\d+\.\d+(-[\w-]+?)(-unsigned)?(\.[A-Za-z]+)")
# Relative in the landing page, below the documentation's mount path in built pages.
_LINK = re.compile(r'href="[^"?]*latest\.html\?([\w.-]+)"')


def newest_files(release: dict) -> dict[str, str]:
    """Each App file's URL under its name without version; a signed file wins."""
    signed: dict[str, str] = {}
    unsigned: dict[str, str] = {}
    for asset in release["assets"]:
        name = _ASSET.fullmatch(asset["name"])
        url = asset["browser_download_url"]
        if name and url.startswith(RELEASE_FILES):
            (unsigned if name[3] else signed)[f"{name[1]}{name[2]}{name[4]}"] = url
    return unsigned | signed


def link_files(page: str, files: dict[str, str]) -> str:
    """``page`` with every newest-download link that ``files`` can answer."""
    def direct(link: re.Match[str]) -> str:
        url = files.get(link[1])
        return f'href="{html.escape(url)}"' if url else link[0]

    return _LINK.sub(direct, page)


def write_newest_release(site: Path, files: dict[str, str]) -> None:
    """The list latest.js reads when the GitHub API does not answer."""
    assets = [{"name": url.rsplit("/", 1)[1], "browser_download_url": url} for url in files.values()]
    for page in site.rglob("latest.html"):
        page.with_name("newest-release.json").write_text(json.dumps({"assets": assets}), encoding="utf-8")


def main(release_json: str, site: str) -> None:
    release = json.loads(Path(release_json).read_text(encoding="utf-8"))
    files = newest_files(release)
    write_newest_release(Path(site), files)
    changed = 0
    for path in sorted(Path(site).rglob("*.html")):
        page = path.read_text(encoding="utf-8")
        linked = link_files(page, files)
        if linked != page:
            path.write_text(linked, encoding="utf-8")
            changed += 1
    print(f"{release['tag_name']}: download links of {changed} pages open its files")
    if not changed:
        raise SystemExit("no page got a direct download link")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: python -m scripts.docs_site.resolve_downloads release.json SITE_DIR")
    main(*sys.argv[1:])
