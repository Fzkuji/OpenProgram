"""Enterprise SAML 2.0 Service Provider (SP) SSO configuration, XMLDSig verification, and RBAC mapping."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Callable
from urllib.parse import urlencode
import xml.etree.ElementTree as ET
import zlib

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.authority import ROLE_DEFAULT_SCOPES
from openprogram.state.secrets.envelope import (
    _atomic_private_write_text,
    decrypt_bytes,
    encrypt_bytes,
    is_envelope,
    resolve_keyring,
)

_SAML_NS = "urn:oasis:names:tc:SAML:2.0:assertion"
_SAMLP_NS = "urn:oasis:names:tc:SAML:2.0:protocol"
_MD_NS = "urn:oasis:names:tc:SAML:2.0:metadata"
_DS_NS = "http://www.w3.org/2000/09/xmldsig#"
for _prefix, _uri in (
    ("saml", _SAML_NS),
    ("samlp", _SAMLP_NS),
    ("md", _MD_NS),
    ("ds", _DS_NS),
):
    ET.register_namespace(_prefix, _uri)
_STATUS_SUCCESS = "urn:oasis:names:tc:SAML:2.0:status:Success"
_MAX_SAML_XML_BYTES = 512 * 1024
_XXE_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY|ELEMENT|ATTLIST|NOTATION)\b", re.IGNORECASE)
_ROLE_PRECEDENCE = {
    "viewer": 1,
    "operator": 2,
    "developer": 3,
    "admin": 4,
    "owner": 5,
}
_SAFE_ATTR_RE = re.compile(r"[^a-zA-Z0-9_.:/-]")
_log = logging.getLogger(__name__)


class SAMLVerificationError(ValueError):
    """Raised when a SAML 2.0 AuthnResponse or Assertion fails cryptographic or policy checks."""


_ALLOWED_TRANSFORMS = frozenset({
    "http://www.w3.org/2000/09/xmldsig#enveloped-signature",
    "http://www.w3.org/2001/10/xml-exc-c14n#",
    "http://www.w3.org/TR/2001/REC-xml-c14n-20010315",
    "http://www.w3.org/TR/2001/REC-xml-c14n-20010315#WithComments",
    "http://www.w3.org/2001/10/xml-exc-c14n#WithComments",
})
_MAX_PENDING_SAML_REQUESTS = 10_000
_MAX_SAML_TOKEN_LEN = 65_536


@dataclass(frozen=True)
class SAMLConfig:
    """Per-organization SAML 2.0 Identity Provider / Service Provider configuration."""

    org_id: str
    sp_entity_id: str
    acs_url: str
    idp_entity_id: str
    idp_sso_url: str
    idp_certificate_pem: str = ""
    signing_secret: str = ""
    role_attribute: str = "groups"
    role_map: dict[str, str] = field(default_factory=dict)
    default_role: str = "viewer"
    workspace_attribute: str = "workspace_id"
    clock_skew_s: float = 120.0
    allow_unsolicited: bool = False
    allow_sha1: bool = False
    session_ttl_s: float = 28_800.0

    def to_dict(self, *, redact_secrets: bool = True) -> dict[str, Any]:
        return {
            "org_id": self.org_id,
            "sp_entity_id": self.sp_entity_id,
            "acs_url": self.acs_url,
            "idp_entity_id": self.idp_entity_id,
            "idp_sso_url": self.idp_sso_url,
            "idp_certificate_pem": self.idp_certificate_pem,
            "signing_secret": "[REDACTED]" if (redact_secrets and self.signing_secret) else self.signing_secret,
            "role_attribute": self.role_attribute,
            "role_map": dict(self.role_map),
            "default_role": self.default_role,
            "workspace_attribute": self.workspace_attribute,
            "clock_skew_s": self.clock_skew_s,
            "allow_unsolicited": self.allow_unsolicited,
            "allow_sha1": self.allow_sha1,
            "session_ttl_s": self.session_ttl_s,
        }

    @classmethod
    def from_dict(cls, org_id: str, raw: dict[str, Any]) -> SAMLConfig:
        clean_org = org_id.strip()
        if not clean_org:
            raise ValueError("org_id is required")
        sp_entity_id = str(raw.get("sp_entity_id") or "").strip()
        acs_url = str(raw.get("acs_url") or "").strip()
        idp_entity_id = str(raw.get("idp_entity_id") or "").strip()
        idp_sso_url = str(raw.get("idp_sso_url") or "").strip()
        if not sp_entity_id or not acs_url or not idp_entity_id or not idp_sso_url:
            raise ValueError("sp_entity_id, acs_url, idp_entity_id, and idp_sso_url are required")
        if not acs_url.startswith(("https://", "http://")):
            raise ValueError("acs_url must start with https:// or http://")
        if not idp_sso_url.startswith(("https://", "http://")):
            raise ValueError("idp_sso_url must start with https:// or http://")
        role_map_raw = raw.get("role_map")
        role_map = (
            {str(k): str(v) for k, v in role_map_raw.items()}
            if isinstance(role_map_raw, dict)
            else {}
        )
        default_role = str(raw.get("default_role") or "viewer").strip() or "viewer"
        if default_role not in ROLE_DEFAULT_SCOPES:
            raise ValueError(f"unsupported default_role: {default_role!r}")
        return cls(
            org_id=clean_org,
            sp_entity_id=sp_entity_id,
            acs_url=acs_url,
            idp_entity_id=idp_entity_id,
            idp_sso_url=idp_sso_url,
            idp_certificate_pem=str(raw.get("idp_certificate_pem") or "").strip(),
            signing_secret=str(raw.get("signing_secret") or ""),
            role_attribute=str(raw.get("role_attribute") or "groups").strip() or "groups",
            role_map=role_map,
            default_role=default_role,
            workspace_attribute=str(raw.get("workspace_attribute") or "workspace_id").strip() or "workspace_id",
            clock_skew_s=max(0.0, float(raw.get("clock_skew_s", 120.0))),
            allow_unsolicited=bool(raw.get("allow_unsolicited", False)),
            allow_sha1=bool(raw.get("allow_sha1", False)),
            session_ttl_s=max(60.0, float(raw.get("session_ttl_s", 28_800.0))),
        )


def _xml_escape(val: str) -> str:
    return (
        val.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _parse_saml_timestamp(raw: str | None) -> float | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise SAMLVerificationError(f"invalid SAML timestamp {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _parse_safe_xml(xml_bytes: bytes) -> ET.Element:
    if len(xml_bytes) > _MAX_SAML_XML_BYTES:
        raise SAMLVerificationError("SAML XML exceeds size limit")
    if _XXE_RE.search(xml_bytes):
        raise SAMLVerificationError("DOCTYPE/ENTITY declarations are forbidden in SAML XML")
    try:
        return ET.fromstring(xml_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ET.ParseError) as exc:
        raise SAMLVerificationError(f"malformed SAML XML: {exc}") from exc


def _clone_without_enveloped_signature(element: ET.Element) -> ET.Element:
    copy_el = ET.fromstring(ET.tostring(element, encoding="unicode"))
    for child in list(copy_el):
        if child.tag == f"{{{_DS_NS}}}Signature":
            copy_el.remove(child)
    return copy_el


def _c14n_str(element: ET.Element) -> bytes:
    raw = ET.tostring(element, encoding="unicode")
    canonical = ET.canonicalize(raw)
    return canonical.encode("utf-8")


def _find_by_id(root: ET.Element, target_id: str) -> ET.Element | None:
    for elem in root.iter():
        if elem.attrib.get("ID") == target_id or elem.attrib.get("Id") == target_id:
            return elem
    return None


def _verify_signature_bytes(
    *,
    signed_info_c14n: bytes,
    signature_bytes: bytes,
    algorithm: str,
    config: SAMLConfig,
) -> None:
    alg_lower = algorithm.lower()
    if alg_lower.endswith("#hmac-sha256"):
        if config.idp_certificate_pem:
            raise SAMLVerificationError("HMAC SAML signatures are forbidden when idp_certificate_pem is configured")
        if not config.signing_secret:
            raise SAMLVerificationError("HMAC signing_secret not configured for SAML org")
        expected = hmac.new(
            config.signing_secret.encode("utf-8"),
            signed_info_c14n,
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(expected, signature_bytes):
            raise SAMLVerificationError("SAML HMAC-SHA256 signature verification failed")
        return

    if not config.idp_certificate_pem:
        raise SAMLVerificationError("idp_certificate_pem required for asymmetric SAML signature verification")
    try:
        from cryptography import x509
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
    except ImportError as exc:
        raise SAMLVerificationError("cryptography library required for XMLDSig X.509 verification") from exc

    pem_bytes = config.idp_certificate_pem.encode("utf-8")
    try:
        if "BEGIN CERTIFICATE" in config.idp_certificate_pem:
            pub_key = x509.load_pem_x509_certificate(pem_bytes).public_key()
        else:
            pub_key = load_pem_public_key(pem_bytes)
    except Exception as exc:
        raise SAMLVerificationError(f"invalid IdP certificate/public key PEM: {exc}") from exc

    try:
        if isinstance(pub_key, rsa.RSAPublicKey):
            if alg_lower.endswith("rsa-sha256"):
                hash_alg: Any = hashes.SHA256()
            elif alg_lower.endswith("rsa-sha1") and config.allow_sha1:
                hash_alg = hashes.SHA1()  # noqa: S303
            else:
                raise SAMLVerificationError(f"unsupported RSA signature method: {algorithm}")
            pub_key.verify(signature_bytes, signed_info_c14n, padding.PKCS1v15(), hash_alg)
            return
        if isinstance(pub_key, ec.EllipticCurvePublicKey):
            if not alg_lower.endswith("ecdsa-sha256"):
                raise SAMLVerificationError(f"unsupported ECDSA signature method: {algorithm}")
            pub_key.verify(signature_bytes, signed_info_c14n, ec.ECDSA(hashes.SHA256()))
            return
    except InvalidSignature as exc:
        raise SAMLVerificationError("SAML XML signature verification failed") from exc
    raise SAMLVerificationError("unsupported IdP public key type for SAML verification")


def sign_saml_xml(
    xml_text: str,
    *,
    reference_id: str,
    hmac_secret: str | None = None,
    private_key_pem: str | None = None,
) -> str:
    """Attach an enveloped XMLDSig ``<ds:Signature>`` inside the element with ``ID=reference_id``."""
    root = _parse_safe_xml(xml_text.encode("utf-8"))
    target = _find_by_id(root, reference_id)
    if target is None:
        raise ValueError(f"element with ID={reference_id!r} not found")
    target_no_sig = _clone_without_enveloped_signature(target)
    digest_b64 = base64.b64encode(hashlib.sha256(_c14n_str(target_no_sig)).digest()).decode("ascii")

    if hmac_secret:
        sig_method = "http://www.w3.org/2001/04/xmldsig-more#hmac-sha256"
    elif private_key_pem:
        from cryptography.hazmat.primitives.asymmetric import ec, rsa
        from cryptography.hazmat.primitives.serialization import load_pem_private_key

        priv_key = load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
        if isinstance(priv_key, rsa.RSAPrivateKey):
            sig_method = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
        elif isinstance(priv_key, ec.EllipticCurvePrivateKey):
            sig_method = "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha256"
        else:
            raise ValueError("unsupported private key type")
    else:
        raise ValueError("either hmac_secret or private_key_pem is required")

    signed_info_xml = (
        f'<ds:SignedInfo xmlns:ds="{_DS_NS}">'
        '<ds:CanonicalizationMethod Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"/>'
        f'<ds:SignatureMethod Algorithm="{sig_method}"/>'
        f'<ds:Reference URI="#{_xml_escape(reference_id)}">'
        "<ds:Transforms>"
        '<ds:Transform Algorithm="http://www.w3.org/2000/09/xmldsig#enveloped-signature"/>'
        '<ds:Transform Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"/>'
        "</ds:Transforms>"
        '<ds:DigestMethod Algorithm="http://www.w3.org/2001/04/xmlenc#sha256"/>'
        f"<ds:DigestValue>{digest_b64}</ds:DigestValue>"
        "</ds:Reference>"
        "</ds:SignedInfo>"
    )
    signed_info_el = ET.fromstring(signed_info_xml)
    signed_info_c14n = _c14n_str(signed_info_el)
    if hmac_secret:
        sig_bytes = hmac.new(hmac_secret.encode("utf-8"), signed_info_c14n, hashlib.sha256).digest()
    else:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
        from cryptography.hazmat.primitives.serialization import load_pem_private_key

        assert private_key_pem is not None
        priv_key = load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
        if isinstance(priv_key, rsa.RSAPrivateKey):
            sig_bytes = priv_key.sign(signed_info_c14n, padding.PKCS1v15(), hashes.SHA256())
        else:
            assert isinstance(priv_key, ec.EllipticCurvePrivateKey)
            sig_bytes = priv_key.sign(signed_info_c14n, ec.ECDSA(hashes.SHA256()))

    sig_b64 = base64.b64encode(sig_bytes).decode("ascii")
    sig_el = ET.fromstring(
        f'<ds:Signature xmlns:ds="{_DS_NS}">{signed_info_xml}'
        f"<ds:SignatureValue>{sig_b64}</ds:SignatureValue></ds:Signature>"
    )
    target.insert(0, sig_el)
    return ET.tostring(root, encoding="unicode")


class SAMLServiceProvider:
    """SAML 2.0 Service Provider validating AuthnResponses and issuing signed session tokens."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        token_signing_key: bytes | None = None,
        state_dir: Path | str | None = None,
    ) -> None:
        self._clock = clock or time.time
        self._token_signing_key = token_signing_key
        self._state_dir = state_dir
        self._lock = threading.Lock()
        self._pending_requests: dict[str, tuple[str, float]] = {}
        self._seen_ids: dict[str, float] = {}

    def _get_token_keyring(self) -> tuple[str, dict[str, bytes]]:
        if self._token_signing_key is not None:
            return "custom", {"custom": self._token_signing_key}
        return resolve_keyring(self._state_dir)

    def _kv_adapter(self) -> Any | None:
        if self._state_dir is not None:
            # Test / isolated state_dir uses matching KV only if state_dir is default state dir
            try:
                from openprogram.state.paths import get_state_dir

                if Path(self._state_dir).resolve() != get_state_dir().resolve():
                    return None
            except Exception:
                return None
        try:
            from openprogram.state.backend_adapter import get_state_backend_adapter

            return get_state_backend_adapter()
        except Exception:
            return None

    def _get_token_key(self) -> bytes:
        active_kid, keys = self._get_token_keyring()
        return keys[active_kid]

    def build_sp_metadata(self, config: SAMLConfig) -> str:
        """Render SAML 2.0 SP EntityDescriptor XML."""
        entity = _xml_escape(config.sp_entity_id)
        acs = _xml_escape(config.acs_url)
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<md:EntityDescriptor xmlns:md="{_MD_NS}" entityID="{entity}">\n'
            '  <md:SPSSODescriptor AuthnRequestsSigned="false" WantAssertionsSigned="true" '
            'protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">\n'
            "    <md:NameIDFormat>urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress</md:NameIDFormat>\n"
            f'    <md:AssertionConsumerService Binding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST" '
            f'Location="{acs}" index="1" isDefault="true"/>\n'
            "  </md:SPSSODescriptor>\n"
            "</md:EntityDescriptor>\n"
        )

    def create_authn_request(
        self,
        config: SAMLConfig,
        *,
        relay_state: str | None = None,
        request_ttl_s: float = 600.0,
    ) -> dict[str, str]:
        """Generate an HTTP-Redirect AuthnRequest URL and register its single-use ID."""
        now = float(self._clock())
        req_id = "id-" + secrets.token_hex(16)
        issue_instant = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        xml_str = (
            f'<samlp:AuthnRequest xmlns:samlp="{_SAMLP_NS}" xmlns:saml="{_SAML_NS}" '
            f'ID="{_xml_escape(req_id)}" Version="2.0" IssueInstant="{issue_instant}" '
            f'Destination="{_xml_escape(config.idp_sso_url)}" '
            f'AssertionConsumerServiceURL="{_xml_escape(config.acs_url)}" '
            'ProtocolBinding="urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST">'
            f"<saml:Issuer>{_xml_escape(config.sp_entity_id)}</saml:Issuer>"
            "</samlp:AuthnRequest>"
        )
        compressor = zlib.compressobj(level=9, wbits=-zlib.MAX_WBITS)
        deflated = compressor.compress(xml_str.encode("utf-8")) + compressor.flush()
        saml_req_b64 = base64.b64encode(deflated).decode("ascii")
        params: dict[str, str] = {"SAMLRequest": saml_req_b64}
        if relay_state:
            params["RelayState"] = relay_state
        sep = "&" if "?" in config.idp_sso_url else "?"
        redirect_url = f"{config.idp_sso_url}{sep}{urlencode(params)}"
        with self._lock:
            self._prune_locked(now)
            while len(self._pending_requests) >= _MAX_PENDING_SAML_REQUESTS:
                oldest = next(iter(self._pending_requests))
                self._pending_requests.pop(oldest, None)
            ttl = max(30.0, float(request_ttl_s))
            exp = now + ttl
            self._pending_requests[req_id] = (config.org_id, exp)
        kv = self._kv_adapter()
        if kv is not None:
            try:
                kv.set(
                    "saml_pending",
                    req_id,
                    json.dumps({"org_id": config.org_id, "exp": exp}).encode("utf-8"),
                    ttl_s=ttl,
                )
            except Exception:
                _log.debug("failed persisting saml_pending to KV", exc_info=True)
        return {
            "request_id": req_id,
            "saml_request": saml_req_b64,
            "redirect_url": redirect_url,
            "xml": xml_str,
        }

    def _prune_locked(self, now: float) -> None:
        expired_reqs = [rid for rid, (_org, exp) in self._pending_requests.items() if exp <= now]
        for rid in expired_reqs:
            self._pending_requests.pop(rid, None)
        expired_seen = [sid for sid, exp in self._seen_ids.items() if exp <= now]
        for sid in expired_seen:
            self._seen_ids.pop(sid, None)

    def _verify_xml_signatures(
        self,
        root: ET.Element,
        assertion: ET.Element,
        config: SAMLConfig,
    ) -> None:
        all_sigs = root.findall(f".//{{{_DS_NS}}}Signature")
        direct_sigs = [
            sig
            for container in (root, assertion)
            for sig in container.findall(f"./{{{_DS_NS}}}Signature")
        ]
        if not direct_sigs:
            raise SAMLVerificationError("SAML Response/Assertion has no XML Signature")
        if len(all_sigs) != len(direct_sigs):
            raise SAMLVerificationError("unexpected nested XML Signature outside Response/Assertion")
        seen_ids: set[str] = set()
        for elem in root.iter():
            for attr_name in ("ID", "Id"):
                el_id = elem.attrib.get(attr_name)
                if isinstance(el_id, str) and el_id:
                    if el_id in seen_ids:
                        raise SAMLVerificationError(f"duplicate XML ID attribute detected: {el_id!r}")
                    seen_ids.add(el_id)
        verified_covers_assertion = False

        for sig in direct_sigs:
            signed_info = sig.find(f"{{{_DS_NS}}}SignedInfo")
            sig_value_el = sig.find(f"{{{_DS_NS}}}SignatureValue")
            if signed_info is None or sig_value_el is None or not (sig_value_el.text or "").strip():
                raise SAMLVerificationError("malformed XML Signature element")
            sig_method_el = signed_info.find(f"{{{_DS_NS}}}SignatureMethod")
            alg = str(sig_method_el.attrib.get("Algorithm") or "") if sig_method_el is not None else ""
            refs = signed_info.findall(f"{{{_DS_NS}}}Reference")
            if not refs:
                raise SAMLVerificationError("XML Signature missing Reference")
            for ref_el in refs:
                transforms_el = ref_el.find(f"{{{_DS_NS}}}Transforms")
                if transforms_el is not None:
                    for tr in transforms_el.findall(f"{{{_DS_NS}}}Transform"):
                        t_alg = str(tr.attrib.get("Algorithm") or "")
                        if t_alg not in _ALLOWED_TRANSFORMS:
                            raise SAMLVerificationError(f"unsupported XMLDSig Transform: {t_alg!r}")
                dm_el = ref_el.find(f"{{{_DS_NS}}}DigestMethod")
                dm_alg = str(dm_el.attrib.get("Algorithm") or "") if dm_el is not None else ""
                if not dm_alg.lower().endswith("#sha256"):
                    raise SAMLVerificationError(f"unsupported XMLDSig DigestMethod: {dm_alg!r}")
                uri = str(ref_el.attrib.get("URI") or "").lstrip("#")
                if not uri:
                    raise SAMLVerificationError("XML Signature Reference missing target ID URI")
                target = _find_by_id(root, uri)
                if target is None:
                    raise SAMLVerificationError(f"XML Signature references unknown element ID {uri!r}")
                digest_el = ref_el.find(f"{{{_DS_NS}}}DigestValue")
                if digest_el is None or not (digest_el.text or "").strip():
                    raise SAMLVerificationError("XML Signature Reference missing DigestValue")
                target_clean = _clone_without_enveloped_signature(target)
                actual_digest = base64.b64encode(hashlib.sha256(_c14n_str(target_clean)).digest()).decode("ascii")
                if not hmac.compare_digest(actual_digest, digest_el.text.strip()):
                    raise SAMLVerificationError("SAML XML DigestValue mismatch")
                if target is assertion or (target is root and assertion in list(root)):
                    verified_covers_assertion = True

            signed_info_clean = _clone_without_enveloped_signature(signed_info)
            try:
                sig_bytes = base64.b64decode("".join(sig_value_el.text.split()), validate=True)
            except Exception as exc:
                raise SAMLVerificationError("invalid SignatureValue base64") from exc
            _verify_signature_bytes(
                signed_info_c14n=_c14n_str(signed_info_clean),
                signature_bytes=sig_bytes,
                algorithm=alg,
                config=config,
            )

        if not verified_covers_assertion:
            raise SAMLVerificationError("XML Signature does not cover the validated Assertion")

    def _resolve_role(self, config: SAMLConfig, attributes: dict[str, list[str]]) -> str:
        raw_groups = attributes.get(config.role_attribute, [])
        if not raw_groups and config.role_attribute != "roles":
            raw_groups = attributes.get("roles", [])
        best_role = config.default_role if config.default_role in ROLE_DEFAULT_SCOPES else "viewer"
        best_rank = _ROLE_PRECEDENCE.get(best_role, 1)
        for item in raw_groups:
            mapped = config.role_map.get(item) or config.role_map.get(item.lower())
            if mapped and mapped in ROLE_DEFAULT_SCOPES:
                rank = _ROLE_PRECEDENCE.get(mapped, 0)
                if rank > best_rank:
                    best_role = mapped
                    best_rank = rank
        return best_role

    def _extract_groups(
        self,
        config: SAMLConfig,
        attributes: dict[str, list[str]],
        *,
        external_id: str | None = None,
        user_name: str | None = None,
        email: str | None = None,
    ) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for attr_name in dict.fromkeys((config.role_attribute, "groups", "roles")):
            for item in attributes.get(attr_name, ()):
                s = str(item).strip()
                if s and len(s) <= 128 and s not in seen:
                    seen.add(s)
                    out.append(s)
                    if len(out) >= 128:
                        return out
        try:
            from openprogram.state import org_hierarchy
            from openprogram.state.paths import get_state_dir
            from openprogram.state.relational import configured_relational_dialect

            if (
                org_hierarchy._DEFAULT_HIERARCHY is not None
                or configured_relational_dialect() == "postgres"
                or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
            ):
                for grp in org_hierarchy.get_org_hierarchy_store().resolve_scim_user_groups(
                    external_id=external_id,
                    user_name=user_name,
                    email=email,
                    org_id=config.org_id,
                ):
                    if grp not in seen:
                        seen.add(grp)
                        out.append(grp)
                        if len(out) >= 128:
                            break
        except Exception:
            _log.debug("SCIM group resolution skipped for SAML", exc_info=True)
        return out

    @staticmethod
    def _is_scim_user_deactivated(
        *,
        external_id: str | None = None,
        user_name: str | None = None,
        email: str | None = None,
        org_id: str | None = None,
    ) -> bool:
        try:
            from openprogram.state import org_hierarchy
            from openprogram.state.paths import get_state_dir
            from openprogram.state.relational import configured_relational_dialect

            if (
                org_hierarchy._DEFAULT_HIERARCHY is not None
                or configured_relational_dialect() == "postgres"
                or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
            ):
                return org_hierarchy.get_org_hierarchy_store().is_scim_user_deactivated(
                    external_id=external_id,
                    user_name=user_name,
                    email=email,
                    org_id=org_id,
                )
        except Exception:
            _log.debug("SCIM deactivation check skipped for SAML", exc_info=True)
        return False

    def verify_response(
        self,
        config: SAMLConfig,
        saml_response_b64: str,
    ) -> dict[str, Any]:
        """Validate a Base64-encoded SAML 2.0 Response and return its RBAC authority record."""
        if not isinstance(saml_response_b64, str) or not saml_response_b64.strip():
            raise SAMLVerificationError("empty SAMLResponse")
        try:
            xml_bytes = base64.b64decode(saml_response_b64.strip(), validate=True)
        except Exception as exc:
            raise SAMLVerificationError("invalid Base64 encoding in SAMLResponse") from exc

        root = _parse_safe_xml(xml_bytes)
        if root.tag != f"{{{_SAMLP_NS}}}Response":
            raise SAMLVerificationError(f"unexpected SAML root element: {root.tag}")

        status_code = root.find(f"./{{{_SAMLP_NS}}}Status/{{{_SAMLP_NS}}}StatusCode")
        if status_code is None or status_code.attrib.get("Value") != _STATUS_SUCCESS:
            raise SAMLVerificationError("SAML Response status is not Success")

        # Anti-XSW: require strictly one Assertion inside the Response.
        all_assertions = root.findall(f".//{{{_SAML_NS}}}Assertion")
        direct_assertions = root.findall(f"./{{{_SAML_NS}}}Assertion")
        if len(all_assertions) != 1 or len(direct_assertions) != 1:
            raise SAMLVerificationError("SAML Response must contain exactly one direct Assertion")
        assertion = direct_assertions[0]

        self._verify_xml_signatures(root, assertion, config)

        now = float(self._clock())
        response_id = str(root.attrib.get("ID") or "").strip()
        assertion_id = str(assertion.attrib.get("ID") or "").strip()
        if not response_id or not assertion_id:
            raise SAMLVerificationError("SAML Response and Assertion must carry non-empty IDs")

        # Issuer verification
        issuer_el = assertion.find(f"./{{{_SAML_NS}}}Issuer")
        if issuer_el is None:
            issuer_el = root.find(f"./{{{_SAML_NS}}}Issuer")
        issuer = (issuer_el.text or "").strip() if issuer_el is not None else ""
        if issuer != config.idp_entity_id:
            raise SAMLVerificationError(f"SAML Issuer mismatch: {issuer!r}")

        # Destination check if provided
        dest = root.attrib.get("Destination")
        if dest and dest.strip() != config.acs_url:
            raise SAMLVerificationError(f"SAML Destination mismatch: {dest!r}")

        # Subject + InResponseTo + Recipient
        subj_conf_data = assertion.find(
            f"./{{{_SAML_NS}}}Subject/{{{_SAML_NS}}}SubjectConfirmation/{{{_SAML_NS}}}SubjectConfirmationData"
        )
        in_response_to = root.attrib.get("InResponseTo") or (
            subj_conf_data.attrib.get("InResponseTo") if subj_conf_data is not None else None
        )
        recipient = subj_conf_data.attrib.get("Recipient") if subj_conf_data is not None else None
        if recipient and recipient.strip() != config.acs_url:
            raise SAMLVerificationError(f"SAML Recipient mismatch: {recipient!r}")
        if subj_conf_data is not None:
            scd_exp = _parse_saml_timestamp(subj_conf_data.attrib.get("NotOnOrAfter"))
            if scd_exp is not None and now > scd_exp + config.clock_skew_s:
                raise SAMLVerificationError("SAML SubjectConfirmationData has expired")

        # Conditions: NotBefore / NotOnOrAfter / Audience
        not_on_or_after: float | None = None
        conditions = assertion.find(f"./{{{_SAML_NS}}}Conditions")
        if conditions is not None:
            not_before = _parse_saml_timestamp(conditions.attrib.get("NotBefore"))
            if not_before is not None and now + config.clock_skew_s < not_before:
                raise SAMLVerificationError("SAML Assertion is not yet valid (NotBefore)")
            not_on_or_after = _parse_saml_timestamp(conditions.attrib.get("NotOnOrAfter"))
            if not_on_or_after is not None and now > not_on_or_after + config.clock_skew_s:
                raise SAMLVerificationError("SAML Assertion has expired (NotOnOrAfter)")
            audiences = [
                (el.text or "").strip()
                for el in conditions.findall(f".//{{{_SAML_NS}}}Audience")
                if (el.text or "").strip()
            ]
            if not audiences or config.sp_entity_id not in audiences:
                raise SAMLVerificationError("SAML AudienceRestriction does not match SP entity ID")
        else:
            raise SAMLVerificationError("SAML Assertion missing Conditions/AudienceRestriction")

        # Single-use request validation & replay guard (KV-backed across workers when available)
        replay_key = f"{config.org_id}:{assertion_id}"
        replay_ttl = max(300.0, config.clock_skew_s * 4.0)
        if not_on_or_after is not None:
            replay_ttl = max(replay_ttl, (not_on_or_after - now) + config.clock_skew_s)
        kv = self._kv_adapter()
        with self._lock:
            self._prune_locked(now)
            if replay_key in self._seen_ids:
                raise SAMLVerificationError("SAML Assertion replay detected")
            if kv is not None:
                try:
                    if kv.get("saml_seen", replay_key) is not None:
                        raise SAMLVerificationError("SAML Assertion replay detected")
                except SAMLVerificationError:
                    raise
                except Exception:
                    _log.debug("failed checking saml_seen in KV", exc_info=True)
            if in_response_to:
                req_key = in_response_to.strip()
                pending = self._pending_requests.pop(req_key, None)
                if pending is None and kv is not None:
                    try:
                        raw_p = kv.get("saml_pending", req_key)
                        if raw_p is not None:
                            doc_p = json.loads(raw_p.decode("utf-8"))
                            pending = (str(doc_p.get("org_id") or ""), float(doc_p.get("exp") or 0.0))
                            kv.delete("saml_pending", req_key)
                    except Exception:
                        pending = None
                elif kv is not None:
                    try:
                        kv.delete("saml_pending", req_key)
                    except Exception:
                        _log.debug("failed deleting saml_pending from KV", exc_info=True)
                if pending is None or pending[0] != config.org_id or pending[1] <= now:
                    raise SAMLVerificationError("invalid or expired InResponseTo request ID")
            elif not config.allow_unsolicited:
                raise SAMLVerificationError("unsolicited SAML response rejected (missing InResponseTo)")
            self._seen_ids[replay_key] = now + replay_ttl
            if kv is not None:
                try:
                    kv.set("saml_seen", replay_key, b"1", ttl_s=replay_ttl)
                except Exception:
                    _log.debug("failed persisting saml_seen in KV", exc_info=True)

        name_id_el = assertion.find(f"./{{{_SAML_NS}}}Subject/{{{_SAML_NS}}}NameID")
        name_id = (name_id_el.text or "").strip() if name_id_el is not None else ""
        if not name_id:
            raise SAMLVerificationError("SAML Assertion missing Subject NameID")

        attributes: dict[str, list[str]] = {}
        for attr in assertion.findall(f"./{{{_SAML_NS}}}AttributeStatement/{{{_SAML_NS}}}Attribute"):
            attr_name = str(attr.attrib.get("Name") or "").strip()
            if not attr_name:
                continue
            vals = [
                (val_el.text or "").strip()
                for val_el in attr.findall(f"./{{{_SAML_NS}}}AttributeValue")
                if (val_el.text or "").strip()
            ]
            if vals:
                attributes.setdefault(attr_name, []).extend(vals)

        role = self._resolve_role(config, attributes)
        iss_hash = hashlib.sha256(config.idp_entity_id.encode("utf-8")).hexdigest()[:8]
        safe_sub = _SAFE_ATTR_RE.sub("_", name_id)
        principal = f"saml/{iss_hash}/{safe_sub}"
        ws_vals = attributes.get(config.workspace_attribute, [])
        workspace_id = ws_vals[0] if ws_vals else "default"
        email_vals = attributes.get("email") or attributes.get("mail") or []
        display = email_vals[0] if email_vals else name_id
        resolved_email = email_vals[0] if email_vals else (name_id if "@" in name_id else None)
        if self._is_scim_user_deactivated(
            external_id=name_id,
            user_name=name_id,
            org_id=config.org_id or "default",
        ):
            raise SAMLVerificationError("SCIM user deactivated")
        groups = self._extract_groups(
            config,
            attributes,
            external_id=name_id,
            user_name=name_id,
            email=resolved_email,
        )

        authority = {
            "speaker_kind": "saml",
            "speaker_id": principal,
            "speaker_display": display,
            "principal_id": principal,
            "authority_tier": "owner" if role == "owner" else "paired",
            "interaction": "non-interactive",
            "role": role,
            "groups": groups,
            "scopes": sorted(ROLE_DEFAULT_SCOPES.get(role, ())),
            "workspace_id": workspace_id,
            "tenant_id": workspace_id,
            "org_id": config.org_id,
            "saml_name_id": name_id,
            "saml_issuer": config.idp_entity_id,
        }
        return authority

    def mint_session_token(self, authority: dict[str, Any], *, ttl_s: float = 28_800.0) -> str:
        """Issue an HMAC-SHA256 signed bearer token encoding a verified SAML authority."""
        now = int(self._clock())
        active_kid, keys = self._get_token_keyring()
        payload = {
            **authority,
            "kid": active_kid,
            "iat": now,
            "exp": now + max(60, int(ttl_s)),
        }
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
        sig = hmac.new(keys[active_kid], b"op-saml-sess:" + b64.encode("ascii"), hashlib.sha256).digest()
        sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
        return f"opsaml_{b64}.{sig_b64}"

    def verify_session_token(self, token: str) -> dict[str, Any] | None:
        """Verify an ``opsaml_...`` bearer token minted by :meth:`mint_session_token`."""
        if not isinstance(token, str) or not token.startswith("opsaml_") or "." not in token or len(token) > _MAX_SAML_TOKEN_LEN:
            return None
        body = token[len("opsaml_") :]
        b64, _, sig_b64 = body.partition(".")
        if not b64 or not sig_b64:
            return None
        try:
            padded = b64 + "=" * (-len(b64) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        _active_kid, keys = self._get_token_keyring()
        kid = payload.get("kid")
        if isinstance(kid, str) and kid:
            candidate_keys = [keys[kid]] if kid in keys else []
        else:
            candidate_keys = list(keys.values())
        msg = b"op-saml-sess:" + b64.encode("ascii")
        verified = False
        for key in candidate_keys:
            expected_sig = hmac.new(key, msg, hashlib.sha256).digest()
            expected_b64 = base64.urlsafe_b64encode(expected_sig).decode("ascii").rstrip("=")
            if hmac.compare_digest(expected_b64, sig_b64):
                verified = True
                break
        if not verified:
            return None
        if int(payload.get("exp") or 0) <= int(self._clock()):
            return None
        name_id = str(payload.get("saml_name_id") or "").strip() or None
        raw_org = payload.get("org_id")
        eff_org = str(raw_org).strip() if isinstance(raw_org, str) and raw_org.strip() else "default"
        if self._is_scim_user_deactivated(
            external_id=name_id,
            user_name=name_id,
            org_id=eff_org,
        ):
            return None
        return payload


_SAML_MIGRATIONS_CACHE_NS = "saml_configs:invalidate"


class SAMLConfigStore:
    """Thread-safe RelationalStore (SQLite / Postgres HA) persistent store of per-org SAML configs + SP engine."""

    def __init__(
        self,
        *,
        state_dir: Path | str | None = None,
        db_path: Path | str | None = None,
        store: Any = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        from openprogram.state.relational import SchemaMigration, open_relational_store

        if state_dir is None:
            from openprogram.state.paths import get_state_dir

            self._state_dir = Path(get_state_dir())
        else:
            self._state_dir = Path(state_dir)
        self._legacy_json_path = self._state_dir / "identity" / "saml_configs.json"
        self._db_path = Path(db_path) if db_path is not None else (self._state_dir / "identity" / "saml_configs.sqlite")
        self._db_path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        self._lock = threading.RLock()
        self._pubsub_drain_lock = threading.Lock()
        self._pubsub_seq = 0
        self._cache: dict[str, dict[str, Any]] = {}
        self._migrations = (
            SchemaMigration(
                version=1,
                description="create saml_configs table",
                sql_sqlite=(
                    "CREATE TABLE IF NOT EXISTS saml_configs ("
                    "org_id TEXT PRIMARY KEY, "
                    "payload_json TEXT NOT NULL, "
                    "updated_at REAL NOT NULL);"
                ),
                sql_postgres=(
                    "CREATE TABLE IF NOT EXISTS saml_configs ("
                    "org_id TEXT PRIMARY KEY, "
                    "payload_json TEXT NOT NULL, "
                    "updated_at DOUBLE PRECISION NOT NULL);"
                ),
            ),
        )
        self._store = store or open_relational_store("saml_configs", self._db_path)
        self._store.apply_migrations("saml_configs", self._migrations)
        self._import_legacy_json_if_empty()
        self.sp = SAMLServiceProvider(clock=clock, state_dir=self._state_dir)

    def close(self) -> None:
        with self._lock:
            self._cache.clear()
            self._store.close()

    def _import_legacy_json_if_empty(self) -> None:
        if not self._legacy_json_path.is_file():
            return
        try:
            row = self._store.fetchone("SELECT COUNT(*) AS cnt FROM saml_configs")
            if row is not None and int(row["cnt"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]) > 0:
                return
            data = json.loads(self._legacy_json_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict) or not data:
            return
        now = time.time()
        with self._lock, self._store.transaction():
            for org_id, raw in data.items():
                if not isinstance(org_id, str) or not org_id.strip() or not isinstance(raw, dict):
                    continue
                encoded = json.dumps(raw, sort_keys=True)
                self._store.execute(
                    "INSERT INTO saml_configs (org_id, payload_json, updated_at) "
                    "VALUES (?, ?, ?) ON CONFLICT(org_id) DO NOTHING",
                    (org_id.strip(), encoded, now),
                )

    @staticmethod
    def _publish_invalidation(org_id: str) -> None:
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                get_state_backend_adapter().publish(_SAML_MIGRATIONS_CACHE_NS, org_id)
        except Exception:
            logging.getLogger(__name__).debug("SAML pubsub invalidation skipped", exc_info=True)

    def _drain_invalidations(self) -> None:
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if not distributed_coordination_enabled():
                return
            all_events: list[tuple[int, Any]] = []
            saturated = False
            with self._pubsub_drain_lock:
                adapter = get_state_backend_adapter()
                for page in range(64):
                    events = adapter.replay_since(_SAML_MIGRATIONS_CACHE_NS, self._pubsub_seq, limit=64)
                    if not events:
                        break
                    last_seq = int(events[-1][0])
                    if last_seq <= self._pubsub_seq:
                        break
                    self._pubsub_seq = last_seq
                    all_events.extend(events)
                    if len(events) < 64:
                        break
                else:
                    saturated = True
            if not all_events and not saturated:
                return
            with self._lock:
                if saturated:
                    self._cache.clear()
                    return
                for _seq, target_org in all_events:
                    clean = str(target_org or "").strip()
                    if clean == "*":
                        self._cache.clear()
                    elif clean:
                        self._cache.pop(clean, None)
        except Exception:
            logging.getLogger(__name__).debug("SAML pubsub drain skipped", exc_info=True)

    def _deserialize_config(self, clean_org: str, raw: dict[str, Any]) -> SAMLConfig:
        hydrated = dict(raw)
        sec = hydrated.get("signing_secret")
        if is_envelope(sec):
            try:
                hydrated["signing_secret"] = decrypt_bytes(
                    sec,
                    state_dir=self._state_dir,
                    aad=f"saml:{clean_org}".encode("utf-8"),
                ).decode("utf-8")
            except Exception:
                hydrated["signing_secret"] = ""
        return SAMLConfig.from_dict(clean_org, hydrated)

    def put_config(self, config: SAMLConfig) -> SAMLConfig:
        raw = config.to_dict(redact_secrets=False)
        if config.signing_secret:
            raw["signing_secret"] = encrypt_bytes(
                config.signing_secret.encode("utf-8"),
                state_dir=self._state_dir,
                aad=f"saml:{config.org_id}".encode("utf-8"),
            )
        encoded = json.dumps(raw, sort_keys=True)
        now = time.time()
        clean_org = config.org_id.strip()
        with self._lock, self._store.transaction():
            self._store.execute(
                "INSERT INTO saml_configs (org_id, payload_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(org_id) DO UPDATE SET payload_json = excluded.payload_json, updated_at = excluded.updated_at",
                (clean_org, encoded, now),
            )
            self._cache[clean_org] = raw
        self._publish_invalidation(clean_org)
        return config

    def get_config(self, org_id: str) -> SAMLConfig | None:
        clean_org = org_id.strip()
        if not clean_org:
            return None
        self._drain_invalidations()
        with self._lock:
            raw = self._cache.get(clean_org)
            if raw is None:
                row = self._store.fetchone(
                    "SELECT payload_json FROM saml_configs WHERE org_id = ?",
                    (clean_org,),
                )
                if row is None:
                    return None
                try:
                    raw = json.loads(str(row["payload_json"]))
                except Exception:
                    return None
                if not isinstance(raw, dict):
                    return None
                self._cache[clean_org] = raw
        return self._deserialize_config(clean_org, raw)

    def delete_config(self, org_id: str) -> bool:
        clean_org = org_id.strip()
        if not clean_org:
            return False
        with self._lock, self._store.transaction():
            cur = self._store.execute("DELETE FROM saml_configs WHERE org_id = ?", (clean_org,))
            self._cache.pop(clean_org, None)
            deleted = int(getattr(cur, "rowcount", 0) or 0) > 0
        self._publish_invalidation(clean_org)
        return deleted

    def list_configs(self) -> list[SAMLConfig]:
        self._drain_invalidations()
        with self._lock:
            rows = self._store.fetchall("SELECT org_id, payload_json FROM saml_configs ORDER BY org_id ASC")
        out: list[SAMLConfig] = []
        for row in rows:
            oid = str(row["org_id"]).strip()
            try:
                raw = json.loads(str(row["payload_json"]))
            except Exception:
                continue
            if isinstance(raw, dict):
                out.append(self._deserialize_config(oid, raw))
        return out

    def verify_session_token(self, token: str) -> dict[str, Any] | None:
        return self.sp.verify_session_token(token)


_SAML_LOCK = threading.Lock()
_DEFAULT_SAML_STORE: SAMLConfigStore | None = None


def get_saml_config_store() -> SAMLConfigStore:
    """Return the process-wide :class:`SAMLConfigStore` singleton."""
    global _DEFAULT_SAML_STORE
    with _SAML_LOCK:
        if _DEFAULT_SAML_STORE is None:
            _DEFAULT_SAML_STORE = SAMLConfigStore()
        return _DEFAULT_SAML_STORE


def reset_saml_config_store() -> None:
    """Reset the process-wide :class:`SAMLConfigStore` singleton."""
    global _DEFAULT_SAML_STORE
    with _SAML_LOCK:
        _DEFAULT_SAML_STORE = None


__all__ = [
    "SAMLConfig",
    "SAMLConfigStore",
    "SAMLServiceProvider",
    "SAMLVerificationError",
    "get_saml_config_store",
    "reset_saml_config_store",
    "sign_saml_xml",
]
