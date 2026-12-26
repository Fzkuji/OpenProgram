"""The support bundle: what a maintainer asks for, in one zip, without secrets.

``openprogram diagnostics`` and the App's "Report a problem" both make it:
version and platform, a redacted configuration, the end of each log, and the
environment probes ``doctor`` runs.

Redaction is :mod:`openprogram.models.auth.redaction`, the same
scrubber credential-helper errors go through, so the two paths cannot
disagree about what counts as a secret. The home directory, whose name is
usually the person's, is written as ``~``.

Credential files themselves never enter the bundle. The auth store is
reported as which providers have credentials and how many: names and
counts only, never the payload.
"""
from __future__ import annotations

import json
import os
import platform
import re
import sys
import zipfile
from datetime import date
from pathlib import Path
from typing import Any

from openprogram.state.secrets.removal import PLACEHOLDER
from openprogram.models.auth.redaction import redact_text, redact_value

#: Where a report is written; its form's fields are ``.github/ISSUE_TEMPLATE/bug.yml``.
ISSUE_URL = "https://github.com/Fzkuji/OpenProgram/issues/new"


def default_name() -> str:
    return f"openprogram-diagnostics-{date.today().isoformat()}.zip"


def report_facts() -> dict[str, str]:
    """What a problem report says about this install: no path, name or setting."""
    found = _version_info()
    return {
        "issue_url": ISSUE_URL,
        "version": str(found["openprogram"]),
        "environment": f"{found['platform']}, Python {found['python']}, {found['machine']}",
        "file_name": default_name(),
    }


def log_files() -> list[tuple[str, Path]]:
    """``[(name, path), ...]`` for every known log.

    All are under the active profile state dir. ``worker.log`` sits at its
    root; runtime/Ink logs live in ``logs/``.
    """
    from openprogram.state.paths import get_state_dir
    state = get_state_dir()
    return [
        ("worker", state / "worker.log"),
        ("runtime", state / "logs" / "runtime.log"),
        ("ink-startup", state / "logs" / "ink-startup.log"),
    ]


def _without_home(text: str) -> str:
    """``text`` with the home directory as ``~``, however its separators are written, also where
    JSON writes what is outside ASCII as ``\\uXXXX``."""
    home = str(Path.home())
    if len(home) < 4:       # a root of a drive or of the file system names nobody
        return text
    parts = ["|".join(dict.fromkeys(map(re.escape, (part, json.dumps(part)[1:-1])))) for part in re.split(r"[\\/]+", home)]
    flags = re.IGNORECASE if sys.platform in ("win32", "darwin") else 0
    return re.sub(r"[\\/]+".join(f"(?:{part})" for part in parts) + r"(?![\w-]|\.\w)", "~", text, flags=flags)


def _version_info() -> dict[str, Any]:
    try:
        from importlib.metadata import version
        installed = version("openprogram")
    except Exception:
        installed = None
    return {
        "openprogram": installed or "unknown",
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "platform": platform.platform(),
        "machine": platform.machine(),
    }


def _config_snapshot() -> dict[str, Any]:
    """The user's config.json with every credential-shaped value removed."""
    from openprogram.state.paths import get_config_path
    path = get_config_path()
    if not path.exists():
        return {"_note": f"no config at {path}"}
    try:
        raw = json.loads(path.read_bytes())
    except Exception as e:  # noqa: BLE001
        return {"_error": f"could not parse {path}: {type(e).__name__}: {e}"}
    return redact_value(raw)


def _credentials_report() -> dict[str, Any]:
    """Which providers have a credential list — names only, no payloads.

    Walks the auth directory rather than reading the lists: nothing here
    needs their contents, so nothing here reads them.
    """
    try:
        from openprogram.models.auth.store import FILE_NAME, get_store
        base = get_store().base_dir()
    except Exception as e:  # noqa: BLE001
        return {"_error": f"{type(e).__name__}: {e}"}

    providers: list[str] = []
    if base.is_dir():
        providers = sorted(d.name for d in base.iterdir() if (d / FILE_NAME).is_file())
    return {
        "note": "provider names only; no credential contents",
        "auth_dir": str(base),
        "providers": providers,
    }


