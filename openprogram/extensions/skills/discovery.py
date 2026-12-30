"""Remote skill discovery — pull skills from one of three URL shapes.

Supported sources
-----------------

1. **Explicit JSON index** (opencode-compatible)::

       {
         "skills": [
           { "name": "deploy", "files": ["SKILL.md", "references/x.md"] }
         ]
       }

   Any URL ending in ``.json``. Files resolve relative to the index URL.

2. **GitHub repository auto-discovery** — preferred for real-world
   claude-code style skill collections. Accepts either::

       https://github.com/<owner>/<repo>[/tree/<ref>[/<subdir>]]
       github://<owner>/<repo>[/<subdir>][@<ref>]

   The tree API is queried, every ``*/SKILL.md`` is treated as one
   skill (its containing directory becomes the skill's hierarchical
   name), and the SKILL.md plus any sibling ``references/`` /
   ``templates/`` / ``scripts/`` files are pulled.

3. **Generic .json URL with auto-fallback** — if a ``.json`` URL 404s
   but its host is github.com, we transparently re-resolve as case 2.

Files are written to ``~/.openprogram/cache/skills/<name>/...`` so the
loader picks them up under the ``remote-cache`` source.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import io
import os
from pathlib import Path, PurePosixPath
import re
import threading
import time
import zipfile
from dataclasses import dataclass
from urllib.parse import quote, urljoin, urlparse

from pydantic import BaseModel, Field

from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

from .loader import remote_cache_dir
from openprogram.host._platform.filesystem import deep_directory, name_kept_by_windows, text_digest
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")
safe_http = on_use("openprogram.host.security.safe_http")


# Module-level zip cache so a single Discovery session doesn't re-download
# the same repo for Browse → Install → Pull. Bounded by entry count and total bytes.
_ZIP_CACHE: OrderedDict[tuple[str, str, str], tuple[float, bytes, str]] = OrderedDict()
_ZIP_CACHE_LOCK = threading.Lock()
_ZIP_TTL_SECS = 600.0  # 10 minutes
_ZIP_CACHE_MAX_BYTES = 64 * 1024 * 1024
_ZIP_CACHE_MAX_ENTRIES = 16
_MAX_ZIP_MEMBER_BYTES = 10 * 1024 * 1024
_MAX_ZIP_TOTAL_BYTES = 32 * 1024 * 1024


# ---------------------------------------------------------------------------
# Index format (opencode-compatible)
# ---------------------------------------------------------------------------

class IndexSkill(BaseModel):
    name: str
    files: list[str] = Field(default_factory=list)


class Index(BaseModel):
    skills: list[IndexSkill] = Field(default_factory=list)


def _parse_index(raw: str, url: str) -> Index:
    try:
        return Index.model_validate_json(raw)
    except ValueError:
        pass
    raise RuntimeError(
        f"Invalid skill index for {normalize_origin(url)}"
    ) from None


# ---------------------------------------------------------------------------
# GitHub repo descriptor
# ---------------------------------------------------------------------------

@dataclass
class GhRepo:
    owner: str
    repo: str
    ref: str = "main"
    subdir: str = ""  # may be empty; path inside the repo to scope discovery

    @property
    def zip_url(self) -> str:
        # codeload.github.com/OWNER/REPO/zip/REF resolves branches, tags, and commit SHAs.
        return f"https://codeload.github.com/{self.owner}/{self.repo}/zip/{self.ref}"

    @property
    def cache_key(self) -> tuple[str, str, str]:
        return (self.owner, self.repo, self.ref)


_GH_HTTPS_RE = re.compile(
    r"^https?://github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?"
    r"(?:/tree/(?P<ref>[^/]+)(?:/(?P<subdir>.*?))?)?/?$"
)
_GH_SCHEME_RE = re.compile(
    r"^github://(?P<owner>[^/]+)/(?P<repo>[^/@]+)"
    r"(?:/(?P<subdir>[^@]+?))?(?:@(?P<ref>.+))?$"
)


def _parse_github(url: str) -> GhRepo | None:
    m = _GH_HTTPS_RE.match(url) or _GH_SCHEME_RE.match(url)
    if not m:
        return None
    d = m.groupdict()
    return GhRepo(
        owner=d["owner"],
        repo=d["repo"],
        ref=d.get("ref") or "main",
        subdir=(d.get("subdir") or "").strip("/"),
    )


# ---------------------------------------------------------------------------
# ClawHub registry — openclaw's public skill / plugin marketplace.
# Docs: https://docs.openclaw.ai/clawhub/api
# ---------------------------------------------------------------------------

_CLAWHUB_BASE = "https://clawhub.ai"


@dataclass
class ClawHubRef:
    slug: str = ""  # empty means "the whole hub" — browse trending list

    @property
    def is_hub_root(self) -> bool:
        return not self.slug


_CLAWHUB_SCHEME_RE = re.compile(r"^clawhub://(?P<slug>[^/?#]*)?$")
_CLAWHUB_HTTPS_RE = re.compile(
    r"^https?://(?:www\.)?clawhub\.ai/(?:skills/)?(?P<slug>[^/?#]+)?/?$"
)


def _parse_clawhub(url: str) -> ClawHubRef | None:
    m = _CLAWHUB_SCHEME_RE.match(url)
    if m:
        return ClawHubRef(slug=(m.group("slug") or "").strip())
    m = _CLAWHUB_HTTPS_RE.match(url)
    if m:
        return ClawHubRef(slug=(m.group("slug") or "").strip())
    return None


# ---------------------------------------------------------------------------
# Common HTTP helpers
# ---------------------------------------------------------------------------

_MAX_CONCURRENCY = 4
_USER_AGENT = "OpenProgram-Discovery/1.0"


async def _get_text(client: httpx.AsyncClient, url: str) -> str:
    r = await client.get(url, timeout=30.0, headers={"User-Agent": _USER_AGENT})
    safe_http.raise_for_status_sanitized(r)
    return r.text


async def _get_json_text(client: httpx.AsyncClient, url: str) -> str:
    r = await client.get(url, timeout=30.0, headers={"User-Agent": _USER_AGENT})
    safe_http.raise_for_status_sanitized(r)
    safe_http.require_json_mime(r)
    return r.text


async def _get_bytes(client: httpx.AsyncClient, url: str) -> bytes:
    r = await client.get(url, timeout=60.0, headers={"User-Agent": _USER_AGENT})
    safe_http.raise_for_status_sanitized(r)
    return r.content


# ---------------------------------------------------------------------------
# Mode 1 — explicit JSON index
# ---------------------------------------------------------------------------

def _safe_segment_path(rel: str) -> str:
    """Validate a relative path within a skill directory against traversal."""
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise ValueError(f"invalid relative skill path: {rel!r}")
    normalized = rel.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise ValueError(f"absolute skill path rejected: {rel!r}")
    pure = PurePosixPath(normalized)
    if ".." in pure.parts or "." in pure.parts:
        raise ValueError(f"traversal segment in skill path rejected: {rel!r}")
    return str(pure)


def _stored_parts(parts, given: str) -> list[str]:
    """``parts`` as this system stores and opens them."""
    names = [name_kept_by_windows(part) for part in parts]
    if None in names:
        raise ValueError(f"name not possible on this system: {given!r}")
    return names


def _safe_skill_dir(base: Path, name: str) -> Path:
    """Resolve the destination directory for a skill safely inside ``base``.

    The result opens files at any depth below it, past MAX_PATH on Windows too.
    """
    if not isinstance(name, str) or not name.strip() or "\x00" in name:
        raise ValueError(f"invalid skill name: {name!r}")
    parts = [p for p in name.replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") or ":" in p for p in parts):
        raise ValueError(f"unsafe skill name: {name!r}")
    base_resolved = deep_directory(base).resolve()
    dest = (base_resolved.joinpath(*_stored_parts(parts, name))).resolve()
    if dest == base_resolved or not dest.is_relative_to(base_resolved):
        raise ValueError(f"skill path escapes cache dir: {name!r}")
    return dest


def _safe_dest(target_dir: Path, rel: str) -> Path:
    """Resolve ``target_dir / rel`` ensuring containment and no symlink escapes."""
    clean = _safe_segment_path(rel)
    base_resolved = target_dir.resolve()
    parts = _stored_parts(PurePosixPath(clean).parts, rel)
    cur = base_resolved
    for part in parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"symlink component in destination rejected: {rel!r}")
    dest = (base_resolved.joinpath(*parts)).resolve()
    if not dest.is_relative_to(base_resolved) or dest == base_resolved:
        raise ValueError(f"destination escapes skill dir: {rel!r}")
    if (base_resolved.joinpath(*parts)).is_symlink():
        raise ValueError(f"symlink destination rejected: {rel!r}")
    return dest


def _read_zip_member_bounded(
    zf: zipfile.ZipFile, member: str, *, remaining_budget: list[int],
) -> bytes:
    """Read a zip member enforcing per-member and per-archive uncompressed caps."""
    info = zf.getinfo(member)
    if info.file_size > _MAX_ZIP_MEMBER_BYTES:
        raise ValueError(f"zip member exceeds size limit ({info.file_size} > {_MAX_ZIP_MEMBER_BYTES})")
    if info.file_size > remaining_budget[0]:
        raise ValueError("zip archive exceeds total uncompressed size limit")
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_ZIP_MEMBER_BYTES or total > remaining_budget[0]:
                raise ValueError("zip member exceeded uncompressed size limit")
            chunks.append(chunk)
    remaining_budget[0] -= total
    return b"".join(chunks)


def _enforce_staged_skill_scan(
    staged_map: dict[str, bytes],
    *,
    skill_name: str,
    trust_tier: str = "remote-cache",
    force: bool = False,
) -> None:
    """Run static security scan on staged skill bytes before writing them to disk.

    Raises :class:`SecurityScanBlockedError` when blocked under the active
    ``skills.install_scan_policy`` unless ``force=True`` (and no unwaivable
    containment violation exists). When ``force=True`` overrides a blocking
    verdict, records an audited owner override keyed to the full staged
    directory digest so any later companion-script tampering invalidates it.
    """
    from openprogram.state.safeguards.skill_scanner import (
        SecurityScanBlockedError,
        compute_staged_sha256,
        evaluate_scan_policy,
        get_install_scan_policy,
        record_scan_override,
        scan_staged_files,
    )

    policy = get_install_scan_policy()
    if policy == "off":
        return
    report = scan_staged_files(staged_map, target=skill_name, trust_tier=trust_tier)
    allowed, detail = evaluate_scan_policy(
        report,
        kind="skill",
        subject=skill_name,
        policy=policy,
        force=force,
    )
    if not allowed:
        raise SecurityScanBlockedError(report, f"skill {skill_name!r} refused at install: {detail}")
    if report.verdict == "block" and force and not report.has_unwaivable_findings:
        record_scan_override(
            "skill",
            f"remote-cache:{skill_name}",
            compute_staged_sha256(staged_map),
            reason="install_force_override",
            findings=report.blocking_findings,
        )


def _write_staged_skill_files(
    target_dir: Path,
    staged: list[tuple[Path, str, bytes]],
    *,
    skill_name: str,
    force: bool = False,
) -> str:
    staged_map = {rel: data for _out, rel, data in staged}
    _enforce_staged_skill_scan(staged_map, skill_name=skill_name, force=force)
    target_dir.mkdir(parents=True, exist_ok=True)
    for out, _rel, data in staged:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
    return skill_name


async def _pull_one_indexed(
    client: httpx.AsyncClient,
    base_url: str,
    skill: IndexSkill,
    sem: asyncio.Semaphore,
    namespace: str | None = None,
    *,
    force: bool = False,
    propagate_block: bool = False,
) -> str | None:
    try:
        full_name = _apply_namespace(skill.name, namespace)
        target_dir = _safe_skill_dir(remote_cache_dir(), full_name)
    except ValueError:
        return None
    staged: list[tuple[Path, str, bytes]] = []
    async with sem:
        try:
            for rel in skill.files:
                out = _safe_dest(target_dir, rel)
                file_url = urljoin(base_url.rstrip("/") + "/", quote(rel.lstrip("/"), safe="/"))
                data = await _get_bytes(client, file_url)
                staged.append((out, _safe_segment_path(rel), data))
        except Exception:
            return None
    try:
        return _write_staged_skill_files(target_dir, staged, skill_name=full_name, force=force)
    except PermissionError:
        if propagate_block:
            raise
        return None
    except Exception:
        return None


async def _pull_from_index(
    client: httpx.AsyncClient,
    url: str,
    namespace: str | None = None,
    *,
    force: bool = False,
) -> list[str]:
    raw = await _get_json_text(client, url)
    index = _parse_index(raw, url)
    base = url.rsplit("/", 1)[0] + "/"
    sem = asyncio.Semaphore(_MAX_CONCURRENCY)
    results = await asyncio.gather(
        *(_pull_one_indexed(client, base, s, sem, namespace, force=force) for s in index.skills),
        return_exceptions=True,
    )
    return [r for r in results if isinstance(r, str)]


# ---------------------------------------------------------------------------
# Mode 2 — GitHub repo auto-discovery via zip download.
#
# We deliberately avoid the GitHub REST/tree API because unauthenticated
# requests are capped at 60/hr per IP and that ceiling is trivially hit by
# normal Browse → Install → Pull workflow. ``codeload.github.com`` returns
# the full repo zip without any API rate limit; we hold the bytes in a
# small in-memory TTL cache and unpack them with ``zipfile`` on demand.
# ---------------------------------------------------------------------------

# Files in a skill directory we pull alongside SKILL.md. Anything else
# is skipped to keep the cache lean.
_COMPANION_DIRS = ("references", "templates", "scripts", "examples", "assets")


def _is_companion(rel: str) -> bool:
    try:
        clean = _safe_segment_path(rel)
    except ValueError:
        return False
    parts = PurePosixPath(clean).parts
    return len(parts) > 1 and parts[0] in _COMPANION_DIRS


async def _fetch_repo_zip(client: httpx.AsyncClient, repo: GhRepo) -> tuple[bytes, str]:
    """Return ``(zip_bytes, top_level_dir)``. Caches per repo+ref.

    The top-level directory inside the GitHub zip is named
    ``<repo>-<ref>``; we strip it from every member path before matching.
    """
    now = time.time()
    with _ZIP_CACHE_LOCK:
        cached = _ZIP_CACHE.get(repo.cache_key)
        if cached is not None and now - cached[0] < _ZIP_TTL_SECS:
            _ZIP_CACHE.move_to_end(repo.cache_key)
            return cached[1], cached[2]
        _ZIP_CACHE.pop(repo.cache_key, None)

    r = await client.get(
        repo.zip_url, timeout=60.0,
        headers={"User-Agent": _USER_AGENT, "Accept": "application/zip"},
    )
    safe_http.raise_for_status_sanitized(r)
    mime = r.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if mime not in {
        "application/zip",
        "application/x-zip-compressed",
        "application/octet-stream",
    }:
        raise ValueError("skill archive MIME type is not ZIP")
    data = r.content
    # Determine the top-level dir name by inspecting the first archive member.
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        first = next((n for n in zf.namelist() if n), "")
        top = first.split("/", 1)[0] if "/" in first else first
    if len(data) <= _ZIP_CACHE_MAX_BYTES:
        with _ZIP_CACHE_LOCK:
            _ZIP_CACHE[repo.cache_key] = (now, data, top)
            _ZIP_CACHE.move_to_end(repo.cache_key)
            total_bytes = sum(len(entry[1]) for entry in _ZIP_CACHE.values())
            while _ZIP_CACHE and (
                len(_ZIP_CACHE) > _ZIP_CACHE_MAX_ENTRIES or total_bytes > _ZIP_CACHE_MAX_BYTES
            ):
                _, evicted = _ZIP_CACHE.popitem(last=False)
                total_bytes -= len(evicted[1])
    return data, top


def _list_skill_dirs(zf: zipfile.ZipFile, top: str, scope: str) -> dict[str, list[str]]:
    """Map ``skill_dir`` (path inside repo, no top prefix) → list of
    companion file paths relative to that dir."""
    out: dict[str, list[str]] = {}
    members = [n for n in zf.namelist() if not n.endswith("/")]

    def _strip(member: str) -> str | None:
        if not member.startswith(top + "/"):
            return None
        rel = member[len(top) + 1:]
        if scope and not rel.startswith(scope + "/"):
            return None
        return rel

    for m in members:
        rel = _strip(m)
        if rel is None or not rel.endswith("/SKILL.md"):
            continue
        out[rel[: -len("/SKILL.md")]] = []

    for m in members:
        rel = _strip(m)
        if rel is None:
            continue
        for skill_dir in out:
            if rel.startswith(skill_dir + "/") and rel != skill_dir + "/SKILL.md":
                out[skill_dir].append(rel[len(skill_dir) + 1:])
                break
    return out


def _apply_namespace(name: str, namespace: str | None) -> str:
    """Prefix ``name`` with ``namespace`` so all skills from one source
    live in their own tree. Returns ``namespace/name`` unless namespace
    is empty/None."""
    ns = (namespace or "").strip("/").strip()
    return f"{ns}/{name}" if ns else name


def _write_skill_from_zip(
    zf: zipfile.ZipFile,
    top: str,
    skill_dir: str,
    name: str,
    files: list[str],
    *,
    force: bool = False,
) -> str:
    target_dir = _safe_skill_dir(remote_cache_dir(), name)
    budget = [_MAX_ZIP_TOTAL_BYTES]

    # SKILL.md is mandatory.
    md_member = f"{top}/{skill_dir}/SKILL.md"
    md_bytes = _read_zip_member_bounded(zf, md_member, remaining_budget=budget)
    staged: list[tuple[Path, str, bytes]] = [(_safe_dest(target_dir, "SKILL.md"), "SKILL.md", md_bytes)]

    for rel in files:
        clean_rel = _safe_segment_path(rel)
        if rel == "SKILL.md" or not _is_companion(rel):
            continue
        out = _safe_dest(target_dir, rel)
        member = f"{top}/{skill_dir}/{rel}"
        try:
            data = _read_zip_member_bounded(zf, member, remaining_budget=budget)
        except KeyError:
            continue
        staged.append((out, clean_rel, data))

    return _write_staged_skill_files(target_dir, staged, skill_name=name, force=force)


async def _pull_from_github(
    client: httpx.AsyncClient,
    repo: GhRepo,
    namespace: str | None = None,
    *,
    force: bool = False,
) -> list[str]:
    data, top = await _fetch_repo_zip(client, repo)
    scope = repo.subdir.strip("/")
    pulled: list[str] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        skill_dirs = _list_skill_dirs(zf, top, scope)
        for skill_dir, files in skill_dirs.items():
            rel_name = skill_dir
            if scope and rel_name.startswith(scope + "/"):
                rel_name = rel_name[len(scope) + 1:]
            full_name = _apply_namespace(rel_name, namespace)
            try:
                pulled.append(_write_skill_from_zip(zf, top, skill_dir, full_name, files, force=force))
            except Exception:
                continue
    return pulled


# ---------------------------------------------------------------------------
# ClawHub — fetch skill catalog, download single skill zip, etc.
# ---------------------------------------------------------------------------

async def _clawhub_list(
    client: httpx.AsyncClient, query: str = "", limit: int = 50,
) -> list[dict]:
    """Hit ``/api/v1/search`` when a query is provided, else
    ``/api/v1/skills?sort=trending``. Returns the raw items list."""
    if query.strip():
        url = f"{_CLAWHUB_BASE}/api/v1/search?q={quote(query.strip(), safe='')}"
    else:
        url = f"{_CLAWHUB_BASE}/api/v1/skills?sort=trending&limit={int(limit)}"
    raw = await _get_json_text(client, url)
    import json as _json
    payload = _json.loads(raw)
    items = payload.get("items") or payload.get("results") or payload
    if not isinstance(items, list):
        return []
    return items


async def _browse_clawhub(
    client: httpx.AsyncClient, query: str = "",
) -> list[CatalogEntry]:
    items = await _clawhub_list(client, query=query)
    out: list[CatalogEntry] = []
    for it in items:
        slug = it.get("slug") or it.get("name") or ""
        if not slug:
            continue
        summary = it.get("summary") or it.get("description") or ""
        stats = it.get("stats") or {}
        latest = it.get("latestVersion") or {}
        out.append(CatalogEntry(
            name=slug,
            description=summary,
            path=slug,
            files=[],
            content_hash="",  # ClawHub has its own version field; skip per-entry hash
            display_name=it.get("displayName") or slug,
            version=str(latest.get("version") or (it.get("tags") or {}).get("latest") or ""),
            stars=int(stats.get("stars") or 0),
            downloads=int(stats.get("downloads") or 0),
            installs=int(stats.get("installsAllTime") or stats.get("installsCurrent") or 0),
            updated_at=int(it.get("updatedAt") or 0),
            tags=list((it.get("tags") or {}).keys()) if isinstance(it.get("tags"), dict) else None,
        ))
    return out


async def _pull_one_clawhub(
    client: httpx.AsyncClient,
    slug: str,
    namespace: str | None,
    *,
    force: bool = False,
    propagate_block: bool = False,
) -> str | None:
    """Download the slug's zip from /api/v1/download and extract SKILL.md
    + companion dirs into the remote-cache."""
    try:
        full_name = _apply_namespace(slug, namespace)
        target_dir = _safe_skill_dir(remote_cache_dir(), full_name)
    except ValueError:
        return None
    url = f"{_CLAWHUB_BASE}/api/v1/download?slug={quote(slug, safe='')}"
    try:
        data = await _get_bytes(client, url)
    except Exception:
        return None
    try:
        budget = [_MAX_ZIP_TOTAL_BYTES]
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            members = [n for n in zf.namelist() if not n.endswith("/")]
            # Find the SKILL.md location
            md_member = next((m for m in members if m.endswith("SKILL.md")), None)
            if not md_member:
                return None
            md_bytes = _read_zip_member_bounded(zf, md_member, remaining_budget=budget)
            staged: list[tuple[Path, str, bytes]] = [(_safe_dest(target_dir, "SKILL.md"), "SKILL.md", md_bytes)]
            # The directory that contains SKILL.md inside the zip — pull its
            # companions ("references", "scripts", etc.) alongside.
            md_dir = md_member.rsplit("/", 1)[0] if "/" in md_member else ""
            for m in members:
                if m == md_member or m.endswith("/"):
                    continue
                if md_dir and not m.startswith(md_dir + "/"):
                    continue
                rel = m[len(md_dir) + 1:] if md_dir else m
                if rel == "SKILL.md" or not _is_companion(rel):
                    continue
                out = _safe_dest(target_dir, rel)
                staged.append((out, _safe_segment_path(rel), _read_zip_member_bounded(zf, m, remaining_budget=budget)))
            return _write_staged_skill_files(target_dir, staged, skill_name=full_name, force=force)
    except PermissionError:
        if propagate_block:
            raise
        return None
    except Exception:
        return None


async def _pull_from_clawhub(
    client: httpx.AsyncClient,
    ref: ClawHubRef,
    namespace: str | None,
    *,
    force: bool = False,
) -> list[str]:
    if ref.is_hub_root:
        # "Install all" the hub root: pull the top trending list.
        items = await _clawhub_list(client, limit=20)
        slugs = [it.get("slug") for it in items if it.get("slug")]
    else:
        slugs = [ref.slug]
    pulled: list[str] = []
    for slug in slugs:
        res = await _pull_one_clawhub(client, slug, namespace, force=force)
        if res:
            pulled.append(res)
    return pulled


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def _default_namespace(url: str) -> str:
    """Derive a slug from the URL so each source gets its own folder.

    GitHub URLs map to the repo name (lowercased, kept stable across
    refs/subdirs). ClawHub URLs map to ``clawhub``. Non-GitHub URLs map
    to the hostname with dots replaced by hyphens.
    """
    if _parse_clawhub(url) is not None:
        return "clawhub"
    gh = _parse_github(url)
    if gh is not None:
        return gh.repo.lower()
    try:
        host = urlparse(url).hostname or ""
    except Exception:
        host = ""
    return host.replace(".", "-").lower() or "remote"


async def _pull_async(
    url: str,
    namespace: str | None = None,
    *,
    force: bool = False,
) -> list[str]:
    ns = namespace if namespace is not None else _default_namespace(url)
    async with _client_for(url) as client:
        # 0. ClawHub registry (clawhub:// or clawhub.ai URL)
        ch = _parse_clawhub(url)
        if ch is not None:
            return await _pull_from_clawhub(client, ch, namespace=ns, force=force)
        # 1. Explicit github:// scheme or github.com URL → repo mode
        gh = _parse_github(url)
        if gh is not None:
            return await _pull_from_github(client, gh, namespace=ns, force=force)
        # 2. JSON index URL
        if url.endswith(".json"):
            try:
                return await _pull_from_index(client, url, namespace=ns, force=force)
            except safe_http.SafeHTTPStatusError as e:
                # Auto-fallback: ``.json`` 404 on raw.githubusercontent.com →
                # try treating the host repo as a tree.
                parsed = urlparse(url)
                if (
                    e.status_code == 404
                    and parsed.hostname == "raw.githubusercontent.com"
                ):
                    parts = parsed.path.strip("/").split("/")
                    if len(parts) >= 3:
                        owner, repo, ref = parts[0], parts[1], parts[2]
                        return await _pull_from_github(
                            client, GhRepo(owner=owner, repo=repo, ref=ref),
                            namespace=ns, force=force,
                        )
                raise
        # 3. Fall through: try as JSON index by default
        return await _pull_from_index(client, url, namespace=ns, force=force)


def _pin_installed(names: list[str]) -> None:
    """Pin the texts just written: the person asked for this version, so an
    earlier pin of the same skill must not refuse it (``trust.py``)."""
    from . import loader
    from .trust import trust

    wanted = set(names)
    for skill in loader._iter_source_skills("remote-cache", remote_cache_dir()):
        if skill.name in wanted:
            trust(skill)


def pull(url: str, namespace: str | None = None, *, force: bool = False) -> list[str]:
    """Synchronous wrapper. Returns successfully pulled skill names.

    Raises a regular Exception on top-level failure (route catches and
    serialises). Per-skill failures (including static security scan blocks when
    ``force=False``) are skipped so a partial pull succeeds for safe skills.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pulled = asyncio.run(_pull_async(url, namespace, force=force))
    else:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            pulled = ex.submit(lambda: asyncio.run(_pull_async(url, namespace, force=force))).result()
    _pin_installed(pulled)
    return pulled


