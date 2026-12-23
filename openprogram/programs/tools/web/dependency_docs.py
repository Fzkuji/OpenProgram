"""dependency_docs — resolve pinned project dependencies and fetch authoritative registry docs."""
from __future__ import annotations

import json
import logging
from pathlib import Path
import re
import tomllib
from typing import Any
from urllib.parse import quote

from openprogram.host.security.url_policy import URLPolicyError
from openprogram.host._platform.filesystem import drive_path
from openprogram.programs._host.runtime import ToolReturn, function
from openprogram.state.files.text_encoding import decoded

_log = logging.getLogger(__name__)

MAX_DOC_BYTES = 512 * 1024
MAX_README_CHARS = 4000
_PYPI_CARGO_PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]*$")
_NPM_PKG_RE = re.compile(r"^(?:@[A-Za-z0-9._\-]+/)?[A-Za-z0-9._\-]+$")
_GO_PKG_RE = re.compile(r"^[A-Za-z0-9._~\-]+(?:/[A-Za-z0-9._~\-]+)*$")
_REQ_LINE_RE = re.compile(r"^\s*([A-Za-z0-9._-]+)(?:\[[^\]]*\])?\s*([=<>!~].*?)?(?:\s*[;#].*)?$")
_GO_REQ_RE = re.compile(r"^\s*(?:require\s+)?([^\s]+)\s+(v[^\s]+)")
_PINNED_EQ_RE = re.compile(r"==\s*([A-Za-z0-9._+\-*]+)")
_PEP503_NORMALIZE_RE = re.compile(r"[-_.]+")


def _normalize_pkg_key(name: str, ecosystem: str) -> str:
    cleaned = str(name or "").strip().lower()
    if ecosystem == "pypi":
        return _PEP503_NORMALIZE_RE.sub("-", cleaned)
    return cleaned


def _goproxy_escape(module_path: str) -> str:
    return re.sub(r"([A-Z])", lambda m: "!" + m.group(1).lower(), module_path)


def _safe_package_name(name: str, ecosystem: str = "") -> str:
    cleaned = str(name or "").strip()
    if not cleaned or ".." in cleaned or "\\" in cleaned:
        raise ValueError(f"invalid package name: {name!r}")
    eco = ecosystem.strip().lower()
    if eco in {"", "pypi", "cargo"}:
        if not _PYPI_CARGO_PKG_RE.fullmatch(cleaned):
            raise ValueError(f"invalid {eco or 'package'} name: {name!r}")
        return cleaned
    if eco == "npm":
        if not _NPM_PKG_RE.fullmatch(cleaned):
            raise ValueError(f"invalid npm package name: {name!r}")
        return cleaned
    if eco == "go":
        if not _GO_PKG_RE.fullmatch(cleaned):
            raise ValueError(f"invalid go module path: {name!r}")
        return cleaned
    raise ValueError(f"unsupported ecosystem: {ecosystem!r} (expected pypi, npm, cargo, or go)")


def _parse_req_line(line: str) -> tuple[str, str] | None:
    stripped = line.split(";", 1)[0].split("#", 1)[0].strip()
    if not stripped or stripped.startswith("-"):
        return None
    m = _REQ_LINE_RE.match(stripped)
    if not m:
        return None
    pkg = m.group(1).strip()
    spec = (m.group(2) or "").strip() or "*"
    return pkg, spec


