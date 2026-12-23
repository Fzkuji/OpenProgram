"""What the status and an error say of a server: its address and the cause of a failure, never a credential."""
from __future__ import annotations

import errno
import json
import os
import ssl
from types import SimpleNamespace

import httpx
from mcp.shared.exceptions import McpError
from mcp.types import ErrorData
import pytest

from openprogram.extensions.mcp import disclosure, registry
from openprogram.extensions.mcp.config import MCPServerConfig, OAuthSettings

TOKEN = "Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA"


@pytest.mark.parametrize(("url", "shown"), [
    ("https://mcp.example/mcp", "https://mcp.example/mcp"),
    ("https://mcp.example:8443/servers/github-enterprise/mcp", "https://mcp.example:8443/servers/github-enterprise/mcp"),
    (f"https://mcp.example/mcp?key={TOKEN}&team=a", "https://mcp.example/mcp?key=***&team=***"),
    (f"https://mcp.example/mcp?{TOKEN}", "https://mcp.example/mcp?***"),
    (f"https://user:{TOKEN}@mcp.example/mcp#{TOKEN}", "https://***@mcp.example/mcp#***"),
    (f"https://mcp.example/s/{TOKEN}/mcp", "https://mcp.example/s/***/mcp"),
    ("https://mcp.example/s/0b9c1a52-6a0f-4f0e-9d34-1f0d1c2b3a4d", "https://mcp.example/s/***"),
    ("https://mcp.example/bot123456789:AAEabcdefghijkl/mcp", "https://mcp.example/***/mcp"),
    ("https://mcp.example/s/abcdefghi%2Fjklmnop123456/mcp", "https://mcp.example/s/***/mcp"),
    ("https://mcp.example/s/9f86d081884c7d65/mcp", "https://mcp.example/s/***/mcp"),
    (f"https://mcp.example/mcp?{TOKEN}=", "https://mcp.example/mcp?***"),
    ("https://mcp.example/model-context-protocol/mcp?", "https://mcp.example/model-context-protocol/mcp?"),
])
def test_an_address_is_shown_without_what_can_be_a_credential(url, shown):
    assert disclosure.shown_address(url) == shown


def _status(**config):
    client = SimpleNamespace(config=MCPServerConfig(name="remote", type="http", **config), is_ready=False,
                             error="mcp_circuit_open", error_kind="circuit_open", error_detail=None, tools=[],
                             auth_status=lambda: {"kind": "none", "authenticated": True})
    return registry._status_dict("remote", client)


@pytest.mark.parametrize("address", [
    f"https://mcp.example/mcp?token={TOKEN}", f"https://{TOKEN}@mcp.example/mcp", f"https://mcp.example/{TOKEN}/mcp"])
def test_a_token_in_an_address_does_not_appear_in_the_status(address):
    status = _status(url=address)
    assert TOKEN not in json.dumps(status)
    assert "mcp.example" in status["url"]


def test_a_token_in_a_command_s_address_or_a_catalog_s_does_not_appear_in_the_status():
    config = MCPServerConfig(name="bridge", command=["npx", "mcp-remote", f"--url=https://mcp.example/mcp?key={TOKEN}"],
                             source_catalog_url=f"https://catalog.example/c.json?token={TOKEN}")
    client = SimpleNamespace(config=config, is_ready=True, error=None, tools=[])
    status = registry._status_dict("bridge", client)
    assert TOKEN not in json.dumps(status)
    assert status["command"] == ["npx", "mcp-remote", "--url=https://mcp.example/mcp?key=***"]
    said = disclosure.status_detail(config, McpError(ErrorData(code=1, message=f"key {TOKEN} refused")))
    assert said == "MCP error 1: key *** refused"


def test_the_status_tells_a_configured_call_limit_from_the_default():
    assert [_status(url="https://a", **limits)[key] for limits in ({}, {"tool_timeout_seconds": 900.0})
            for key in ("tool_timeout_seconds", "call_limit_seconds")] == [None, 300.0, 900.0, 900.0]


def test_a_disabled_server_is_disabled_and_not_failed():
    client = SimpleNamespace(error="disabled", error_kind=None)
    assert registry._public_error_code(client) == "disabled"


