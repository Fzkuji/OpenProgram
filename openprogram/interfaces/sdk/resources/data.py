"""Data: files, batches, swarms, memories, playbooks and code search."""
from __future__ import annotations

from typing import Any

from openprogram.interfaces.sdk.resources._base import Resource, _quote


class AsyncFiles(Resource):
    """Uploaded files."""

    async def upload(
        self,
        filename: str,
        *,
        content: str | bytes | None = None,
        content_base64: str | None = None,
        purpose: str = "user_data",
        mime_type: str | None = None,
    ) -> dict[str, Any]:
        """Upload a tenant-scoped file via ``POST /v1/files``."""
        import base64 as _base64

        body: dict[str, Any] = {"filename": str(filename), "purpose": str(purpose)}
        if mime_type is not None:
            body["mime_type"] = mime_type
        if content_base64 is not None:
            body["content_base64"] = content_base64
        elif isinstance(content, (bytes, bytearray)):
            body["content_base64"] = _base64.b64encode(bytes(content)).decode("ascii")
        else:
            body["content"] = str(content or "")
        connection = await self._connected()
        res = await connection.http("POST", "/v1/files", body=body)
        return res if isinstance(res, dict) else {}

    async def list(
        self,
        *,
        purpose: str | None = None,
        limit: int = 100,
        after: str | None = None,
    ) -> dict[str, Any]:
        """List uploaded files via ``GET /v1/files``."""
        params = [f"limit={int(limit)}"]
        if purpose:
            params.append(f"purpose={_quote(purpose)}")
        if after:
            params.append(f"after={_quote(after)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/files?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def get(self, file_id: str) -> dict[str, Any]:
        """Retrieve file metadata via ``GET /v1/files/{file_id}``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/files/{_quote(file_id)}")
        return res if isinstance(res, dict) else {}

    async def get_content(self, file_id: str) -> Any:
        """Download file content via ``GET /v1/files/{file_id}/content``."""
        connection = await self._connected()
        return await connection.http("GET", f"/v1/files/{_quote(file_id)}/content")

    async def delete(self, file_id: str) -> dict[str, Any]:
        """Delete a file via ``DELETE /v1/files/{file_id}``."""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/v1/files/{_quote(file_id)}")
        return res if isinstance(res, dict) else {}


class AsyncBatches(Resource):
    """Batches of model requests."""

    async def create(
        self,
        input_file_id: str,
        endpoint: str,
        *,
        completion_window: str = "24h",
        metadata: dict[str, Any] | None = None,
        execute_immediately: bool = True,
    ) -> dict[str, Any]:
        """Create and optionally execute a batch job via ``POST /v1/batches``."""
        body: dict[str, Any] = {
            "input_file_id": input_file_id,
            "endpoint": endpoint,
            "completion_window": completion_window,
            "execute_immediately": bool(execute_immediately),
        }
        if metadata is not None:
            body["metadata"] = metadata
        connection = await self._connected()
        res = await connection.http("POST", "/v1/batches", body=body)
        return res if isinstance(res, dict) else {}

    async def list(self, *, limit: int = 20, after: str | None = None) -> dict[str, Any]:
        """List batch jobs via ``GET /v1/batches``."""
        params = [f"limit={int(limit)}"]
        if after:
            params.append(f"after={_quote(after)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/batches?{'&'.join(params)}")
        return res if isinstance(res, dict) else {}

    async def get(self, batch_id: str) -> dict[str, Any]:
        """Retrieve a batch job via ``GET /v1/batches/{batch_id}``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/batches/{_quote(batch_id)}")
        return res if isinstance(res, dict) else {}

    async def cancel(self, batch_id: str) -> dict[str, Any]:
        """Cancel a batch job via ``POST /v1/batches/{batch_id}/cancel``."""
        connection = await self._connected()
        res = await connection.http("POST", f"/v1/batches/{_quote(batch_id)}/cancel", body={})
        return res if isinstance(res, dict) else {}


class AsyncSwarms(Resource):
    """Swarms of Agents working on one goal."""

    async def create(
        self,
        tasks: list[dict[str, Any]],
        *,
        project_id: str = "default",
        session_id: str | None = None,
        max_concurrency: int = 4,
        total_budget_usd: float | None = None,
        auto_merge: bool = False,
        source_repo: str | None = None,
        base_ref: str = "HEAD",
        integration_branch: str | None = None,
    ) -> dict[str, Any]:
        """Create and enqueue a distributed multi-agent DAG swarm."""
        connection = await self._connected()
        body: dict[str, Any] = {
            "project_id": project_id,
            "tasks": list(tasks),
            "max_concurrency": max_concurrency,
            "auto_merge": auto_merge,
            "base_ref": base_ref,
        }
        if session_id is not None:
            body["session_id"] = session_id
        if total_budget_usd is not None:
            body["total_budget_usd"] = total_budget_usd
        if source_repo is not None:
            body["source_repo"] = source_repo
        if integration_branch is not None:
            body["integration_branch"] = integration_branch
        res = await connection.http("POST", "/api/swarms", body=body)
        return res if isinstance(res, dict) else {}

    async def list(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List distributed swarm runs visible to the caller."""
        connection = await self._connected()
        suffix = f"?workspace_id={_quote(workspace_id)}" if workspace_id else ""
        res = await connection.http("GET", f"/api/swarms{suffix}")
        return list(res.get("swarms") or []) if isinstance(res, dict) else []

    async def get(self, swarm_id: str) -> dict[str, Any]:
        """Fetch one distributed swarm run by ID."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/swarms/{_quote(swarm_id)}")
        return res if isinstance(res, dict) else {}

    async def cancel(self, swarm_id: str) -> dict[str, Any]:
        """Cancel a queued or running distributed swarm."""
        connection = await self._connected()
        res = await connection.http("POST", f"/api/swarms/{_quote(swarm_id)}/cancel", body={})
        return res if isinstance(res, dict) else {}


class AsyncMemories(Resource):
    """Long-term memories and their graph."""

    async def add(
        self,
        content: str,
        *,
        workspace_id: str = "default",
        user_id: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        memory_type: str = "semantic",
        tags: list[str] | tuple[str, ...] = (),
        metadata: dict[str, Any] | None = None,
        valid_at: float | None = None,
        supersedes_memory_id: str | None = None,
        triples: list[Any] | None = None,
        sync_mesh: bool = False,
    ) -> dict[str, Any]:
        """Add a bi-temporal memory and extract knowledge-graph facts."""
        body: dict[str, Any] = {
            "content": content,
            "workspace_id": workspace_id,
            "memory_type": memory_type,
            "tags": list(tags),
            "sync_mesh": bool(sync_mesh),
        }
        if user_id:
            body["user_id"] = user_id
        if agent_id:
            body["agent_id"] = agent_id
        if session_id:
            body["session_id"] = session_id
        if project_id:
            body["project_id"] = project_id
        if metadata is not None:
            body["metadata"] = dict(metadata)
        if valid_at is not None:
            body["valid_at"] = float(valid_at)
        if supersedes_memory_id:
            body["supersedes_memory_id"] = supersedes_memory_id
        if triples is not None:
            body["triples"] = list(triples)
        connection = await self._connected()
        res = await connection.http("POST", "/v1/memories", body=body)
        return res if isinstance(res, dict) else {}

    async def list(
        self,
        *,
        workspace_id: str = "default",
        user_id: str | None = None,
        memory_type: str | None = None,
        include_invalid: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List memories in the bi-temporal knowledge graph."""
        import urllib.parse

        params: dict[str, str] = {
            "workspace_id": workspace_id,
            "include_invalid": "true" if include_invalid else "false",
            "limit": str(int(limit)),
        }
        if user_id:
            params["user_id"] = user_id
        if memory_type:
            params["memory_type"] = memory_type
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/memories?{urllib.parse.urlencode(params)}")
        return list(res["memories"]) if isinstance(res, dict) and isinstance(res.get("memories"), list) else []

    async def get(self, memory_id: str) -> dict[str, Any]:
        """Fetch a single memory with its entities, bi-temporal edges, and history."""
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/memories/{_quote(memory_id)}")
        return res if isinstance(res, dict) else {}

    async def update(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        tags: list[str] | tuple[str, ...] | None = None,
        metadata: dict[str, Any] | None = None,
        invalid_at: float | None = None,
    ) -> dict[str, Any]:
        """Update a memory's content, tags, metadata, or bi-temporal validity window."""
        body: dict[str, Any] = {}
        if content is not None:
            body["content"] = content
        if tags is not None:
            body["tags"] = list(tags)
        if metadata is not None:
            body["metadata"] = dict(metadata)
        if invalid_at is not None:
            body["invalid_at"] = float(invalid_at)
        connection = await self._connected()
        res = await connection.http("PATCH", f"/v1/memories/{_quote(memory_id)}", body=body)
        return res if isinstance(res, dict) else {}

    async def delete(self, memory_id: str, *, hard: bool = False) -> dict[str, Any]:
        """Soft- or hard-delete a memory from the knowledge graph."""
        q = "?hard=true" if hard else ""
        connection = await self._connected()
        res = await connection.http("DELETE", f"/v1/memories/{_quote(memory_id)}{q}")
        return res if isinstance(res, dict) else {}

    async def search(
        self,
        query: str,
        *,
        workspace_id: str = "default",
        user_id: str | None = None,
        valid_at: float | None = None,
        as_of_recorded_at: float | None = None,
        top_k: int = 10,
        graph_hops: int = 2,
    ) -> list[dict[str, Any]]:
        """Execute 4-way RRF hybrid lexical + vector + graph + temporal memory search."""
        body: dict[str, Any] = {
            "query": query,
            "workspace_id": workspace_id,
            "top_k": int(top_k),
            "graph_hops": int(graph_hops),
        }
        if user_id:
            body["user_id"] = user_id
        if valid_at is not None:
            body["valid_at"] = float(valid_at)
        if as_of_recorded_at is not None:
            body["as_of_recorded_at"] = float(as_of_recorded_at)
        connection = await self._connected()
        res = await connection.http("POST", "/v1/memories/search", body=body)
        return list(res["hits"]) if isinstance(res, dict) and isinstance(res.get("hits"), list) else []

    async def query_graph(
        self,
        *,
        workspace_id: str = "default",
        entity: str | None = None,
        relation: str | None = None,
        valid_at: float | None = None,
        as_of_recorded_at: float | None = None,
        hops: int = 2,
        include_invalid: bool = False,
    ) -> dict[str, Any]:
        """Time-travel query across entities and bi-temporal knowledge graph edges."""
        import urllib.parse

        params: dict[str, str] = {
            "workspace_id": workspace_id,
            "hops": str(int(hops)),
            "include_invalid": "true" if include_invalid else "false",
        }
        if entity:
            params["entity"] = entity
        if relation:
            params["relation"] = relation
        if valid_at is not None:
            params["valid_at"] = str(float(valid_at))
        if as_of_recorded_at is not None:
            params["as_of_recorded_at"] = str(float(as_of_recorded_at))
        connection = await self._connected()
        res = await connection.http("GET", f"/v1/memories/graph?{urllib.parse.urlencode(params)}")
        return res if isinstance(res, dict) else {}

    async def consolidate(
        self,
        *,
        workspace_id: str = "default",
        similarity_threshold: float = 0.88,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Deduplicate and consolidate overlapping memories in a workspace."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/v1/memories/consolidate",
            body={
                "workspace_id": workspace_id,
                "similarity_threshold": float(similarity_threshold),
                "dry_run": bool(dry_run),
            },
        )
        return res if isinstance(res, dict) else {}


class AsyncPlaybooks(Resource):
    """Playbooks distilled from successful runs."""

    async def distill(
        self,
        *,
        search_id: str | None = None,
        execution_id: str | None = None,
        title: str | None = None,
        prompt: str = "",
        steps: list[dict[str, Any]] | None = None,
        preconditions: list[str] | tuple[str, ...] = (),
        verification_contract: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Distill a reusable playbook from a speculative search, durable trajectory, or explicit steps."""
        body: dict[str, Any] = {}
        if search_id:
            body["search_id"] = search_id
        if execution_id:
            body["execution_id"] = execution_id
        if title:
            body["title"] = title
        if prompt:
            body["prompt"] = prompt
        if steps is not None:
            body["steps"] = list(steps)
        if preconditions:
            body["preconditions"] = list(preconditions)
        if verification_contract is not None:
            body["verification_contract"] = dict(verification_contract)
        connection = await self._connected()
        res = await connection.http("POST", "/api/playbooks/distill", body=body)
        return res if isinstance(res, dict) else {}

    async def list(
        self,
        *,
        status: str | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List or semantically search distilled playbooks."""
        import urllib.parse

        params = [f"limit={max(1, int(limit))}"]
        if status:
            params.append(f"status={urllib.parse.quote(status, safe='')}")
        if query:
            params.append(f"query={urllib.parse.quote(query, safe='')}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/playbooks?{'&'.join(params)}")
        return list(res["playbooks"]) if isinstance(res, dict) and isinstance(res.get("playbooks"), list) else []

    async def get(self, playbook_id: str) -> dict[str, Any]:
        """Fetch a single distilled playbook and rendered skill markdown."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("GET", f"/api/playbooks/{urllib.parse.quote(playbook_id, safe='')}")
        return res if isinstance(res, dict) else {}

    async def promote(
        self,
        playbook_id: str,
        *,
        baseline_passed: list[bool] | tuple[bool, ...] = (),
        candidate_passed: list[bool] | tuple[bool, ...] = (),
        baseline_scores: list[float] | None = None,
        candidate_scores: list[float] | None = None,
        min_pass_rate: float = 0.7,
        require_improvement: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Promote a distilled playbook through statistical evaluation gates."""
        import urllib.parse

        body: dict[str, Any] = {
            "baseline_passed": [bool(x) for x in baseline_passed],
            "candidate_passed": [bool(x) for x in candidate_passed],
            "min_pass_rate": float(min_pass_rate),
            "require_improvement": bool(require_improvement),
            "force": bool(force),
        }
        if baseline_scores is not None:
            body["baseline_scores"] = list(baseline_scores)
        if candidate_scores is not None:
            body["candidate_scores"] = list(candidate_scores)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/playbooks/{urllib.parse.quote(playbook_id, safe='')}/promote",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def record_execution(
        self,
        playbook_id: str,
        *,
        outcome: str = "success",
        score: float = 1.0,
        cost_usd: float = 0.0,
        latency_ms: float = 0.0,
        session_id: str | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        """Record an empirical execution episode for a distilled playbook."""
        import urllib.parse

        body: dict[str, Any] = {
            "outcome": outcome,
            "score": float(score),
            "cost_usd": float(cost_usd),
            "latency_ms": float(latency_ms),
            "notes": notes,
        }
        if session_id is not None:
            body["session_id"] = session_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/playbooks/{urllib.parse.quote(playbook_id, safe='')}/executions",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def get_telemetry(self, playbook_id: str, *, limit: int = 50) -> dict[str, Any]:
        """Retrieve success rate, cost, latency & recent executions for a playbook."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "GET",
            f"/api/playbooks/{urllib.parse.quote(playbook_id, safe='')}/telemetry?limit={max(1, int(limit))}",
        )
        return res if isinstance(res, dict) else {}

    async def delete(self, playbook_id: str) -> dict[str, Any]:
        """Delete a distilled playbook and its execution telemetry."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http("DELETE", f"/api/playbooks/{urllib.parse.quote(playbook_id, safe='')}")
        return res if isinstance(res, dict) else {}


class AsyncCode(Resource):
    """Search over indexed code."""

    async def search(
        self,
        query: str,
        *,
        root: str | None = None,
        kind: str | None = None,
        limit: int = 20,
        focus_paths: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Search indexed symbols semantically with fused BM25 + PageRank + embedding RRF."""
        body: dict[str, Any] = {"query": query, "limit": int(limit)}
        if root is not None:
            body["root"] = root
        if kind is not None:
            body["kind"] = kind
        if focus_paths is not None:
            body["focus_paths"] = list(focus_paths)
        connection = await self._connected()
        res = await connection.http("POST", "/api/code/semantic-search", body=body)
        return res if isinstance(res, dict) else {}


__all__ = ["AsyncBatches", "AsyncCode", "AsyncFiles", "AsyncMemories", "AsyncPlaybooks", "AsyncSwarms"]
