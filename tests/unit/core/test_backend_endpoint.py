"""Internal clients resolve one challenge-verified backend endpoint."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import pytest

from openprogram.host.security.backend_endpoint import (
    ActiveWebAccess,
    OwnerAuthError,
    resolve_backend_endpoint,
    select_connect_host,
    select_request_origin,
)
from openprogram.interfaces.server.owner_auth import OwnerAuthState


RAW_TOKEN = bytes(range(32))
TOKEN = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"
OWNER_PRINCIPAL_ID = "owner/install/0123456789abcdef"
EPHEMERAL_PORT = 45231


def _start_auth_state(tmp_path: Path, bind_host: str = "127.0.0.1", **kwargs):
    return OwnerAuthState.start(
        state_dir=tmp_path,
        bind_host=bind_host,
        port=EPHEMERAL_PORT,
        raw_token=RAW_TOKEN,
        owner_principal_id=OWNER_PRINCIPAL_ID,
        **kwargs,
    )


def test_select_connect_host_maps_wildcard_binds_onto_loopback():
    assert select_connect_host("0.0.0.0") == "127.0.0.1"
    # Bracketed: the result is pasted into a URL authority, and bare
    # "::1:PORT" is not a parseable host:port.
    assert select_connect_host("::") == "[::1]"
    assert select_connect_host("::1") == "[::1]"
    assert select_connect_host("127.0.0.1") == "127.0.0.1"
    assert select_connect_host("agent.example.com") == "agent.example.com"


def test_select_request_origin_prefers_the_bind_literal_then_localhost():
    # The bound address first: "localhost" may resolve to ::1 while the
    # server binds 127.0.0.1 only, and the pinned-address client dials
    # exactly one resolved address.
    loopback = ActiveWebAccess(
        bind_host="127.0.0.1",
        port=EPHEMERAL_PORT,
        effective_origins=frozenset({
            f"http://localhost:{EPHEMERAL_PORT}",
            f"http://127.0.0.1:{EPHEMERAL_PORT}",
        }),
        token_fingerprint="sha256:deadbeefcafe",
    )
    assert select_request_origin(loopback) == f"http://127.0.0.1:{EPHEMERAL_PORT}"

    remote = ActiveWebAccess(
        bind_host="10.1.2.3",
        port=EPHEMERAL_PORT,
        effective_origins=frozenset({"https://agent.example.com"}),
        token_fingerprint="sha256:deadbeefcafe",
    )
    assert select_request_origin(remote) == "https://agent.example.com"


def test_resolve_backend_endpoint_requires_a_verified_challenge(
    monkeypatch,
    tmp_path: Path,
):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    auth_state = _start_auth_state(tmp_path, allowed_origins=())
    try:
        monkeypatch.setattr(
            "openprogram.host.security.backend_endpoint.backend_accepts_owner_challenge",
            lambda port, **_kwargs: False,
        )
        with pytest.raises(OwnerAuthError, match="not owned by this profile"):
            resolve_backend_endpoint(tmp_path)

        seen: list[int] = []

        def accept(port, **_kwargs):
            seen.append(port)
            return True

        monkeypatch.setattr(
            "openprogram.host.security.backend_endpoint.backend_accepts_owner_challenge", accept
        )
        endpoint = resolve_backend_endpoint(tmp_path)
    finally:
        auth_state.close()

    assert seen == [EPHEMERAL_PORT]
    # Every URL is the same origin. A base_url whose Host disagreed with
    # the declared Origin is precisely what the owner-auth middleware
    # rejects as cross-origin, so the two may never drift apart.
    assert endpoint.base_url == f"http://127.0.0.1:{EPHEMERAL_PORT}"
    assert endpoint.websocket_url == f"ws://127.0.0.1:{EPHEMERAL_PORT}/ws"
    assert endpoint.origin == f"http://127.0.0.1:{EPHEMERAL_PORT}"
    assert endpoint.base_url == endpoint.origin
    assert endpoint.host == f"127.0.0.1:{EPHEMERAL_PORT}"
    assert endpoint.scheme == "http"
    assert endpoint.port == EPHEMERAL_PORT
    assert endpoint.token == TOKEN
    assert endpoint.authorization_header == f"Bearer {TOKEN}"
    # The token must not leak through the URL or a debug repr.
    assert TOKEN not in endpoint.base_url
    assert TOKEN not in endpoint.websocket_url
    assert TOKEN not in repr(endpoint)


@pytest.mark.parametrize("malformed", [False, True])
def test_resolve_backend_endpoint_never_transmits_the_token(
    monkeypatch,
    tmp_path: Path,
    malformed,
):
    """A stranger holding the port must never receive the owner credential.

    The only network call resolution makes is the challenge, which carries a
    random nonce and no credential; nothing else goes on the wire before the
    listener has proven it holds the same token.
    """
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    auth_state = _start_auth_state(tmp_path, allowed_origins=())
    sent: list[str] = []
    try:
        class RejectingClient:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def get(self, url, *, params, timeout):
                assert timeout == 1.0
                assert TOKEN not in url
                assert TOKEN not in params.values()
                sent.append(url + "?" + urlencode(params))
                if malformed:
                    from types import SimpleNamespace

                    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"proof": "é"})
                raise OSError("nothing is listening")

        def configured(consumer, origin, *, owner_exception):
            assert consumer == "runtime.local_probe"
            assert origin == f"http://127.0.0.1:{EPHEMERAL_PORT}"
            assert owner_exception.consumer == consumer
            assert owner_exception.origin == origin
            return RejectingClient()

        monkeypatch.setattr(
            "openprogram.host.security.safe_http.configured_safe_client", configured
        )
        monkeypatch.setattr(
            "openprogram.host.worker.process.current_worker_pid", lambda: 12345
        )
        with pytest.raises(OwnerAuthError, match="not owned by this profile"):
            resolve_backend_endpoint(tmp_path)
    finally:
        auth_state.close()

    assert len(sent) == 1
    assert "/api/auth/challenge?" in sent[0]


def test_mcp_cli_sends_bearer_only_to_the_verified_endpoint(monkeypatch):
    """``openprogram mcp`` authenticates instead of assuming 127.0.0.1."""
    from openprogram.interfaces.cli.commands.capabilities import mcp as mcp_cli
    from openprogram.host.security.backend_endpoint import BackendEndpoint

    endpoint = BackendEndpoint(
        origin=f"http://localhost:{EPHEMERAL_PORT}",
        token=TOKEN,
    )
    monkeypatch.setattr(
        "openprogram.host.security.backend_endpoint.resolve_backend_endpoint",
        lambda *_args, **_kwargs: endpoint,
    )

    captured: dict = {}

    class Response:
        status = 200
        # The client reads the type to tell JSON from streamed text.
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return b'{"servers":[]}'

    class Opener:
        def open(self, request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = {
                name.lower(): value for name, value in request.header_items()
            }
            return Response()

    monkeypatch.setattr(
        "urllib.request.build_opener", lambda *_handlers: Opener()
    )

    status, payload = mcp_cli._request("GET", "/api/mcp/servers")

    assert status == 200
    assert payload == {"servers": []}
    # The dialled URL and the Host header agree, because both come from
    # the one canonical Origin.
    assert captured["url"] == f"http://localhost:{EPHEMERAL_PORT}/api/mcp/servers"
    assert captured["headers"]["authorization"] == f"Bearer {TOKEN}"
    assert captured["headers"]["host"] == f"localhost:{EPHEMERAL_PORT}"
    assert TOKEN not in captured["url"]


def test_mcp_cli_exits_when_no_verified_endpoint(monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.capabilities import mcp as mcp_cli

    def refuse(*_args, **_kwargs):
        raise OwnerAuthError("no active Web access snapshot")

    monkeypatch.setattr(
        "openprogram.host.security.backend_endpoint.resolve_backend_endpoint", refuse
    )
    with pytest.raises(SystemExit) as exit_info:
        mcp_cli._request("GET", "/api/mcp/servers")
    assert exit_info.value.code == 1
    assert "no active Web access snapshot" in capsys.readouterr().err


def test_endpoint_urls_are_all_one_origin_for_every_bind():
    """base_url / websocket_url / host can never disagree with origin.

    The TUI's 403 came from exactly this drift: a 127.0.0.1 base_url
    against a localhost Origin. Deriving all of them means no bind shape
    can reintroduce it.
    """
    from openprogram.host.security.backend_endpoint import BackendEndpoint

    for origin, ws in (
        (f"http://localhost:{EPHEMERAL_PORT}", f"ws://localhost:{EPHEMERAL_PORT}/ws"),
        (f"http://127.0.0.1:{EPHEMERAL_PORT}", f"ws://127.0.0.1:{EPHEMERAL_PORT}/ws"),
        (f"http://[::1]:{EPHEMERAL_PORT}", f"ws://[::1]:{EPHEMERAL_PORT}/ws"),
        ("https://agent.example.com:8443", "wss://agent.example.com:8443/ws"),
    ):
        endpoint = BackendEndpoint(origin=origin, token=TOKEN)
        assert endpoint.base_url == origin
        assert endpoint.websocket_url == ws
        assert endpoint.origin == origin
        # Host header == the authority actually dialled.
        assert endpoint.host == urlsplit(origin).netloc
        assert endpoint.scheme == urlsplit(origin).scheme
        assert endpoint.port == urlsplit(origin).port


def test_ipv6_wildcard_bind_yields_a_parseable_url():
    """``::`` must not produce ``http://::1:PORT``, which has no valid port."""
    host = select_connect_host("::")
    parsed = urlsplit(f"http://{host}:{EPHEMERAL_PORT}")
    assert parsed.port == EPHEMERAL_PORT
    assert parsed.hostname == "::1"