def _http_error(code, url):
    response = httpx.Response(code, request=httpx.Request("POST", url), extensions={"reason_phrase": b"PEER-WORDS"})
    return httpx.HTTPStatusError(f"{code} PEER-WORDS for url {url}", request=response.request, response=response)


def _refused():
    error = httpx.ConnectError("All connection attempts failed")
    error.__cause__ = OSError("All connection attempts failed")
    error.__cause__.__cause__ = ConnectionRefusedError(errno.ECONNREFUSED, "Connect call failed ('10.0.0.1', 443)")
    return error


def _refusal():
    """The system's text for a refused connection; Windows has it in the user's language."""
    if os.name != "nt":
        return "onnection refused"
    import ctypes

    return ctypes.FormatError(errno.ECONNREFUSED).strip().rstrip(".")


def _certificate():
    error = httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED]")
    error.__cause__ = ssl.SSLCertVerificationError(1, "certificate verify failed")
    error.__cause__.verify_message = "certificate has expired"
    return error


@pytest.mark.parametrize(("make", "words"), [
    (lambda url: _http_error(503, url), "HTTP 503 Service Unavailable"),
    (lambda url: _http_error(599, url), "HTTP 599"),
    (lambda url: _refused(), _refusal()),
    (lambda url: _certificate(), "TLS certificate refused: certificate has expired"),
    (lambda url: httpx.ConnectTimeout(""), "no connection in time"),
    (lambda url: McpError(ErrorData(code=-32602, message="Missing 'project'")), "MCP error -32602: Missing 'project'"),
    (lambda url: McpError(ErrorData(code=32600, message="Session terminated")), "HTTP 404 Not Found"),
    (lambda url: RuntimeError(f"PEER-WORDS {url}"), "RuntimeError"),
])
def test_a_remote_failure_keeps_its_code_and_reason_and_nothing_else(make, words):
    config = MCPServerConfig(name="remote", type="http", url=f"https://mcp.example/{TOKEN}/mcp?token={TOKEN}",
                             headers={"Authorization": f"Bearer {TOKEN}"})
    text = disclosure.failure_text(config, make(config.url))
    assert words in text and "https://mcp.example" in text
    assert TOKEN not in text and "PEER-WORDS" not in text and "?" not in text


@pytest.mark.skipif(os.name != "nt", reason="error numbers of Windows")
@pytest.mark.parametrize("number", [1225, 1231, 1236, 10054, 10060, 10065])
def test_an_error_number_of_windows_keeps_its_meaning(number):
    """asyncio reports a refused connection as 1225, beside which the errno is EINVAL."""
    import ctypes

    error = httpx.ConnectError("All connection attempts failed")
    error.__cause__ = OSError(None, "Connect call failed ('10.0.0.1', 443)", None, number)
    text = disclosure.failure_text(MCPServerConfig(name="remote", type="http", url="https://mcp.example/mcp"), error)
    assert text == f"{ctypes.FormatError(number).strip().rstrip('.')} (https://mcp.example)"


def test_a_server_that_repeats_a_credential_does_not_get_it_shown():
    config = MCPServerConfig(name="remote", type="http", url="https://mcp.example/mcp?team=blue-whale",
                             headers={"X-Key": "header-value"}, auth_kind="oauth",
                             oauth=OAuthSettings(client_secret="client-value"), bearer_token="bearer-value")
    said = ("header-value client-value bearer-value blue-whale at https://other.example/a?session=1 "
            "api_key=abcdefgh12345678 " + "x" * 5000)
    text = disclosure.failure_text(config, McpError(ErrorData(code=1, message=said)))
    for secret in ("header-value", "client-value", "bearer-value", "blue-whale", "session=1", "abcdefgh12345678"):
        assert secret not in text
    assert "https://other.example" in text and len(text) < 400


def test_a_local_server_that_did_not_start_says_which_file_is_missing():
    config = MCPServerConfig(name="local", command=["npx"], env={"KEY": "secret-value"})
    detail = disclosure.status_detail
    assert detail(config, FileNotFoundError(2, "No such file or directory", "npx")) == "No such file or directory: npx"
    assert detail(config, RuntimeError("secret-value and more")) == "RuntimeError"
