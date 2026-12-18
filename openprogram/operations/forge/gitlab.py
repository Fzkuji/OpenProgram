"""GitLab REST v4 client for MR pipelines, job trace logs, notes & commit statuses."""
from __future__ import annotations

import json
from typing import Any, Mapping
from urllib.parse import quote

from openprogram.operations.forge.common import (
    MAX_FORGE_LOG_BYTES,
    forge_http_request,
    resolve_installation_secret,
    scrub_forge_text,
)
from openprogram.state.secrets.vault import SecretVaultStore
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")

_GITLAB_STATUS_MAP = {
    "success": ("completed", "success"),
    "failed": ("completed", "failure"),
    "canceled": ("completed", "cancelled"),
    "skipped": ("completed", "skipped"),
    "running": ("in_progress", ""),
    "pending": ("queued", ""),
    "created": ("queued", ""),
}


class GitLabClient:
    """GitLab Merge Request & Pipeline automation client backed by ``SecretVaultStore``."""

    def __init__(
        self,
        installation: Mapping[str, Any],
        *,
        vault: SecretVaultStore | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.installation = dict(installation)
        self.workspace_id = str(self.installation.get("workspace_id") or "default")
        self.api_base = str(self.installation.get("api_base_url") or "https://gitlab.com/api/v4").rstrip("/")
        self._vault = vault
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        tok = resolve_installation_secret(self.installation, field="secret_ref_id", vault=self._vault)
        return {"PRIVATE-TOKEN": tok, "Accept": "application/json"}

    def _request_json(self, method: str, path: str, *, json_body: Any = None) -> Any:
        url = f"{self.api_base}{path}"
        status, body, _ = forge_http_request(
            method,
            url,
            headers=self._headers(),
            json_body=json_body,
            transport=self._transport,
        )
        if status < 200 or status >= 300:
            raise RuntimeError(f"GitLab API {method} {path} failed with HTTP {status}")
        return json.loads(body.decode("utf-8")) if body else {}

    def list_mr_pipeline_jobs(self, project_path: str, mr_iid: int) -> list[dict[str, Any]]:
        proj_enc = quote(str(project_path or "").strip(), safe="")
        pipelines = self._request_json("GET", f"/projects/{proj_enc}/merge_requests/{int(mr_iid)}/pipelines")
        if not isinstance(pipelines, list) or not pipelines:
            return []
        latest_id = pipelines[0].get("id")
        if not latest_id:
            return []
        raw_jobs = self._request_json("GET", f"/projects/{proj_enc}/pipelines/{quote(str(latest_id), safe='')}/jobs")
        checks: list[dict[str, Any]] = []
        for job in raw_jobs if isinstance(raw_jobs, list) else ():
            st_raw = str(job.get("status") or "").lower()
            st_norm, concl = _GITLAB_STATUS_MAP.get(st_raw, ("completed", st_raw or "failure"))
            checks.append({
                "job_id": job.get("id"),
                "name": str(job.get("name") or "gitlab-job"),
                "status": st_norm,
                "conclusion": concl,
                "summary": scrub_forge_text(str(job.get("failure_reason") or ""), workspace_id=self.workspace_id, max_chars=1024),
                "details_url": str(job.get("web_url") or ""),
            })
        return checks

    def fetch_job_trace(
        self,
        project_path: str,
        job_id: int | str,
        *,
        max_bytes: int = MAX_FORGE_LOG_BYTES,
    ) -> str:
        proj_enc = quote(str(project_path or "").strip(), safe="")
        url = f"{self.api_base}/projects/{proj_enc}/jobs/{quote(str(job_id), safe='')}/trace"
        status, body, _ = forge_http_request(
            "GET",
            url,
            headers=self._headers(),
            transport=self._transport,
            max_bytes=max_bytes,
        )
        if status < 200 or status >= 300:
            raise RuntimeError(f"GitLab job trace fetch failed with HTTP {status}")
        return scrub_forge_text(body.decode("utf-8", errors="replace"), workspace_id=self.workspace_id)

    def post_mr_note(self, project_path: str, mr_iid: int, body: str) -> dict[str, Any]:
        proj_enc = quote(str(project_path or "").strip(), safe="")
        clean_body = scrub_forge_text(body, workspace_id=self.workspace_id, max_chars=16_384)
        return self._request_json(
            "POST",
            f"/projects/{proj_enc}/merge_requests/{int(mr_iid)}/notes",
            json_body={"body": clean_body},
        )

    def set_commit_status(
        self,
        project_path: str,
        sha: str,
        *,
        state: str,
        name: str = "openprogram/watchdog",
        description: str = "",
        target_url: str | None = None,
    ) -> dict[str, Any]:
        proj_enc = quote(str(project_path or "").strip(), safe="")
        payload: dict[str, Any] = {
            "state": str(state),
            "name": str(name),
            "description": scrub_forge_text(description, workspace_id=self.workspace_id, max_chars=256),
        }
        if target_url:
            payload["target_url"] = str(target_url)
        return self._request_json(
            "POST",
            f"/projects/{proj_enc}/statuses/{quote(str(sha), safe='')}",
            json_body=payload,
        )

    def create_merge_request(
        self,
        project_path: str,
        *,
        title: str,
        source_branch: str,
        target_branch: str,
        description: str = "",
    ) -> dict[str, Any]:
        proj_enc = quote(str(project_path or "").strip(), safe="")
        return self._request_json(
            "POST",
            f"/projects/{proj_enc}/merge_requests",
            json_body={
                "source_branch": str(source_branch),
                "target_branch": str(target_branch),
                "title": scrub_forge_text(title, workspace_id=self.workspace_id, max_chars=256),
                "description": scrub_forge_text(description, workspace_id=self.workspace_id, max_chars=16_384),
            },
        )


__all__ = ["GitLabClient"]
