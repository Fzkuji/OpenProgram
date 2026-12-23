"""The release, the installers and the updaters agree on names and formats.

Each side is owned by different code in different languages, so nothing else
notices when one of them renames a file.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import textwrap

import pytest

from openprogram.operations.self_update.github_release import github
from openprogram.operations.self_update.official import signing

ROOT = Path(__file__).resolve().parents[4]
UPDATE_SERVICE = ROOT / "apps/desktop/main/self-update/update-service.js"
VERSION = "9.8.7"

# node platform, node arch, options, then the names in the order they are tried.
DESKTOP_NAMES = [
    ("darwin", "arm64", {}, ["mac-arm64.dmg", "mac-arm64-unsigned.dmg"]),
    ("darwin", "x64", {}, ["mac-x64.dmg", "mac-x64-unsigned.dmg"]),
    ("win32", "x64", {}, ["win-x64.exe"]),
    ("win32", "x64", {"windowsSignedOnly": False}, ["win-x64.exe", "win-x64-unsigned.exe"]),
    ("win32", "arm64", {"windowsSignedOnly": False}, ["win-arm64.exe", "win-arm64-unsigned.exe"]),
    ("linux", "x64", {"linuxFormat": "appimage"}, ["linux-x86_64.AppImage"]),
    ("linux", "arm64", {"linuxFormat": "appimage"}, ["linux-arm64.AppImage"]),
    ("linux", "x64", {"linuxFormat": "deb"}, ["linux-amd64.deb"]),
    ("linux", "arm64", {"linuxFormat": "deb"}, ["linux-arm64.deb"]),
]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _node(script: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    completed = subprocess.run([node, "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr
    return completed.stdout


def _release_matrix():
    spec = importlib.util.spec_from_file_location("release_matrix_seams", ROOT / "scripts/release/release-matrix.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _builder_name(os_name: str, node_arch: str, extension: str) -> str:
    """What electron-builder's artifactName and arch rules give for this target."""
    pattern = json.loads(_read("apps/desktop/package.json"))["build"]["artifactName"]
    arch = node_arch
    if node_arch == "x64" and extension == "AppImage":
        arch = "x86_64"
    if node_arch == "x64" and extension == "deb":
        arch = "amd64"
    return (pattern.replace("${productName}", "OpenProgram").replace("${version}", VERSION)
            .replace("${os}", os_name).replace("${arch}", arch).replace("${ext}", extension))


def _latest_link(fixed: str, release_files: list[str]) -> str:
    """Where docs/_static_root/latest.js sends ``latest.html?<fixed>``."""
    release = {"assets": [
        {"name": name, "browser_download_url":
            f"https://github.com/Fzkuji/OpenProgram/releases/download/v{VERSION}/{name}"}
        for name in release_files
    ]}
    script = (
        f"globalThis.location = {{search: {json.dumps('?' + fixed)}, hash: '',"
        " replace: (url) => console.log(url)};"
        f"globalThis.fetch = async () => ({{ok: true, json: async () => ({json.dumps(release)})}});"
        f"eval(require('fs').readFileSync({json.dumps(str(ROOT / 'docs/_static_root/latest.js'))}, 'utf8'));"
    )
    return _node(script).strip()


def _updater_names(platform: str, arch: str, options: dict) -> list[str]:
    script = (
        f"const s = require({json.dumps(str(UPDATE_SERVICE))});"
        f"console.log(JSON.stringify(s.desktopAssetNames({json.dumps(VERSION)}, {json.dumps(platform)}, "
        f"{json.dumps(arch)}, {json.dumps(options)})));"
    )
    return json.loads(_node(script))


@pytest.mark.parametrize(("platform", "arch", "options", "suffixes"), DESKTOP_NAMES)
def test_app_updater_looks_for_the_files_the_release_builds(platform, arch, options, suffixes, tmp_path):
    expected = [f"OpenProgram-{VERSION}-{suffix}" for suffix in suffixes]
    assert _updater_names(platform, arch, options) == expected

    os_name = {"darwin": "mac", "win32": "win", "linux": "linux"}[platform]
    built = _builder_name(os_name, arch, expected[0].rsplit(".", 1)[1])
    assert built == expected[0]

    # Each is uploaded once; the docs site's newest-download link finds it under
    # one fixed name, signed or not.
    fixed = f"OpenProgram-{os_name}-{re.sub(r'.*-(?:mac|win|linux)-', '', expected[0]).replace('-unsigned', '')}"
    assert json.dumps(fixed) in _read("docs/_static_root/latest.js")
    for name in expected:
        assert _latest_link(fixed, [f"OpenProgram-{VERSION}-runtime-linux-x86_64.tar.gz", name]) == (
            f"https://github.com/Fzkuji/OpenProgram/releases/download/v{VERSION}/{name}"
        )