# ---------------------------------------------------------------------------
# Catalog browsing — list skills inside a source without downloading.
# Used by the Discovery UI so users can pick individual skills.
# ---------------------------------------------------------------------------

@dataclass
class CatalogEntry:
    name: str
    description: str
    path: str  # path inside the source (skill_dir for github mode)
    files: list[str]  # extra files we'd download alongside SKILL.md
    content_hash: str = ""  # sha256 of upstream SKILL.md body; used to detect drift
    # Optional rich metadata — populated when the source exposes it
    # (today only ClawHub does). Frontend uses these to render a card
    # grid with sort + stat badges.
    display_name: str = ""
    version: str = ""
    stars: int = 0
    downloads: int = 0
    installs: int = 0
    updated_at: int = 0  # unix ms
    tags: list[str] | None = None


_FRONTMATTER_RE = re.compile(
    r"^---\s*\n(?P<fm>.*?)\n---\s*\n", re.DOTALL
)


def _parse_description(skill_md: str) -> str:
    m = _FRONTMATTER_RE.match(skill_md)
    if not m:
        return ""
    for line in m.group("fm").splitlines():
        line = line.strip()
        if line.lower().startswith("description:"):
            value = line.split(":", 1)[1].strip()
            return value.strip("\"'")
    return ""


