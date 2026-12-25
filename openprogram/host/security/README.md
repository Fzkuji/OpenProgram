# `openprogram/host/security/`

> Runtime-owned security policy: outbound network access, the owner's outbound URL settings, proxy routing and credential masking.

## Files in this directory

- **`backend_endpoint.py`** — Reaching the active Web backend from a client process
- **`credential_mask.py`** — The one masked shape every surface shows for a stored credential
- **`git_host_http.py`** — One request to the API of a GitLab server
- **`http_proxy.py`** — Proxy configuration diagnostics for explicit policy-proxy setup
- **`outbound_settings.py`** — The owner's outbound URL policy as stored in ``config.json``
- **`remote_access.py`** — Where other devices reach this computer's OpenProgram: the local network and anywhere
- **`runtime_http_audit.py`** — Shared Runtime HTTP denial audit and fail-closed source inventory
- **`runtime_http_source.py`** — What one Python source says of its Runtime HTTP: the raw transports it calls, the
- **`safe_http.py`** — Consumer declarations and peer-constrained Runtime HTTP clients
- **`safe_http_network.py`** — Network backends that only connect to the addresses a URL decision resolved
- **`url_policy.py`** — Pure URL normalization and address policy for Runtime-owned HTTP
- **`ways_in.py`** — The addresses at which other devices reach this computer now
- **`webhook_signatures.py`** — Multi-provider inbound webhook signature verification helpers
- **`websocket_proxy.py`** — WebSockets dialled through an HTTP proxy, when the proxy or the far end gives up

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