def test_newest_download_link_opens_the_release_page_when_it_cannot_find_the_file():
    page = "https://github.com/Fzkuji/OpenProgram/releases/latest"
    dmg = f"OpenProgram-{VERSION}-mac-arm64.dmg"
    # A name that is not ours, and a release without that file.
    assert _latest_link("OpenProgram-mac-arm64.zip", [f"OpenProgram-{VERSION}-mac-arm64.zip"]) == page
    assert _latest_link("OpenProgram-mac-x64.dmg", [dmg]) == page
    # No answer from the API.
    script = (
        "globalThis.location = {search: '?OpenProgram-mac-arm64.dmg', hash: '', replace: (url) => console.log(url)};"
        "globalThis.fetch = async () => ({ok: false, status: 403});"
        f"eval(require('fs').readFileSync({json.dumps(str(ROOT / 'docs/_static_root/latest.js'))}, 'utf8'));"
    )
    assert _node(script).strip() == page
    # A download URL on another host is never followed.
    script = script.replace(
        "({ok: false, status: 403})",
        "({ok: true, json: async () => ({assets: [{name: " + json.dumps(dmg)
        + ", browser_download_url: 'https://example.com/" + dmg + "'}]})})",
    )
    assert _node(script).strip() == page


def test_unsigned_names_come_from_the_release_steps():
    workflow = _read(".github/workflows/release.yml")
    assert 'Rename-Item -LiteralPath $_.FullName -NewName ($_.BaseName + "-unsigned.exe")' in workflow
    assert "name = f'OpenProgram-{version}-mac-{options.arch}-unsigned'" in _read("scripts/release/ci-sign-macos.py")
    assert "name = f'OpenProgram-{version}-mac-{args.arch}'" in _read("scripts/release/sign-macos-release.py")
    assert "--arch ${{ matrix.builder_arch }}" in workflow


@pytest.mark.parametrize(
    ("path", "spellings"),
    [
        ("scripts/release/install-release.sh", [
            "OpenProgram-${OPENPROGRAM_VERSION}-runtime-${platform}-${arch}.tar.gz",
            "OpenProgram-${OPENPROGRAM_VERSION}-seed-${platform}-${arch}.tar.gz",
        ]),
        ("scripts/release/install-release.ps1", [
            "OpenProgram-$Version-runtime-windows-$Arch.zip",
            "OpenProgram-$Version-seed-windows-$Arch.tar.gz",
        ]),
        ("docs/_static_root/install.sh", [
            "OpenProgram-$version-runtime-$platform-$arch.tar.gz",
            "OpenProgram-$version-seed-$platform-$arch.tar.gz",
        ]),
        ("docs/_static_root/install.ps1", [
            "OpenProgram-$Version-runtime-windows-$Arch.zip",
            "OpenProgram-$Version-seed-windows-$Arch.tar.gz",
        ]),
        ("scripts/release/archive-product-runtime.ps1", ["OpenProgram-$Version-runtime-$Platform-$Arch.zip"]),
        (".github/workflows/release.yml", [
            'name="OpenProgram-${RELEASE_TAG#v}-seed-${{ matrix.platform }}-${{ matrix.arch }}.tar.gz"',
        ]),
        ("openprogram/interfaces/cli/commands/updates/upgrade.py", [
            'f"OpenProgram-{version}-runtime-{platform_name}-{arch}{suffix}"',
        ]),
    ],
)
def test_command_line_asset_names_are_spelled_the_same_everywhere(path, spellings):
    source = _read(path)
    for spelling in spellings:
        assert spelling in source


def test_both_updaters_trust_the_same_release_keys():
    match = re.search(r"const RELEASE_PUBLIC_KEYS = \[(.*?)\];", UPDATE_SERVICE.read_text(encoding="utf-8"), re.S)
    assert match is not None
    in_app = re.findall(r'"([0-9a-f]{64})"', match.group(1))
    assert in_app == list(signing.RELEASE_PUBLIC_KEYS)


def test_installers_accept_the_fixed_hosts_the_fetcher_accepts():
    fixed = github._RELEASE_HOSTS - {"raw.githubusercontent.com"}
    shell = _read("scripts/release/install-release.sh")
    windows = _read("scripts/release/install-release.ps1")
    for host in fixed:
        assert f"https://{host}/*" in shell
        assert f'"{host}"' in windows