async def _browse_index(client: httpx.AsyncClient, url: str) -> list[CatalogEntry]:
    raw = await _get_json_text(client, url)
    index = _parse_index(raw, url)
    base = url.rsplit("/", 1)[0] + "/"
    out: list[CatalogEntry] = []
    for s in index.skills:
        skill_md_url = urljoin(base, f"{s.name}/SKILL.md") if "SKILL.md" not in s.files \
            else urljoin(base, next((f for f in s.files if f.endswith("SKILL.md")), s.files[0]))
        try:
            md = await _get_text(client, skill_md_url)
            desc = _parse_description(md)
            digest = text_digest(md)
        except Exception:
            desc = ""
            digest = ""
        out.append(CatalogEntry(
            name=s.name, description=desc, path=s.name,
            files=list(s.files), content_hash=digest,
        ))
    return out


async def _browse_github(client: httpx.AsyncClient, repo: GhRepo) -> list[CatalogEntry]:
    data, top = await _fetch_repo_zip(client, repo)
    scope = repo.subdir.strip("/")
    out: list[CatalogEntry] = []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        skill_dirs = _list_skill_dirs(zf, top, scope)
        budget = [_MAX_ZIP_TOTAL_BYTES]
        for skill_dir, files in skill_dirs.items():
            try:
                md = _read_zip_member_bounded(
                    zf,
                    f"{top}/{skill_dir}/SKILL.md",
                    remaining_budget=budget,
                ).decode("utf-8", errors="replace")
                desc = _parse_description(md)
                digest = text_digest(md)
            except Exception:
                desc = ""
                digest = ""
            rel_name = skill_dir
            if scope and rel_name.startswith(scope + "/"):
                rel_name = rel_name[len(scope) + 1:]
            out.append(
                CatalogEntry(
                    name=rel_name, description=desc, path=skill_dir,
                    files=files, content_hash=digest,
                )
            )
    return sorted(out, key=lambda e: e.name)