def discover_local_dependencies(root: Path) -> list[dict[str, str]]:
    """Inspect manifests under ``root`` and return declared packages with version constraints."""
    found: list[dict[str, str]] = []
    if not root.is_dir():
        return found

    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(decoded(pyproject.read_bytes()))
            proj = data.get("project") if isinstance(data, dict) else None
            if isinstance(proj, dict):
                raw_deps = list(proj.get("dependencies") or ())
                opt = proj.get("optional-dependencies")
                if isinstance(opt, dict):
                    for items in opt.values():
                        if isinstance(items, list):
                            raw_deps.extend(items)
                for dep in raw_deps:
                    parsed = _parse_req_line(str(dep))
                    if parsed:
                        found.append({
                            "name": parsed[0],
                            "ecosystem": "pypi",
                            "version_spec": parsed[1],
                            "source_file": "pyproject.toml",
                        })
        except Exception:
            _log.debug("failed parsing %s", pyproject, exc_info=True)

    req_txt = root / "requirements.txt"
    if req_txt.is_file():
        try:
            for raw in decoded(req_txt.read_bytes()).splitlines():
                parsed = _parse_req_line(raw)
                if parsed:
                    found.append({
                        "name": parsed[0],
                        "ecosystem": "pypi",
                        "version_spec": parsed[1],
                        "source_file": "requirements.txt",
                    })
        except OSError:
            pass

    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            pdata = json.loads(decoded(pkg_json.read_bytes()))
            if isinstance(pdata, dict):
                for section in ("dependencies", "devDependencies", "peerDependencies"):
                    deps = pdata.get(section)
                    if isinstance(deps, dict):
                        for name, spec in deps.items():
                            found.append({
                                "name": str(name),
                                "ecosystem": "npm",
                                "version_spec": str(spec),
                                "source_file": "package.json",
                            })
        except Exception:
            _log.debug("failed parsing %s", pkg_json, exc_info=True)

    cargo = root / "Cargo.toml"
    if cargo.is_file():
        try:
            cdata = tomllib.loads(decoded(cargo.read_bytes()))
            if isinstance(cdata, dict):
                for section in ("dependencies", "dev-dependencies"):
                    deps = cdata.get(section)
                    if isinstance(deps, dict):
                        for name, spec in deps.items():
                            ver = (
                                str(spec.get("version") or "*")
                                if isinstance(spec, dict)
                                else str(spec)
                            )
                            found.append({
                                "name": str(name),
                                "ecosystem": "cargo",
                                "version_spec": ver,
                                "source_file": "Cargo.toml",
                            })
        except Exception:
            _log.debug("failed parsing %s", cargo, exc_info=True)

    gomod = root / "go.mod"
    if gomod.is_file():
        try:
            for line in decoded(gomod.read_bytes()).splitlines():
                if line.strip().startswith(("//", "module ", "go ", "require (", ")")):
                    continue
                m = _GO_REQ_RE.match(line)
                if m:
                    found.append({
                        "name": m.group(1),
                        "ecosystem": "go",
                        "version_spec": m.group(2),
                        "source_file": "go.mod",
                    })
        except OSError:
            pass

    return found


def _fetch_registry_json(url: str, *, timeout_s: float = 15.0) -> dict[str, Any]:
    from openprogram.host.security.safe_http import safe_client

    bounded_timeout = max(1.0, min(float(timeout_s), 30.0))
    ctx = safe_client("tool.web_fetch")
    headers = {"User-Agent": "openprogram-dependency-docs/1.0", "Accept": "application/json"}
    body = bytearray()
    with ctx as client:
        with client.stream("GET", url, headers=headers, timeout=bounded_timeout) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_bytes(chunk_size=32 * 1024):
                remaining = MAX_DOC_BYTES - len(body)
                if len(chunk) > remaining:
                    body.extend(chunk[:remaining])
                    break
                body.extend(chunk)
    parsed = json.loads(bytes(body).decode("utf-8", errors="replace"))
    return parsed if isinstance(parsed, dict) else {}


def _registry_url(ecosystem: str, package: str, version_spec: str | None) -> str:
    eco = ecosystem.strip().lower()
    pkg = _safe_package_name(package, eco)
    if eco == "pypi":
        pinned = _PINNED_EQ_RE.search(version_spec or "")
        if pinned and "*" not in pinned.group(1):
            return f"https://pypi.org/pypi/{quote(pkg, safe='')}/{quote(pinned.group(1), safe='')}/json"
        return f"https://pypi.org/pypi/{quote(pkg, safe='')}/json"
    if eco == "npm":
        return f"https://registry.npmjs.org/{quote(pkg, safe='@/')}"
    if eco == "cargo":
        return f"https://crates.io/api/v1/crates/{quote(pkg, safe='')}"
    if eco == "go":
        escaped = _goproxy_escape(pkg)
        return f"https://proxy.golang.org/{quote(escaped, safe='/!')}/@latest"
    raise ValueError(f"unsupported ecosystem: {ecosystem!r} (expected pypi, npm, cargo, or go)")