def test_app_accepts_an_update_source_signed_by_the_release_tool(tmp_path):
    tool = [sys.executable, str(ROOT / "scripts/release/publish-updates.py")]
    private_key = tmp_path / "update-key.pem"
    public_key = subprocess.run([*tool, "generate-key", str(private_key)],
                                capture_output=True, text=True, check=True).stdout.strip()
    source = tmp_path / "update-source.json"
    source.write_text(json.dumps({"schema": 1, "repository": "New/Home", "hosts": ["files.example.org"]}))
    subprocess.run([*tool, "sign-file", str(source), "--signing-key", str(private_key)], check=True)
    signature = tmp_path / "update-source.json.sig"

    signing.verify_signature(source.read_bytes(), signature.read_text(encoding="ascii"), [public_key])
    script = textwrap.dedent(f"""
        const fs = require("node:fs");
        const service = require({json.dumps(str(UPDATE_SERVICE))});
        const files = {{
          "update-source.json": fs.readFileSync({json.dumps(str(source))}),
          "update-source.json.sig": fs.readFileSync({json.dumps(str(signature))}),
        }};
        const fetchFile = async (url) => new Response(files[url.split("/").at(-1)]);
        service.readUpdateSource(fetchFile, [{json.dumps(public_key)}]).then((found) => {{
          console.log(JSON.stringify(found && {{ repository: found.repository, webRoot: found.webRoot }}));
        }});
    """)
    assert json.loads(_node(script)) == {"repository": "New/Home", "webRoot": "https://files.example.org"}


def test_command_line_launchers_put_the_bundled_git_first():
    shell = _read("scripts/release/install-release.sh")
    assert 'export PATH="$runtime_root/current/git/bin:$PATH"' in shell
    assert 'export GIT_EXEC_PATH="$runtime_root/current/git/libexec/git-core"' in shell
    assert 'export GIT_TEMPLATE_DIR="$runtime_root/current/git/share/git-core/templates"' in shell
    assert 'set `"PATH=$CmdGit;%PATH%`"' in _read("scripts/release/install-release.ps1")


def test_deb_declares_what_the_bundled_git_links_against():
    depends = json.loads(_read("apps/desktop/package.json"))["build"]["deb"]["depends"]
    assert "libcurl4 | libcurl4t64" in depends
    assert "zlib1g" in depends


def test_command_prompt_installer_is_served_from_the_site_root():
    assert "mv _publish/docs/install.cmd _publish/install.cmd" in _read(".github/workflows/docs-pages.yml")


def test_the_download_page_names_the_file_it_started():
    """A download leaves the browser on latest.html, which must stop saying it is looking."""
    dmg = f"OpenProgram-{VERSION}-mac-arm64.dmg"
    url = f"https://github.com/Fzkuji/OpenProgram/releases/download/v{VERSION}/{dmg}"
    release = {"assets": [{"name": dmg, "browser_download_url": url}]}
    script = textwrap.dedent(f"""
        const root = {{dataset: {{}}, lang: 'en'}};
        const links = [{{href: ''}}, {{href: ''}}];
        globalThis.document = {{documentElement: root, querySelectorAll: () => links}};
        Object.defineProperty(globalThis, 'navigator', {{value: {{language: 'zh-CN'}}, configurable: true}});
        globalThis.location = {{search: '?OpenProgram-mac-arm64.dmg', hash: '', replace: (opened) =>
          console.log(JSON.stringify({{opened, started: 'started' in root.dataset, lang: root.lang, links: links.map((a) => a.href)}}))}};
        globalThis.fetch = async () => ({{ok: true, json: async () => ({json.dumps(release)})}});
        eval(require('fs').readFileSync({json.dumps(str(ROOT / "docs/_static_root/latest.js"))}, 'utf8'));
    """)
    assert json.loads(_node(script)) == {"opened": url, "started": True, "lang": "zh", "links": [url, url]}
    page = _read("docs/_static_root/latest.html")
    assert page.count("<a data-file ") == page.count('class="started"') == page.count('class="finding"') == 2