async def _browse_async(url: str) -> list[dict]:
    async with _client_for(url) as client:
        ch = _parse_clawhub(url)
        if ch is not None:
            # ``clawhub://``  → trending list.
            # ``clawhub://<slug>`` → single skill detail (one-item catalog).
            if ch.is_hub_root:
                entries = await _browse_clawhub(client)
            else:
                items = await _clawhub_list(client, query=ch.slug)
                pick = next((it for it in items if it.get("slug") == ch.slug), None)
                entries = [
                    CatalogEntry(
                        name=ch.slug,
                        description=(pick or {}).get("summary", "") if pick else "",
                        path=ch.slug, files=[], content_hash="",
                    )
                ]
            return [
                {
                    "name": e.name, "description": e.description, "path": e.path,
                    "files": e.files, "content_hash": e.content_hash,
                    "display_name": e.display_name, "version": e.version,
                    "stars": e.stars, "downloads": e.downloads,
                    "installs": e.installs, "updated_at": e.updated_at,
                    "tags": e.tags or [],
                }
                for e in entries
            ]
        gh = _parse_github(url)
        if gh is not None:
            entries = await _browse_github(client, gh)
        elif url.endswith(".json"):
            try:
                entries = await _browse_index(client, url)
            except safe_http.SafeHTTPStatusError as e:
                parsed = urlparse(url)
                if (
                    e.status_code == 404
                    and parsed.hostname == "raw.githubusercontent.com"
                ):
                    parts = parsed.path.strip("/").split("/")
                    if len(parts) >= 3:
                        entries = await _browse_github(
                            client, GhRepo(owner=parts[0], repo=parts[1], ref=parts[2])
                        )
                    else:
                        raise
                else:
                    raise
        else:
            entries = await _browse_index(client, url)
    return [
        {
            "name": e.name, "description": e.description, "path": e.path,
            "files": e.files, "content_hash": e.content_hash,
        }
        for e in entries
    ]