def test_resolve_backend_endpoint_fails_when_state_rotates_mid_read(
    monkeypatch,
    tmp_path: Path,
):
    """A restart between the snapshot and token reads must not half-apply.

    Otherwise the caller pairs the previous policy with the new token (or
    vice versa) and silently talks to the listener with a mismatched set.
    """
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    auth_state = _start_auth_state(tmp_path, allowed_origins=())
    monkeypatch.setattr(
        "openprogram.host.security.backend_endpoint.backend_accepts_owner_challenge",
        lambda port, **_kwargs: True,
    )
    try:
        # Rotate the on-disk state at the moment the token is read, the
        # window a concurrent `openprogram web` restart would occupy.
        import openprogram.host.security.backend_endpoint as be

        real_read_token = be.read_web_token

        def rotate_then_read(*args, **kwargs):
            token = real_read_token(*args, **kwargs)
            replacement = OwnerAuthState.from_raw_token(
                b"z" * 32,
                owner_principal_id=OWNER_PRINCIPAL_ID,
                bind_host="127.0.0.1",
                port=EPHEMERAL_PORT + 1,
                allowed_origins=(),
            )
            (tmp_path / "web" / "access.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "bind_host": replacement.bind_host,
                        "port": replacement.port,
                        "effective_origins": sorted(replacement.effective_origins),
                        "token_fingerprint": replacement.fingerprint,
                    },
                    separators=(",", ":"),
                    sort_keys=True,
                ),
                encoding="ascii",
            )
            return token

        monkeypatch.setattr(be, "read_web_token", rotate_then_read)
        # Either guard is a correct refusal: the snapshot/token fingerprint
        # cross-check fires first here, and the re-read below catches a
        # rotation that kept the files consistent with each other.
        with pytest.raises(
            OwnerAuthError,
            match="do not match|changed while resolving",
        ):
            resolve_backend_endpoint(tmp_path)
    finally:
        auth_state.close()