def test_the_download_page_uses_the_published_list_when_github_refuses(tmp_path):
    """README links open latest.html, and visitors behind one address share 60 API requests an hour."""
    from scripts.docs_site import resolve_downloads

    base = f"https://github.com/Fzkuji/OpenProgram/releases/download/v{VERSION}/OpenProgram-{VERSION}-"
    files = resolve_downloads.newest_files({"assets": [
        {"name": f"OpenProgram-{VERSION}-{suffix}", "browser_download_url": base + suffix}
        for suffix in ("mac-arm64.dmg", "win-x64-unsigned.exe")
    ]})
    (tmp_path / "docs").mkdir()
    for folder in (tmp_path, tmp_path / "docs"):
        (folder / "latest.html").write_text("", encoding="utf-8")
    resolve_downloads.write_newest_release(tmp_path, files)
    published = (tmp_path / "newest-release.json").read_text(encoding="utf-8")
    assert (tmp_path / "docs/newest-release.json").read_text(encoding="utf-8") == published

    def opened(fixed: str) -> str:
        return _node(
            f"globalThis.location = {{search: '?{fixed}', hash: '', replace: (url) => console.log(url)}};"
            "globalThis.fetch = async (url) => url === 'newest-release.json'"
            f" ? {{ok: true, json: async () => ({published})}} : {{ok: false, status: 403}};"
            f"eval(require('fs').readFileSync({json.dumps(str(ROOT / 'docs/_static_root/latest.js'))}, 'utf8'));"
        ).strip()

    assert opened("OpenProgram-mac-arm64.dmg") == base + "mac-arm64.dmg"
    assert opened("OpenProgram-win-x64.exe") == base + "win-x64-unsigned.exe"
    assert opened("OpenProgram-linux-amd64.deb") == "https://github.com/Fzkuji/OpenProgram/releases/latest"


def test_publishing_links_downloads_to_the_newest_release_files(tmp_path):
    from scripts.docs_site import resolve_downloads

    base = f"https://github.com/Fzkuji/OpenProgram/releases/download/v{VERSION}/OpenProgram-{VERSION}-"
    suffixes = [
        "mac-arm64-unsigned.dmg", "mac-arm64.dmg", "mac-arm64.zip", "mac-x64-unsigned.dmg", "win-x64-unsigned.exe",
        "linux-x86_64.AppImage", "runtime-linux-x86_64.tar.gz",
    ]
    assets = [{"name": (base + suffix).rsplit("/", 1)[1], "browser_download_url": base + suffix} for suffix in suffixes]
    assets.append({"name": f"OpenProgram-{VERSION}-linux-amd64.deb", "browser_download_url": "https://example.com/a.deb"})
    assets.append({"name": "release-manifest.json", "browser_download_url": base + "release-manifest.json"})
    release = tmp_path / "release.json"
    release.write_text(json.dumps({"tag_name": f"v{VERSION}", "assets": assets}), encoding="utf-8")

    site = tmp_path / "site"
    (site / "docs/install").mkdir(parents=True)
    (site / "index.html").write_text(_read("website/index.html"), encoding="utf-8")
    # The build writes the page's ../latest.html links below the mount path.
    built = _read("docs/install/download.html").replace('href="../', 'href="/docs/')
    (site / "docs/install/download.html").write_text(built, encoding="utf-8")
    resolve_downloads.main(str(release), str(site))

    for page in ("index.html", "docs/install/download.html"):
        links = re.findall(r'href="([^"]+)"', (site / page).read_text(encoding="utf-8"))
        for suffix in ("mac-arm64.dmg", "mac-x64-unsigned.dmg", "win-x64-unsigned.exe", "linux-x86_64.AppImage"):
            assert base + suffix in links, f"{page}: {suffix}"
        # Not in the release, or on another host: looked for when it is opened.
        left = {link.rsplit("?", 1)[1] for link in links if "latest.html?" in link}
        assert left == {"OpenProgram-linux-amd64.deb", "OpenProgram-linux-arm64.deb", "OpenProgram-linux-arm64.AppImage"}, page

    with pytest.raises(SystemExit, match="no page"):
        resolve_downloads.main(str(release), str(site))
    workflow = _read(".github/workflows/docs-pages.yml")
    assert workflow.index("Assemble the site") < workflow.index("scripts.docs_site.resolve_downloads") < workflow.index("Upload the site")


def test_the_landing_page_recommends_a_build_its_menu_links():
    page = _read("website/index.html")
    builds = re.findall(r'^    "([\w-]+)":\{label:', page, re.M)
    assert len(builds) == 5
    for build in builds:
        assert re.search(rf'class="dl-item"[^>]* href="latest\.html\?[^"]+" data-build="{build}"', page), build


def test_the_docs_site_opens_the_download_page_as_a_page():
    """latest.html has no article: swapped into the reader's page, it would leave the link without effect."""
    source = _read("scripts/docs_site/assets/site.js")
    function = source[source.index("  function isInternalPage(href)"):source.index("  function fetchPage(pathname)")]
    script = (
        "globalThis.location = {href: 'https://openprogram.io/docs/install/install.html', origin: 'https://openprogram.io'};"
        f"const BASE = '/docs/';{function}"
        "console.log(JSON.stringify(['/docs/latest.html?OpenProgram-mac-arm64.dmg', '/docs/install/download.html'].map(isInternalPage)));"
    )
    assert json.loads(_node(script)) == [False, True]
