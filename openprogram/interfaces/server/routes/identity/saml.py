"""SAML 2.0 Service Provider REST routes: metadata, login redirect, ACS, and admin config."""
from __future__ import annotations

import asyncio
from urllib.parse import parse_qs

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from openprogram.interfaces.server.rbac import authorize_route_actor
from openprogram.interfaces.server.saml import (
    SAMLConfig,
    SAMLVerificationError,
    get_saml_config_store,
)


def _authorize_saml_admin(request: Request, org_id: str):
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    last_code = 403
    for scope in ("system:reload", "orgs:*"):
        actor, _session, err_code = authorize_route_actor(request, scope)
        if err_code == 0 and actor is not None:
            clean_org = org_id.strip()
            actor_org = str(actor.get("org_id") or "").strip()
            if actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
                if actor_org:
                    if actor_org != clean_org:
                        return None, JSONResponse({"error": "forbidden"}, status_code=403)
                elif "*" not in (actor.get("scopes") or ()):
                    return None, JSONResponse({"error": "forbidden"}, status_code=403)
            return actor, None
        if err_code == 401:
            return None, JSONResponse({"error": "unauthorized"}, status_code=401)
        last_code = err_code
    return None, JSONResponse({"error": "forbidden"}, status_code=last_code)


def register(app) -> None:
    @app.put("/api/auth/saml/{org_id}/config")
    async def upsert_saml_config(org_id: str, request: Request):
        _actor, err = _authorize_saml_admin(request, org_id)
        if err is not None:
            return err
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body_must_be_object"}, status_code=400)
        try:
            cfg = SAMLConfig.from_dict(org_id, body)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        store = get_saml_config_store()
        saved = await asyncio.to_thread(store.put_config, cfg)
        return JSONResponse({"config": saved.to_dict(redact_secrets=True)})

    @app.get("/api/auth/saml/{org_id}/config")
    async def get_saml_config(org_id: str, request: Request):
        _actor, err = _authorize_saml_admin(request, org_id)
        if err is not None:
            return err
        store = get_saml_config_store()
        cfg = await asyncio.to_thread(store.get_config, org_id)
        if cfg is None:
            return JSONResponse({"error": "saml_not_configured"}, status_code=404)
        return JSONResponse({"config": cfg.to_dict(redact_secrets=True)})

    @app.get("/api/auth/saml/{org_id}/metadata")
    async def get_saml_metadata(org_id: str):
        store = get_saml_config_store()
        cfg = await asyncio.to_thread(store.get_config, org_id)
        if cfg is None:
            return JSONResponse({"error": "saml_not_configured"}, status_code=404)
        xml = store.sp.build_sp_metadata(cfg)
        return Response(content=xml, media_type="application/samlmetadata+xml; charset=utf-8")

    @app.get("/api/auth/saml/{org_id}/login")
    async def saml_login(org_id: str, request: Request, relay_state: str | None = None, redirect: bool = False):
        store = get_saml_config_store()
        cfg = await asyncio.to_thread(store.get_config, org_id)
        if cfg is None:
            return JSONResponse({"error": "saml_not_configured"}, status_code=404)
        authn = store.sp.create_authn_request(cfg, relay_state=relay_state)
        if redirect:
            return RedirectResponse(url=authn["redirect_url"], status_code=302)
        return JSONResponse(
            {
                "org_id": cfg.org_id,
                "request_id": authn["request_id"],
                "redirect_url": authn["redirect_url"],
                "saml_request": authn["saml_request"],
            }
        )

    @app.post("/api/auth/saml/{org_id}/acs")
    async def saml_acs(org_id: str, request: Request):
        store = get_saml_config_store()
        cfg = await asyncio.to_thread(store.get_config, org_id)
        if cfg is None:
            return JSONResponse({"error": "saml_not_configured"}, status_code=404)
        content_type = (request.headers.get("content-type") or "").lower()
        raw_body = await request.body()
        saml_response = ""
        relay_state = ""
        if "application/json" in content_type:
            try:
                payload = await request.json()
            except Exception:
                return JSONResponse({"error": "invalid_json"}, status_code=400)
            if isinstance(payload, dict):
                saml_response = str(payload.get("saml_response") or payload.get("SAMLResponse") or "")
                relay_state = str(payload.get("relay_state") or payload.get("RelayState") or "")
        else:
            form = parse_qs(raw_body.decode("utf-8", errors="replace"), keep_blank_values=True)
            saml_response = (form.get("SAMLResponse") or form.get("saml_response") or [""])[0]
            relay_state = (form.get("RelayState") or form.get("relay_state") or [""])[0]

        try:
            authority = await asyncio.to_thread(store.sp.verify_response, cfg, saml_response)
        except SAMLVerificationError as exc:
            from openprogram.state.safeguards.dlp import get_anomaly_detector

            get_anomaly_detector().record_event(f"saml:{org_id}", kind="saml_acs", auth_failed=True)
            return JSONResponse({"error": str(exc)}, status_code=401)
        token = store.sp.mint_session_token(authority, ttl_s=cfg.session_ttl_s)
        return JSONResponse(
            {
                "authenticated": True,
                "token": token,
                "authority": authority,
                "relay_state": relay_state,
            }
        )


__all__ = ["register"]
