"""A request to a GitLab server through the managed client: a real TLS server on this computer."""
from __future__ import annotations

import contextlib
import datetime as dt
import ipaddress
import ssl
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from openprogram.host.security import git_host_http


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """Its address and the file with the certificate it signed itself."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    folder = tmp_path_factory.mktemp("tls")
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test authority")])
    now = dt.datetime.now(dt.timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                                     key_encipherment=False, data_encipherment=False, key_agreement=False,
                                     encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256()))
    public, private = folder / "certificate.pem", folder / "key.pem"
    public.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))

    with _listening(public, private) as address:
        yield address, str(public)


@contextlib.contextmanager
def _listening(public, private):
    """A TLS server with this certificate; its address."""

    class Answers(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            if "elsewhere" in self.path:
                self.send_response(302)
                self.send_header("Location", "https://sso.example.com/login?next=1")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            said = f"{self.command} {self.path} {self.headers.get('Authorization')} {body.decode()}".encode()
            self.send_response(403 if "refuse" in self.path else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Next-Page", "2")
            self.send_header("Content-Length", str(len(said)))
            self.end_headers()
            self.wfile.write(said)

        do_GET = do_PUT = _answer

        def log_message(self, *args) -> None:
            pass

    listening = HTTPServer(("127.0.0.1", 0), Answers)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(public, private)
    listening.socket = context.wrap_socket(listening.socket, server_side=True)
    thread = threading.Thread(target=listening.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{listening.server_port}"
    finally:
        listening.shutdown()
        listening.server_close()


def test_a_servers_own_certificate_is_trusted_only_when_it_is_given(server) -> None:
    address, certificate = server
    with pytest.raises(ssl.SSLCertVerificationError):
        git_host_http.request("GET", f"{address}/api/v4/user", {}, None)
    status, headers, body = git_host_http.request(
        "PUT", f"{address}/api/v4/x?a=1", {"Authorization": "Bearer t", "Content-Type": "application/json"}, b"{}", certificate=certificate)
    assert (status, headers["x-next-page"], body) == (200, "2", b"PUT /api/v4/x?a=1 Bearer t {}")


def test_the_certificate_of_the_server_itself_is_enough(tmp_path) -> None:
    """A browser exports that one and not its authority's; older authorities leave out the key identifiers."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    authority, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "git")]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Company authority")])).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(authority, hashes.SHA256()))
    public, private = tmp_path / "certificate.pem", tmp_path / "key.pem"
    public.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    with _listening(public, private) as address:
        assert git_host_http.request("GET", f"{address}/x", {}, None, certificate=str(public))[0] == 200
        with pytest.raises(ssl.SSLCertVerificationError):
            git_host_http.request("GET", f"{address}/x", {}, None)


def test_a_server_that_sends_on_to_another_gets_no_second_request(server) -> None:
    address, certificate = server
    assert git_host_http.request("GET", f"{address}/elsewhere", {"Authorization": "Bearer t"}, None, certificate=certificate) == (
        302, {"location": "https://sso.example.com"}, b"")


def test_a_refusal_is_an_answer_and_no_answer_is_an_error(server) -> None:
    address, certificate = server
    assert git_host_http.request("GET", f"{address}/refuse", {}, None, certificate=certificate)[0] == 403
    with pytest.raises(ConnectionError):
        git_host_http.request("GET", "https://127.0.0.1:1/api/v4/user", {}, None, timeout=5)