def diff(url: str, namespace: str | None = None) -> dict:
    """Compare each catalog entry's upstream SKILL.md hash against the
    locally-cached copy. Returns ``{installed, outdated, missing,
    up_to_date}`` lists of names (each name is the *namespaced* full
    name as the loader sees it)."""
    entries = browse(url)
    ns = namespace if namespace is not None else _default_namespace(url)
    cache = remote_cache_dir()

    installed: list[str] = []
    outdated: list[str] = []
    missing: list[str] = []
    up_to_date: list[str] = []

    for e in entries:
        full = _apply_namespace(e["name"], ns)
        try:
            local = _safe_skill_dir(cache, full) / "SKILL.md"
        except ValueError:  # a name that cannot be installed
            missing.append(full)
            continue
        if not local.exists():
            missing.append(full)
            continue
        installed.append(full)
        try:
            local_hash = text_digest(local.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            outdated.append(full)
            continue
        if e["content_hash"] and local_hash != e["content_hash"]:
            outdated.append(full)
        else:
            up_to_date.append(full)
    return {
        "installed": installed,
        "outdated": outdated,
        "missing": missing,
        "up_to_date": up_to_date,
    }


def browse(url: str) -> list[dict]:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_browse_async(url))
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(lambda: asyncio.run(_browse_async(url))).result()