def test_browser_url_follows_the_bind_instead_of_assuming_localhost(
    monkeypatch,
    tmp_path: Path,
):
    """A LAN/VPN bind must not be advertised as http://localhost:PORT.

    localhost is not an effective Origin for a 0.0.0.0 bind with an
    explicit allowed origin, so printing it sends the user to a dead page
    and minting a token URL for it raises outright.
    """
    from openprogram.interfaces.cli.commands.background_processes import web as web_cli

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    lan_origin = f"http://192.168.1.20:{EPHEMERAL_PORT}"
    auth_state = _start_auth_state(
        tmp_path, bind_host="0.0.0.0", allowed_origins=(lan_origin,)
    )
    try:
        assert web_cli._browser_url(EPHEMERAL_PORT) == lan_origin
        assert (
            web_cli._browser_url(EPHEMERAL_PORT)
            in auth_state.effective_origins
        )
    finally:
        auth_state.close()

    # No snapshot to read (server not up) — localhost stays the fallback.
    assert web_cli._browser_url(EPHEMERAL_PORT) == f"http://localhost:{EPHEMERAL_PORT}"


def test_token_url_requires_the_target_origin_to_prove_itself(
    monkeypatch,
    tmp_path: Path,
):
    """The fragment token is readable by whatever page loads that URL.

    Proving some loopback listener is ours says nothing about a
    configured DNS/proxy Origin, so that exact URL must pass its own
    challenge before a token is minted for it.
    """
    from openprogram.interfaces.cli.commands.background_processes import web as web_cli

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    external = "https://agent.example.com"
    auth_state = _start_auth_state(
        tmp_path, bind_host="0.0.0.0", allowed_origins=(external,)
    )
    monkeypatch.setattr(web_cli, "_backend_is_ours", lambda _port: True)
    try:
        challenged: list[str | None] = []

        def refuse(port, **kwargs):
            challenged.append(kwargs.get("origin"))
            return False

        monkeypatch.setattr(
            "openprogram.host.security.backend_endpoint.backend_accepts_owner_challenge", refuse
        )
        with pytest.raises(OwnerAuthError, match="did not prove it is"):
            web_cli._active_owner_auth_url(external, EPHEMERAL_PORT)
        # It challenged the external URL itself, not merely the port.
        assert challenged == [external]

        monkeypatch.setattr(
            "openprogram.host.security.backend_endpoint.backend_accepts_owner_challenge",
            lambda port, **_kwargs: True,
        )
        url = web_cli._active_owner_auth_url(external, EPHEMERAL_PORT)
        assert url == f"{external}/#token={auth_state.token}"
    finally:
        auth_state.close()