def _summarize_registry_payload(ecosystem: str, package: str, data: dict[str, Any]) -> dict[str, Any]:
    eco = ecosystem.strip().lower()
    if eco == "pypi":
        info = data.get("info") if isinstance(data.get("info"), dict) else {}
        desc = str(info.get("description") or "")
        return {
            "package": package,
            "ecosystem": "pypi",
            "version": info.get("version"),
            "summary": info.get("summary"),
            "homepage": info.get("home_page"),
            "project_urls": info.get("project_urls") if isinstance(info.get("project_urls"), dict) else {},
            "requires_python": info.get("requires_python"),
            "docs_excerpt": desc[:MAX_README_CHARS],
        }
    if eco == "npm":
        dist_tags = data.get("dist-tags") if isinstance(data.get("dist-tags"), dict) else {}
        latest = dist_tags.get("latest")
        readme = str(data.get("readme") or "")
        return {
            "package": package,
            "ecosystem": "npm",
            "latest_version": latest,
            "summary": data.get("description"),
            "homepage": data.get("homepage"),
            "docs_excerpt": readme[:MAX_README_CHARS],
        }
    if eco == "cargo":
        crate = data.get("crate") if isinstance(data.get("crate"), dict) else {}
        return {
            "package": package,
            "ecosystem": "cargo",
            "version": crate.get("max_version"),
            "summary": crate.get("description"),
            "documentation": crate.get("documentation"),
            "homepage": crate.get("homepage"),
            "repository": crate.get("repository"),
        }
    return {
        "package": package,
        "ecosystem": "go",
        "latest_version": data.get("Version"),
        "timestamp": data.get("Time"),
        "docs_url": f"https://pkg.go.dev/{package}",
    }


def _dependency_docs_impl(
    package: str = "",
    ecosystem: str = "",
    cwd: str = ".",
    fetch_remote: bool = False,
    timeout_s: float = 15.0,
) -> ToolReturn:
    root = Path(drive_path(cwd or ".")).resolve()
    local_deps = discover_local_dependencies(root)
    pkg_query = str(package or "").strip()

    if not pkg_query:
        payload = {"root": str(root), "dependencies": local_deps[:200], "total": len(local_deps)}
        return ToolReturn(
            text=json.dumps(payload, ensure_ascii=False, indent=2),
            is_error=False,
            json_data=payload,
        )

    req_eco = ecosystem.strip().lower()
    matched = [
        d for d in local_deps
        if _normalize_pkg_key(d["name"], d["ecosystem"]) == _normalize_pkg_key(pkg_query, req_eco or d["ecosystem"])
        and (not req_eco or d["ecosystem"] == req_eco)
    ]
    resolved_eco = (
        req_eco
        or (matched[0]["ecosystem"] if matched else "pypi")
    )
    version_spec = matched[0]["version_spec"] if matched else None
    result: dict[str, Any] = {
        "package": pkg_query,
        "ecosystem": resolved_eco,
        "local_matches": matched,
    }

    if fetch_remote:
        try:
            url = _registry_url(resolved_eco, pkg_query, version_spec)
            raw = _fetch_registry_json(url, timeout_s=timeout_s)
            result["registry_url"] = url
            result["remote_docs"] = _summarize_registry_payload(resolved_eco, pkg_query, raw)
        except (ValueError, URLPolicyError) as exc:
            return ToolReturn(text=f"Error: {exc}", is_error=True)
        except Exception as exc:
            return ToolReturn(text=f"Error fetching registry metadata: {type(exc).__name__}: {exc}", is_error=True)

    return ToolReturn(
        text=json.dumps(result, ensure_ascii=False, indent=2, default=str),
        is_error=False,
        json_data=result,
    )


@function(
    name="dependency_docs",
    accept_edits_safe=True,
    description=(
        "Resolve exact dependency versions declared in local manifests "
        "(pyproject.toml, requirements.txt, package.json, Cargo.toml, go.mod) "
        "and optionally fetch authoritative registry metadata/README docs (set `fetch_remote=true`)."
    ),
    toolset=["core"],
    path_params={"cwd": "dir"},
)
def dependency_docs(
    package: str = "",
    ecosystem: str = "",
    cwd: str = ".",
    fetch_remote: bool = False,
    timeout_s: float = 15.0,
) -> ToolReturn:
    """Inspect local project dependency manifests and optional authoritative registry docs."""
    return _dependency_docs_impl(
        package=package,
        ecosystem=ecosystem,
        cwd=cwd,
        fetch_remote=fetch_remote,
        timeout_s=timeout_s,
    )


__all__ = [
    "_dependency_docs_impl",
    "dependency_docs",
    "discover_local_dependencies",
]