def _log_excerpts(max_lines: int) -> list[tuple[str, str]]:
    """Return ``[(archive_name, redacted_tail), ...]`` for each known log."""
    out: list[tuple[str, str]] = []
    for name, path in log_files():
        if not path.exists():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as e:
            out.append((f"logs/{name}.log", f"<unreadable: {e}>"))
            continue
        out.append((f"logs/{name}.log", redact_text("\n".join(lines[-max_lines:]))))
    return out


def _request_redaction() -> dict[str, Any]:
    """Whether secrets are hidden from providers, and how many were: numbers and kinds alone."""
    try:
        from openprogram.operations.request_redaction import overview

        view = overview()
        return {"enabled": view["enabled"], "days": view["summary"]["days"], "requests": view["summary"]["requests"],
                "values": view["summary"]["values"],
                "kinds": {row["kind"]: row["amount"] for row in view["summary"]["kinds"]},
                "own_entries": len(view["own"]), "allowed_values": len(view["allowed"])}
    except Exception as e:  # noqa: BLE001 - the report is made without it
        return {"_error": type(e).__name__}


def _environment_probes() -> dict[str, Any]:
    """Port / worker / build-artifact / directory-permission facts.

    Reuses ``doctor``'s check list so the bundle and ``openprogram
    doctor`` can never disagree about what healthy means, then adds the
    filesystem details doctor has no reason to print.
    """
    from openprogram.host._platform.language import speaking
    from openprogram.operations.diagnostics.checks import run_checks
    from openprogram.state.paths import get_logs_dir, get_state_dir

    with speaking("en"):  # Whoever reads the report is not whoever asked for it.
        probes: dict[str, Any] = {"doctor_checks": run_checks()}

    import openprogram

    web_out = Path(openprogram.__file__).resolve().parents[1] / "apps" / "web" / "out"
    probes["web_build"] = {
        "path": str(web_out),
        "exists": web_out.is_dir(),
        "file_count": sum(1 for _ in web_out.rglob("*")) if web_out.is_dir() else 0,
    }

    dirs: dict[str, Any] = {}
    for label, path in (("state", get_state_dir()), ("logs", get_logs_dir())):
        if path.exists():
            dirs[label] = {
                "path": str(path),
                "mode": oct(path.stat().st_mode & 0o777),
                "writable": os.access(path, os.W_OK),
            }
        else:
            dirs[label] = {"path": str(path), "exists": False}
    probes["directories"] = dirs
    probes["request_redaction"] = _request_redaction()
    return probes


def build_bundle(output: Path, max_log_lines: int = 2000) -> list[str]:
    """Write the diagnostics zip; return the archive names inside it."""
    entries: list[tuple[str, str, str]] = []  # (arcname, content, source)

    entries.append((
        "version.json",
        json.dumps(_version_info(), indent=2),
        "importlib.metadata + platform",
    ))
    entries.append((
        "config.json",
        json.dumps(_config_snapshot(), indent=2),
        "config.json, credential values replaced",
    ))
    entries.append((
        "credentials.json",
        json.dumps(_credentials_report(), indent=2),
        "auth directory listing, no credential contents",
    ))
    entries.append((
        "environment.json",
        json.dumps(_environment_probes(), indent=2, default=str),
        "doctor checks + filesystem probes",
    ))
    for arcname, text in _log_excerpts(max_log_lines):
        entries.append((arcname, text, f"last {max_log_lines} lines, redacted"))
    entries = [(name, _without_home(content), source) for name, content, source in entries]

    manifest = {
        "generated": date.today().isoformat(),
        "redaction": (
            f"Credential-shaped values are replaced with {PLACEHOLDER!r}. "
            "Credential files are never included. The home directory is written as ~."
        ),
        "files": [
            {"name": name, "source": source, "bytes": len(content.encode("utf-8"))}
            for name, content, source in entries
        ],
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content, _ in entries:
            zf.writestr(name, content)
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))

    return [name for name, _, _ in entries] + ["manifest.json"]
