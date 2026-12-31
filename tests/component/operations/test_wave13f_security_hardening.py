"""What a limited caller may do in one workspace, keys of a key service, and files of the compatible API."""

from __future__ import annotations

from pathlib import Path
import urllib.request

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import authorize_ws_action
from openprogram.interfaces.server.routes import openai_compatible as _routes_openai
from openprogram.interfaces.server.routes import openai_files_batches as _routes_files
from openprogram.interfaces.server.routes.settings import system as _routes_system
from openprogram.runtime.verification.gates import _git_changed_worktree_paths
from openprogram.state.api_batches import BatchJobStore, reset_batch_job_store
from openprogram.state.api_files import ApiFileStore, reset_api_file_store
from openprogram.state.authority import SCOPED_SPEAKER_KINDS, is_scoped_principal
from openprogram.state.secrets.envelope import (
    BYOKKeyManager,
    EnvelopeDecryptionError,
    KMSError,
    LocalKMSProvider,
    VaultTransitKMSProvider,
    resolve_keyring,
    rotate_master_key,
)
from tests.support.state_backend import own_state_backend  # noqa: F401
from tests.component.operations.limited_sign_in import limited_sign_in  # noqa: F401


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


def test_a_limited_viewer_changes_nothing_and_reads_its_own_workspace():
    assert "oauth_client" in SCOPED_SPEAKER_KINDS
    viewer = {
        "speaker_kind": "oauth_client",
        "speaker_id": "client-1",
        "speaker_display": "oauth:client-1",
        "principal_id": "client-1",
        "authority_tier": "paired",
        "interaction": "non-interactive",
        "role": "viewer",
        "scopes": ["read:*", "chat:read"],
        "workspace_id": "ws-alpha",
    }
    assert is_scoped_principal(viewer) is True

    ok_read, _ = authorize_ws_action({"state": {"authority": viewer}}, "get_config")
    ok_admin, reason = authorize_ws_action({"state": {"authority": viewer}}, "set_setting")
    assert ok_read is True
    assert ok_admin is False
    assert "system:reload" in (reason or "")

    # A caller of ws-alpha cannot access ws-beta conversation
    assert (
        _routes_openai._conversation_allowed_for_actor(
            "conv-beta", {"workspace_id": "ws-beta"}, viewer
        )
        is False
    )
    assert (
        _routes_openai._conversation_allowed_for_actor(
            "conv-alpha", {"workspace_id": "ws-alpha"}, viewer
        )
        is True
    )


def test_a_base_branch_that_reads_as_an_option_names_no_files(tmp_path):
    assert _git_changed_worktree_paths(tmp_path, base_branch="--output=/tmp/pwn") == []


@pytest.mark.usefixtures("own_state_backend")
def test_byok_vault_keyring_and_v1_files_isolation(tmp_path, monkeypatch, limited_sign_in):  # noqa: F811
    state = _isolate_home(tmp_path, monkeypatch)
    reset_api_file_store()
    reset_batch_job_store()

    try:
        # 1) VaultTransitKMSProvider key_id traversal & redirect blocking (without threads)
        vp = VaultTransitKMSProvider(vault_addr="https://vault.example.test:8200", token="vtok")
        with pytest.raises(KMSError, match="invalid Vault Transit key_id"):
            vp.generate_data_key("../secret/data/keys")

        def _fake_build_opener(*handlers):
            redirect_handler = next(
                (h for h in handlers if isinstance(h, urllib.request.HTTPRedirectHandler)),
                None,
            )
            assert redirect_handler is not None

            class _FakeOpener:
                def open(self, req, timeout=None):  # noqa: ARG002
                    return redirect_handler.redirect_request(
                        req, None, 302, "Found", {"Location": "http://127.0.0.1:9/steal"}, "http://127.0.0.1:9/steal"
                    )

            return _FakeOpener()

        with monkeypatch.context() as mc:
            mc.setattr(urllib.request, "build_opener", _fake_build_opener)
            with pytest.raises(KMSError, match="redirects are forbidden"):
                vp.generate_data_key("good-key")

        # 2) BYOKKeyManager untrusted kms_key_id rejection & resolve_keyring post-rotation env behavior
        kms = LocalKMSProvider(state_dir=state)
        byok = BYOKKeyManager(kms_provider=kms, state_dir=state)
        byok.register_org_key("org-1", "key-v1")
        env = byok.encrypt_for_org("org-1", b"secret-bytes")
        forged_env = {**env, "kms_key_id": "attacker-key"}
        with pytest.raises(EnvelopeDecryptionError, match="untrusted BYOK kms_key_id"):
            byok.decrypt_for_org("org-1", forged_env)

        monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "11" * 32)
        _, new_kid = rotate_master_key(state_dir=state)
        active_kid, _ = resolve_keyring(state_dir=state)
        assert active_kid == new_kid

        # 3) _actor_workspace_id never returns None for scoped principal; expired files hidden; /v1/files size guard; /api/system/workers redacts host/pid
        assert _routes_openai._actor_workspace_id({"speaker_kind": "oauth_client", "scopes": ["chat:read"]}) == "default"
        fstore = ApiFileStore(db_path=state / "f.sqlite", blobs_dir=state / "blobs")
        bstore = BatchJobStore(db_path=state / "b.sqlite")
        try:
            exp_rec = fstore.create_file("old.txt", b"old", workspace_id="ws-1", expires_at=1)
            assert fstore.get_file(exp_rec["id"], workspace_id="ws-1") is None
            assert fstore.list_files(workspace_id="ws-1") == []

            ok_rec = fstore.create_file(
                "in.jsonl",
                b'{"custom_id":"1","method":"POST","url":"/v1/responses","body":{"input":"hi"}}\n',
                purpose="batch",
                workspace_id="ws-1",
            )
            batch = bstore.create_batch(
                input_file_id=ok_rec["id"], endpoint="/v1/responses", workspace_id="ws-1", file_store=fstore
            )
            bstore.execute_batch(batch["id"], lambda item: (200, item), file_store=fstore)
            with pytest.raises(ValueError, match="cannot execute from status"):
                bstore._begin_execution(batch["id"], file_store=fstore)
        finally:
            fstore.close()
            bstore.close()

        raw_app = FastAPI()
        _routes_files.register(raw_app)
        _routes_system.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=_auth_state())
        reader = limited_sign_in("read:*", "chat:write", workspace_id="ws-1")
        monkeypatch.setattr(_routes_files, "MAX_API_FILE_BYTES", 1024)
        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            oversized = client.post(
                "/v1/files",
                headers=reader,
                json={"filename": "huge.txt", "content_base64": "QUFB" * 600},
            )
            assert oversized.status_code == 413

            workers_res = client.get("/api/system/workers", headers=reader)
            assert workers_res.status_code == 200
            for item in workers_res.json().get("workers", []):
                assert "host" not in item and "pid" not in item
    finally:
        reset_api_file_store()
        reset_batch_job_store()