def test_mcp_detail_never_prints_env_values():
    """`openprogram mcp show` must not dump API keys to the terminal.

    A server's env is where credentials live; the rendered detail keeps
    the key names (which the user needs) and masks the values.
    """
    from openprogram.interfaces.cli.commands.capabilities import mcp as mcp_cli

    secret = "sk-live-01234567890123456789"
    rendered = mcp_cli._render_detail({
        "name": "github",
        "ready": True,
        "error": "",
        "type": "stdio",
        "command": ["mcp-github"],
        "env": {"GITHUB_TOKEN": secret, "SHORT": "x"},
        "enabled": True,
        "timeout_seconds": 30,
        "tool_count": 0,
    })
    assert secret not in rendered
    assert "01234567890123456789" not in rendered
    # The names still show, so the config remains inspectable.
    assert "GITHUB_TOKEN" in rendered
    assert "SHORT" in rendered
    assert mcp_cli._render_detail({
        "name": "x", "ready": True, "error": "", "type": "stdio",
        "command": [], "env": {}, "enabled": True,
        "timeout_seconds": 30, "tool_count": 0,
    }).count("(empty)") == 1


@pytest.mark.parametrize("state", ["missing", "lock", "token", "partial", "malformed", "wrong_listener", "rotated", "verified"])
def test_optional_endpoint_never_treats_failed_verification_as_no_worker(tmp_path, monkeypatch, state):
    from openprogram.host.security import backend_endpoint as be
    from openprogram.host.worker import ports
    from openprogram.host.worker.lock import WorkerLock
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    web = tmp_path / "web"
    web.mkdir()
    if state == "missing":
        assert ports.resolve_optional_backend() is None
        return
    if state == "lock":
        live = WorkerLock()
        assert live.try_acquire(claim=False)
        try:
            with pytest.raises(OwnerAuthError):
                ports.resolve_optional_backend()
        finally:
            live.release()
        return
    if state in ("token", "partial", "malformed"):
        if state == "token":
            (web / "token").write_text(TOKEN)
        else:
            (web / "access.json").write_text("{}" if state == "partial" else "{")
        with pytest.raises(OwnerAuthError):
            ports.resolve_optional_backend()
        return
    owner = _start_auth_state(tmp_path, allowed_origins=())
    try:
        def verify(port, *, origin):
            assert port == EPHEMERAL_PORT and origin == f"http://127.0.0.1:{port}"
            if state == "rotated":
                (web / "access.json").unlink()
                return True
            return state == "verified"

        monkeypatch.setattr(be, "backend_accepts_owner_challenge", verify)
        if state == "verified":
            live = WorkerLock()
            assert live.try_acquire(claim=False)
            try:
                endpoint = ports.resolve_optional_backend()
                assert endpoint is not None and endpoint.token == TOKEN
            finally:
                live.release()
        else:
            with pytest.raises(OwnerAuthError):
                ports.resolve_optional_backend()
    finally:
        owner.close()


@pytest.mark.parametrize("change", ["access.json", "token", "unreadable", "absent"])
def test_optional_backend_holds_the_real_lock_during_the_final_file_checks(tmp_path, monkeypatch, change):
    from openprogram.host.worker import ports
    from openprogram.host.worker.lock import WorkerLock, held_in_this_process

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    web = tmp_path / "web"
    web.mkdir()
    checked = []
    lstat = Path.lstat

    def recheck(path):
        if path.parent == web:
            checked.append(path.name)
            # A second real file handle must contend with the CLI probe.
            contender = WorkerLock()
            assert not contender.try_acquire(claim=False)
            assert not held_in_this_process(contender.path)
            if path.name == change:
                path.write_text("appeared while resolving")
            if change == "unreadable":
                raise PermissionError("cannot check the Web files")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", recheck)
    if change == "absent":
        assert ports.resolve_optional_backend() is None
    else:
        with pytest.raises(OwnerAuthError):
            ports.resolve_optional_backend()
    assert checked == (["access.json", "token"] if change in ("absent", "token") else ["access.json"])
    # Both the success and the rejection paths must release the probe.
    after = WorkerLock()
    assert after.try_acquire(claim=False)
    after.release()