# ---------------------------------------------------------------------------
# Install a single named skill (rather than pulling the whole source).
# ---------------------------------------------------------------------------

async def _install_one_async(
    url: str,
    name: str,
    namespace: str | None = None,
    *,
    force: bool = False,
) -> str | None:
    ns = namespace if namespace is not None else _default_namespace(url)
    async with _client_for(url) as client:
        ch = _parse_clawhub(url)
        if ch is not None:
            # ``name`` here is the slug we want to install.
            return await _pull_one_clawhub(client, name or ch.slug, ns, force=force, propagate_block=True)
        gh = _parse_github(url)
        if gh is not None:
            entries = await _browse_github(client, gh)
            match = next((e for e in entries if e.name == name), None)
            if match is None:
                return None
            full_name = _apply_namespace(match.name, ns)
            data, top = await _fetch_repo_zip(client, gh)
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                return _write_skill_from_zip(
                    zf, top, match.path, full_name, match.files, force=force,
                )
        # JSON index
        raw = await _get_json_text(client, url)
        index = _parse_index(raw, url)
        match = next((s for s in index.skills if s.name == name), None)
        if match is None:
            return None
        base = url.rsplit("/", 1)[0] + "/"
        sem = asyncio.Semaphore(_MAX_CONCURRENCY)
        return await _pull_one_indexed(
            client, base, match, sem, namespace=ns, force=force, propagate_block=True,
        )


def install_one(
    url: str,
    name: str,
    namespace: str | None = None,
    *,
    force: bool = False,
) -> str | None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        installed = asyncio.run(_install_one_async(url, name, namespace, force=force))
    else:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            installed = ex.submit(
                lambda: asyncio.run(_install_one_async(url, name, namespace, force=force))
            ).result()
    if installed:
        _pin_installed([installed])
    return installed


def _client_for(url: str):
    if _parse_github(url) is not None or _parse_clawhub(url) is not None:
        return safe_http.safe_async_client("skills.github.catalog")
    consumer = "skills.configured.catalog"
    return safe_http.configured_safe_async_client(
        consumer,
        url,
        owner_exception=OwnerURLException(
            consumer=consumer, origin=normalize_origin(url)
        ),
    )
