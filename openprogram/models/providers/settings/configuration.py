"""
Shared provider configuration framework.

Each provider declares a list of configuration steps (check_cli, check_auth,
select_model, save, ...) as callables. Both the CLI wizard
(`openprogram setup --menu`) and the WebUI wizard modal consume this same
schema, so configuration logic lives in one place.

Step contract:
    fn(context: dict) -> dict with:
        status:     "ok" | "needs_input" | "error"
        message:    human-readable status / instruction
        data:       optional payload (detected email, model options, ...)
        fix:        optional — shell command the user can run to resolve
        input_key:  optional — for "needs_input", the ctx key to populate
        options:    optional — for "needs_input", list of [(value, desc), ...]

The `context` dict is mutable: caller (CLI or WebUI) writes user input
into it between steps, and step functions write their detection results
into it.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
from pathlib import Path

from openprogram.host._platform.language import Both, said, tr
from openprogram.state.files.text_encoding import read_text


# ---------------------------------------------------------------------------
# Codex configuration steps
# ---------------------------------------------------------------------------

_CODEX_MODELS = [
    ("gpt-5.5-mini", "fast & cheap — default", "速度快、价格低，默认"),
    ("gpt-5.5", "balanced", "均衡"),
    ("gpt-5.5-pro", "best reasoning, slow & expensive", "推理最强，速度慢、价格高"),
]


def _decode_codex_jwt_email(access_token: str) -> str | None:
    """JWT payload → email from 'https://api.openai.com/profile'.

    Best-effort: returns None on any parse error. Matches the logic in
    OpenClaw's openai-codex-auth-identity.ts (decodeCodexJwtPayload +
    resolveCodexAuthIdentity).
    """
    parts = access_token.split(".")
    if len(parts) != 3:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
        profile = payload.get("https://api.openai.com/profile") or {}
        email = profile.get("email")
        if isinstance(email, str) and email.strip():
            return email.strip()
    except Exception:
        return None
    return None


def _codex_home() -> Path:
    """Honors $CODEX_HOME, defaults to ~/.codex (matches Codex CLI itself)."""
    configured = os.environ.get("CODEX_HOME", "").strip()
    if not configured:
        return Path.home() / ".codex"
    if configured == "~":
        return Path.home()
    if configured.startswith("~/"):
        return Path.home() / configured[2:]
    return Path(configured).resolve()


def _codex_check_cli(ctx: dict) -> dict:
    path = shutil.which("codex")
    if not path:
        return {
            "status": "error",
            "message": tr("Codex CLI not found on PATH.", "在 PATH 中找不到 Codex CLI。"),
            "fix": "npm install -g @openai/codex",
        }
    ctx["cli_path"] = path
    return {"status": "ok", "message": tr(f"Codex CLI found at {path}", f"已找到 Codex CLI：{path}")}


def _codex_check_auth(ctx: dict) -> dict:
    auth_path = _codex_home() / "auth.json"
    if not auth_path.exists():
        return {
            "status": "error",
            "message": tr("Codex CLI is not logged in.", "Codex CLI 没有登录。"),
            "fix": "codex login --device-auth",
        }
    try:
        data = json.loads(read_text(auth_path))
    except (OSError, ValueError) as e:
        return {"status": "error", "message": tr(f"Cannot read {auth_path}: {e}", f"无法读取 {auth_path}：{e}")}

    if data.get("auth_mode") != "chatgpt":
        return {
            "status": "error",
            "message": (
                tr(f"auth_mode is {data.get('auth_mode')!r}, need 'chatgpt'. "
                   "Re-login with device auth to use your ChatGPT subscription.",
                   f"auth_mode 是 {data.get('auth_mode')!r}，需要 'chatgpt'。请用设备代码重新登录，以使用 ChatGPT 订阅。")
            ),
            "fix": "codex login --device-auth",
        }

    tokens = data.get("tokens") or {}
    access = tokens.get("access_token")
    if not isinstance(access, str) or not access.strip():
        return {"status": "error", "message": tr("No access_token in auth.json.", "auth.json 中没有 access_token。")}

    email = _decode_codex_jwt_email(access)
    ctx["auth_path"] = str(auth_path)
    ctx["email"] = email
    ctx["account_id"] = tokens.get("account_id")
    return {
        "status": "ok",
        "message": tr(f"Codex logged in as {email or '(account email unavailable)'}",
                      f"Codex 登录的账号：{email or '（无法读取邮箱）'}"),
        "data": {"email": email, "account_id": ctx["account_id"]},
    }


def _codex_select_model(ctx: dict) -> dict:
    if ctx.get("model"):
        return {"status": "ok", "message": tr(f"Model: {ctx['model']}", f"模型：{ctx['model']}")}
    return {
        "status": "needs_input",
        "message": tr("Pick the default Codex model:", "选择默认的 Codex 模型："),
        "input_key": "model",
        "options": [{"value": v, "desc": tr(d, zh)} for v, d, zh in _CODEX_MODELS],
        "default": _CODEX_MODELS[0][0],
    }


def _codex_save(ctx: dict) -> dict:
    from openprogram.models.providers.catalog.last_used import record_last_used_model

    model = ctx.get("model") or _CODEX_MODELS[0][0]
    record_last_used_model("openai-codex", model)
    return {
        "status": "ok",
        "message": tr(f"New chats start on openai-codex/{model} until you pick another model.",
                      f"新对话使用 openai-codex/{model}，直到你选择其他模型。"),
    }


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

PROVIDER_CONFIG: dict[str, dict] = {
    "openai-codex": {
        "label": "ChatGPT Codex (OAuth)",
        "type": "cli-oauth",
        "description": (
            Both("Use your ChatGPT Plus/Pro/Business subscription via the Codex CLI. "
                 "Requires `codex` on PATH and a one-time `codex login --device-auth`.",
                 "通过 Codex CLI 使用 ChatGPT Plus/Pro/Business 订阅。需要 PATH 中有 codex，并运行一次 codex login --device-auth。")
        ),
        "steps": [
            {"id": "check_cli",    "label": "Check codex CLI installed", "run": _codex_check_cli},
            {"id": "check_auth",   "label": "Verify codex login",        "run": _codex_check_auth},
            {"id": "select_model", "label": "Choose default model",      "run": _codex_select_model},
            {"id": "save",         "label": "Save configuration",        "run": _codex_save},
        ],
    },
}


def list_providers() -> list[dict]:
    """Metadata for every configurable provider (for menu UIs)."""
    return [
        {
            "id": pid,
            "label": entry["label"],
            "type": entry["type"],
            "description": said(entry.get("description", "")),
            "step_ids": [s["id"] for s in entry["steps"]],
        }
        for pid, entry in PROVIDER_CONFIG.items()
    ]


def get_provider(provider: str) -> dict | None:
    entry = PROVIDER_CONFIG.get(provider)
    return entry and {**entry, "description": said(entry.get("description", ""))}


def run_step(provider: str, step_id: str, context: dict) -> dict:
    """Execute one step by id. Returns the step's result dict."""
    entry = PROVIDER_CONFIG.get(provider)
    if entry is None:
        return {"status": "error", "message": tr(f"Unknown provider: {provider}", f"没有服务商：{provider}")}
    for step in entry["steps"]:
        if step["id"] == step_id:
            try:
                return step["run"](context)
            except Exception as e:
                return {"status": "error", "message": tr(f"Step crashed: {e}", f"步骤运行出错：{e}")}
    return {"status": "error", "message": tr(f"Unknown step: {step_id}", f"没有步骤：{step_id}")}
