# `openprogram/models/providers/`

> pi_ai — Unified LLM API

## Overview

Python mirror of @mariozechner/pi-ai.

Provider detection is :func:`detect_provider`. Building a Runtime is the
runtime layer's (``openprogram.runtime.agent.runtime.factory.create_runtime``,
with the provider-specific classes in
``openprogram.runtime.agent.provider_runtimes``); the provider packages
here hold only model, auth and wire code.

## Files in this directory

- **`charges.py`** — What a model call really cost the owner
- **`structured_output.py`** — Strict JSON Schema output normalization and local validation
- **`types.py`** — Core type definitions
- **`usage_port.py`** — What the provider call path tells usage metering, and asks of it

## Sub-packages

- **`adapters/`** — Per-provider adapters: one directory per provider, each with a ``provider.json``
- **`catalog/`** — Which providers and models exist and are enabled
- **`failures/`** — Classifying a failed provider request and mending it or failing it
- **`http_transport/`** — HTTP transport shared by the provider adapters: clients, the process's
- **`oauth/`** — OAuth credential management for AI providers
- **`recording/`** — Record, replay and capture provider requests
- **`request_hygiene/`** — What a request is cleaned of before it leaves: secrets and email
- **`schema/`** — Tool-schema normalization across providers
- **`settings/`** — How a provider call is configured
- **`shared/`** — Shared helpers used by multiple provider stream implementations
- **`streaming/`** — The provider call path
- **`streams/`** — The event stream of one provider response: the stream itself, its

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
