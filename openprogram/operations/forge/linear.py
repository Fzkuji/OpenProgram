"""Linear GraphQL client for autonomous issue sync, state transitions & redacted comment updates."""
from __future__ import annotations

import json
from typing import Any, Mapping

from openprogram.operations.forge.common import (
    forge_http_request,
    resolve_installation_secret,
    scrub_forge_text,
)
from openprogram.state.secrets.vault import SecretVaultStore
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")

_GET_ISSUE_QUERY = """
query IssueDetails($id: String!) {
  issue(id: $id) {
    id
    identifier
    title
    description
    url
    state { id name type }
  }
}
"""

_CREATE_COMMENT_MUTATION = """
mutation IssueCommentCreate($issueId: String!, $body: String!) {
  commentCreate(input: { issueId: $issueId, body: $body }) {
    success
    comment { id body }
  }
}
"""

_UPDATE_STATE_MUTATION = """
mutation IssueUpdateState($id: String!, $stateId: String!) {
  issueUpdate(id: $id, input: { stateId: $stateId }) {
    success
    issue { id state { id name } }
  }
}
"""


class LinearClient:
    """Linear GraphQL issue synchronization client."""

    def __init__(
        self,
        installation: Mapping[str, Any],
        *,
        vault: SecretVaultStore | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.installation = dict(installation)
        self.workspace_id = str(self.installation.get("workspace_id") or "default")
        self.api_base = str(self.installation.get("api_base_url") or "https://api.linear.app/graphql").rstrip("/")
        self._vault = vault
        self._transport = transport

    def _graphql(self, query: str, variables: Mapping[str, Any]) -> dict[str, Any]:
        tok = resolve_installation_secret(self.installation, field="secret_ref_id", vault=self._vault)
        auth_header = tok if tok.lower().startswith("bearer ") else tok
        status, body, _ = forge_http_request(
            "POST",
            self.api_base,
            headers={"Authorization": auth_header, "Content-Type": "application/json"},
            json_body={"query": query, "variables": dict(variables)},
            transport=self._transport,
        )
        if status < 200 or status >= 300:
            raise RuntimeError(f"Linear GraphQL request failed with HTTP {status}")
        payload = json.loads(body.decode("utf-8"))
        if payload.get("errors"):
            raise RuntimeError(f"Linear GraphQL errors: {payload['errors']}")
        return dict(payload.get("data") or {})

    def get_issue(self, issue_id: str) -> dict[str, Any]:
        data = self._graphql(_GET_ISSUE_QUERY, {"id": str(issue_id)})
        issue = data.get("issue")
        if not isinstance(issue, Mapping):
            raise FileNotFoundError(f"Linear issue {issue_id!r} not found")
        return {
            "id": str(issue.get("id") or issue_id),
            "identifier": str(issue.get("identifier") or issue_id),
            "title": scrub_forge_text(str(issue.get("title") or ""), workspace_id=self.workspace_id, max_chars=512),
            "description": scrub_forge_text(
                str(issue.get("description") or ""),
                workspace_id=self.workspace_id,
                max_chars=8192,
            ),
            "url": str(issue.get("url") or ""),
            "state": dict(issue.get("state") or {}),
        }

    def post_issue_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        clean_body = scrub_forge_text(body, workspace_id=self.workspace_id, max_chars=16_384)
        data = self._graphql(_CREATE_COMMENT_MUTATION, {"issueId": str(issue_id), "body": clean_body})
        return dict(data.get("commentCreate") or {})

    def update_issue_state(self, issue_id: str, state_id: str) -> dict[str, Any]:
        data = self._graphql(_UPDATE_STATE_MUTATION, {"id": str(issue_id), "stateId": str(state_id)})
        return dict(data.get("issueUpdate") or {})


__all__ = ["LinearClient"]
