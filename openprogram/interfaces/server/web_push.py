"""Web Push from this computer to the owner's phones and browsers.

A phone that opens OpenProgram over https, usually added to its Home Screen,
subscribes here; when a top-level conversation needs the owner, has a reply
ready or stops with an error, this computer encrypts a short notice and
posts it to that browser's push service (Apple, Google, Mozilla, Microsoft).
No server of ours sits in between: the key pair that signs the requests
(VAPID, RFC 8292) is made on this computer, and the payload is encrypted
for the subscribing browser alone (RFC 8291, ``aes128gcm``). The design is
dsh-mobile's Web Push: generic, localized text with no conversation content,
per-category switches, and a subscription that ends with its device.

State lives in ``<state dir>/web_push/``: ``vapid.pem`` (the private key)
and ``subscriptions.json``; both are the owner's only.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import struct
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE, replace_file

_log = logging.getLogger(__name__)

CATEGORIES = ("attention", "replies", "failures")
_TEXT = {
    "attention": ("A conversation needs you", "有对话在等你"),
    "replies": ("A reply is ready", "回复好了"),
    "failures": ("A conversation stopped with an error", "有对话出错停下了"),
    "test": ("Notifications are on", "通知已打开"),
}
# Push services browsers subscribe to. A subscription naming any other host is
# refused, so a page cannot make this computer post to an address it chose.
_PUSH_HOSTS = ("push.apple.com", "fcm.googleapis.com", "push.services.mozilla.com", "notify.windows.com")
_SUBJECT = "https://github.com/Fzkuji/OpenProgram"
_TTL_SECONDS = 1800
_RECORD_SIZE = 4096
_MAX_PAYLOAD = 3000

_lock = threading.Lock()
_stores_lock = threading.Lock()
_non_empty_lock = threading.Lock()
_sent: dict[str, int] = {}
_device_alive: Callable[[str], bool] | None = None
_stores: dict[tuple[str, str], Any] = {}
_non_empty_hints: dict[tuple[str, str], tuple[bool, float]] = {}
_NEGATIVE_HINT_TTL_S = 5.0


def set_device_check(alive: Callable[[str], bool] | None) -> None:
    """How to tell a paired device still exists; its subscriptions go with it."""
    global _device_alive
    _device_alive = alive


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _dir() -> Path:
    from openprogram.state.paths import get_state_dir

    path = get_state_dir() / "web_push"
    path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
    return path


def _write_private(path: Path, data: bytes) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    replace_file(temporary, path)


# ── keys ─────────────────────────────────────────────────────────────

def _private_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    path = _dir() / "vapid.pem"
    with _lock:
        try:
            return serialization.load_pem_private_key(path.read_bytes(), password=None)
        except (OSError, ValueError):
            key = ec.generate_private_key(ec.SECP256R1())
            _write_private(path, key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
            ))
            return key


def _point(public_key) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def public_key() -> str:
    """The application server key a browser subscribes with (base64url)."""
    return _b64(_point(_private_key().public_key()))


def _vapid_header(endpoint: str) -> str:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    parts = urlsplit(endpoint)
    claims = {"aud": f"{parts.scheme}://{parts.netloc}", "exp": int(time.time()) + 12 * 3600, "sub": _SUBJECT}
    signing_input = (_b64(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
                     + "." + _b64(json.dumps(claims, separators=(",", ":")).encode()))
    key = _private_key()
    r, s = decode_dss_signature(key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256())))
    token = signing_input + "." + _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={token}, k={_b64(_point(key.public_key()))}"


def encrypt(payload: bytes, p256dh: str, auth: str) -> bytes:
    """``aes128gcm`` content for one subscription (RFC 8291), one record."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    receiver = _unb64(p256dh)
    secret = _unb64(auth)
    ephemeral = ec.generate_private_key(ec.SECP256R1())
    sender = _point(ephemeral.public_key())
    shared = ephemeral.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), receiver))
    ikm = HKDF(hashes.SHA256(), 32, secret, b"WebPush: info\x00" + receiver + sender).derive(shared)
    salt = os.urandom(16)
    cek = HKDF(hashes.SHA256(), 16, salt, b"Content-Encoding: aes128gcm\x00").derive(ikm)
    nonce = HKDF(hashes.SHA256(), 12, salt, b"Content-Encoding: nonce\x00").derive(ikm)
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)
    return salt + struct.pack("!IB", _RECORD_SIZE, len(sender)) + sender + body


# ── subscriptions ────────────────────────────────────────────────────

def valid_endpoint(endpoint: object) -> bool:
    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        return False
    parts = urlsplit(endpoint)
    host = (parts.hostname or "").lower()
    return (parts.scheme == "https" and parts.port in (None, 443) and not parts.username
            and any(host == allowed or host.endswith("." + allowed) for allowed in _PUSH_HOSTS))


def subscription_id(endpoint: str) -> str:
    return hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:24]


def _store_cache_key() -> tuple[str, str]:
    from openprogram.state.relational import configured_relational_dialect

    return (configured_relational_dialect(), str(_dir()))


def _set_non_empty_hint(cache_key: tuple[str, str], value: bool) -> None:
    with _non_empty_lock:
        if len(_non_empty_hints) >= 32:
            _non_empty_hints.clear()
        _non_empty_hints[cache_key] = (bool(value), time.monotonic())


def _get_store():
    from openprogram.state.relational import configured_relational_dialect, open_relational_store

    push_dir = _dir()
    dialect = configured_relational_dialect()
    cache_key = (dialect, str(push_dir))
    with _stores_lock:
        store = _stores.get(cache_key)
        if store is not None:
            return store
    created = open_relational_store("web_push", push_dir / "web_push.db", dialect=dialect)
    with created.transaction():
        created.execute(
            """
            CREATE TABLE IF NOT EXISTS web_push_subscriptions (
                sub_id TEXT PRIMARY KEY,
                endpoint TEXT NOT NULL UNIQUE,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                device_id TEXT,
                lang TEXT NOT NULL DEFAULT 'en',
                categories_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        created.execute(
            "CREATE INDEX IF NOT EXISTS idx_web_push_device_id ON web_push_subscriptions(device_id)"
        )
        cnt_row = created.fetchone("SELECT COUNT(*) AS cnt FROM web_push_subscriptions")
        cnt_existing = int((cnt_row or {}).get("cnt") or 0)
        if cnt_existing == 0:
            legacy_path = push_dir / "subscriptions.json"
            try:
                raw_legacy = json.loads(legacy_path.read_text(encoding="utf-8")) if legacy_path.is_file() else {}
            except (OSError, ValueError):
                raw_legacy = {}
            if isinstance(raw_legacy, dict):
                now_ts = time.time()
                for _sub_key, rec in raw_legacy.items():
                    if not isinstance(rec, dict) or not valid_endpoint(rec.get("endpoint")):
                        continue
                    p256dh = rec.get("p256dh")
                    auth = rec.get("auth")
                    if not (isinstance(p256dh, str) and isinstance(auth, str)):
                        continue
                    canon_id = subscription_id(str(rec["endpoint"]))
                    cats = rec.get("categories")
                    chosen = [c for c in CATEGORIES if isinstance(cats, list) and c in set(cats)] or list(CATEGORIES)
                    created.execute(
                        """
                        INSERT INTO web_push_subscriptions (
                            sub_id, endpoint, p256dh, auth, device_id, lang,
                            categories_json, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (endpoint) DO NOTHING
                        """,
                        (
                            canon_id,
                            str(rec["endpoint"]),
                            p256dh,
                            auth,
                            str(rec["device_id"]) if rec.get("device_id") is not None else None,
                            "zh" if str(rec.get("lang") or "").startswith("zh") else "en",
                            json.dumps(chosen),
                            float(rec.get("created_at") or now_ts),
                            now_ts,
                        ),
                    )
                    cnt_existing += 1
        _set_non_empty_hint(cache_key, cnt_existing > 0)
    evicted = None
    with _stores_lock:
        existing_store = _stores.get(cache_key)
        if existing_store is not None:
            created_to_close = created
            store = existing_store
        else:
            if len(_stores) >= 16:
                old_key = next(iter(_stores))
                evicted = _stores.pop(old_key, None)
            _stores[cache_key] = created
            created_to_close = None
            store = created
    if created_to_close is not None:
        try:
            created_to_close.close()
        except Exception:
            _log.debug("failed closing redundant web_push store", exc_info=True)
    if evicted is not None:
        try:
            evicted.close()
        except Exception:
            _log.debug("failed closing evicted web_push store", exc_info=True)
    return store


def _row_to_record(row: Any) -> dict[str, Any]:
    try:
        cats_raw = json.loads(str(row["categories_json"] or "[]"))
    except ValueError:
        cats_raw = []
    chosen = [name for name in CATEGORIES if isinstance(cats_raw, list) and name in set(cats_raw)]
    return {
        "endpoint": str(row["endpoint"]),
        "p256dh": str(row["p256dh"]),
        "auth": str(row["auth"]),
        "device_id": str(row["device_id"]) if row["device_id"] is not None else None,
        "lang": "zh" if str(row["lang"] or "").startswith("zh") else "en",
        "categories": chosen,
        "created_at": float(row["created_at"]),
    }


def _load() -> dict[str, dict[str, Any]]:
    store = _get_store()
    rows = store.fetchall(
        """
        SELECT sub_id, endpoint, p256dh, auth, device_id, lang, categories_json, created_at
        FROM web_push_subscriptions
        ORDER BY created_at ASC
        """
    )
    return {str(r["sub_id"]): _row_to_record(r) for r in rows}


def _save(subscriptions: dict[str, dict[str, Any]]) -> None:
    store = _get_store()
    now_ts = time.time()
    keep_ids = set(subscriptions.keys())
    with store.transaction():
        existing_rows = store.fetchall("SELECT sub_id FROM web_push_subscriptions")
        for r in existing_rows:
            sid = str(r["sub_id"])
            if sid not in keep_ids:
                store.execute("DELETE FROM web_push_subscriptions WHERE sub_id = ?", (sid,))
        for sid, rec in subscriptions.items():
            cats = rec.get("categories")
            chosen = [c for c in CATEGORIES if isinstance(cats, list) and c in set(cats)]
            store.execute(
                """
                INSERT INTO web_push_subscriptions (
                    sub_id, endpoint, p256dh, auth, device_id, lang,
                    categories_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (sub_id) DO UPDATE SET
                    endpoint = excluded.endpoint,
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    device_id = excluded.device_id,
                    lang = excluded.lang,
                    categories_json = excluded.categories_json,
                    updated_at = excluded.updated_at
                """,
                (
                    str(sid),
                    str(rec["endpoint"]),
                    str(rec["p256dh"]),
                    str(rec["auth"]),
                    str(rec["device_id"]) if rec.get("device_id") is not None else None,
                    "zh" if str(rec.get("lang") or "").startswith("zh") else "en",
                    json.dumps(chosen),
                    float(rec.get("created_at") or now_ts),
                    now_ts,
                ),
            )


def save_subscription(subscription: dict, *, device_id: str | None, lang: str,
                      categories: Iterable[str] | None) -> dict[str, Any]:
    """Add or update this browser's subscription; returns what it receives."""
    endpoint = subscription.get("endpoint")
    keys = subscription.get("keys") or {}
    if not valid_endpoint(endpoint):
        raise ValueError("unsupported_push_service")
    p256dh, auth = keys.get("p256dh"), keys.get("auth")
    if not (isinstance(p256dh, str) and isinstance(auth, str) and len(_unb64(p256dh)) == 65 and len(_unb64(auth)) == 16):
        raise ValueError("invalid_subscription")
    with _lock:
        store = _get_store()
        key = subscription_id(endpoint)
        prev_row = store.fetchone(
            "SELECT categories_json, created_at FROM web_push_subscriptions WHERE sub_id = ?",
            (key,),
        )
        if categories is None:
            if prev_row is not None:
                try:
                    prev_cats = json.loads(str(prev_row["categories_json"] or "[]"))
                except ValueError:
                    prev_cats = []
                chosen = [name for name in CATEGORIES if isinstance(prev_cats, list) and name in set(prev_cats)]
            else:
                chosen = list(CATEGORIES)
        else:
            wanted = set(categories)
            chosen = [name for name in CATEGORIES if name in wanted]
        now_ts = time.time()
        created_ts = float(prev_row["created_at"]) if prev_row is not None else now_ts
        with store.transaction():
            store.execute(
                """
                INSERT INTO web_push_subscriptions (
                    sub_id, endpoint, p256dh, auth, device_id, lang,
                    categories_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (sub_id) DO UPDATE SET
                    endpoint = excluded.endpoint,
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    device_id = excluded.device_id,
                    lang = excluded.lang,
                    categories_json = excluded.categories_json,
                    updated_at = excluded.updated_at
                """,
                (
                    key,
                    endpoint,
                    p256dh,
                    auth,
                    str(device_id) if device_id is not None else None,
                    "zh" if lang.startswith("zh") else "en",
                    json.dumps(chosen),
                    created_ts,
                    now_ts,
                ),
            )
    _set_non_empty_hint(_store_cache_key(), True)
    return {"categories": chosen}


def remove_subscription(endpoint: str) -> bool:
    with _lock:
        store = _get_store()
        key = subscription_id(endpoint)
        row = store.fetchone("SELECT 1 FROM web_push_subscriptions WHERE sub_id = ?", (key,))
        if row is None:
            return False
        with store.transaction():
            store.execute("DELETE FROM web_push_subscriptions WHERE sub_id = ?", (key,))
        rem = store.fetchone("SELECT 1 FROM web_push_subscriptions LIMIT 1")
    _set_non_empty_hint(_store_cache_key(), rem is not None)
    return True


def forget_devices(alive: Callable[[str], bool]) -> None:
    """Drop the subscriptions of revoked or expired paired devices."""
    with _lock:
        store = _get_store()
        rows = store.fetchall(
            "SELECT sub_id, device_id FROM web_push_subscriptions WHERE device_id IS NOT NULL"
        )
        dead_ids = [str(r["sub_id"]) for r in rows if not alive(str(r["device_id"]))]
        if dead_ids:
            with store.transaction():
                for sid in dead_ids:
                    store.execute("DELETE FROM web_push_subscriptions WHERE sub_id = ?", (sid,))
            rem = store.fetchone("SELECT 1 FROM web_push_subscriptions LIMIT 1")
            _set_non_empty_hint(_store_cache_key(), rem is not None)


# ── sending ──────────────────────────────────────────────────────────

def _payload(kind: str, lang: str, session_id: str | None, tag: str) -> bytes:
    english, chinese = _TEXT[kind]
    body = {
        "title": "OpenProgram",
        "body": chinese if lang == "zh" else english,
        "url": f"/s/{session_id}" if session_id else "/chat",
        "tag": tag,
    }
    return json.dumps(body, ensure_ascii=False).encode("utf-8")[:_MAX_PAYLOAD]


def _post(record: dict[str, Any], kind: str, session_id: str | None, tag: str) -> int:
    import httpx

    payload = encrypt(_payload(kind, record.get("lang", "en"), session_id, tag), record["p256dh"], record["auth"])
    headers = {
        "Authorization": _vapid_header(record["endpoint"]),
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "TTL": str(_TTL_SECONDS),
        "Urgency": "high" if kind in {"attention", "failures"} else "normal",
        "Topic": hashlib.sha256(tag.encode()).hexdigest()[:32],
    }
    with httpx.Client(trust_env=False, timeout=10.0, follow_redirects=False) as client:
        return client.post(record["endpoint"], content=payload, headers=headers).status_code


def _fallback_mesh_wake(
    kind: str,
    *,
    session_id: str | None,
    tag: str,
    failed_records: list[dict[str, Any]],
) -> int:
    """Relay wake notice over E2EE P2P mesh peers when Web Push endpoints are blocked/unreachable."""
    from openprogram.state.mesh_use import mesh_in_use

    if not failed_records or not mesh_in_use():
        return 0
    try:
        from openprogram.operations.mesh.coordinator import get_mesh_coordinator

        coord = get_mesh_coordinator()
    except Exception:
        return 0
    notices: dict[str, Any] = {}
    for lang_key in sorted({str(rec.get("lang") or "en") for rec in failed_records}):
        try:
            notices[lang_key] = json.loads(_payload(kind, lang_key, session_id, tag).decode("utf-8"))
        except Exception:
            continue
    wake_payload = {
        "type": "mesh.web_push_wake",
        "kind": kind,
        "session_id": session_id,
        "tag": tag,
        "device_ids": [str(rec["device_id"]) for rec in failed_records if rec.get("device_id")],
        "notices": notices,
        "ts": time.time(),
    }
    try:
        res = coord.submit_continuity_push(wake_payload, timeout_s=1.5)
        ok_cnt = int((res or {}).get("ok") or 0)
        if ok_cnt > 0:
            _log.info("web push P2P mesh wake delivered via %d paired peer(s)", ok_cnt)
        return min(len(failed_records), max(0, ok_cnt))
    except Exception:
        _log.debug("web push P2P mesh wake fallback failed", exc_info=True)
        return 0


def send(kind: str, *, session_id: str | None = None, tag: str | None = None,
         only_endpoint: str | None = None) -> int:
    """Post one notice to every subscription that takes ``kind``; returns how many accepted."""
    if _device_alive is not None:
        forget_devices(_device_alive)
    with _lock:
        subscriptions = _load()
    targets = [
        record for record in subscriptions.values()
        if valid_endpoint(record.get("endpoint"))
        and (record["endpoint"] == only_endpoint if only_endpoint else kind in record.get("categories", ()))
    ]
    eff_tag = tag or f"{kind}:{session_id or ''}"
    accepted, gone = 0, []
    failed_records: list[dict[str, Any]] = []
    for record in targets:
        try:
            status = _post(record, kind, session_id, eff_tag)
        except Exception as exc:  # noqa: BLE001 - one phone's failure never stops the others
            _log.info("web push to %s failed: %s", urlsplit(record["endpoint"]).hostname, type(exc).__name__)
            failed_records.append(record)
            continue
        if status in (404, 410):
            gone.append(record["endpoint"])
        elif 200 <= status < 300:
            accepted += 1
        else:
            _log.info("web push to %s answered %s", urlsplit(record["endpoint"]).hostname, status)
            failed_records.append(record)
    for endpoint in gone:
        remove_subscription(endpoint)
    if failed_records and only_endpoint is None:
        accepted += _fallback_mesh_wake(
            kind,
            session_id=session_id,
            tag=eff_tag,
            failed_records=failed_records,
        )
    return accepted


def kind_of(frame: dict) -> tuple[str, str, str] | None:
    """What an ``execution.updated`` frame tells the owner, if anything:
    ``(kind, session_id, dedupe key)``. Only top-level conversations count."""
    if not isinstance(frame, dict) or frame.get("type") != "execution.updated":
        return None
    execution = frame.get("execution") or {}
    if execution.get("parent_execution_id") or not execution.get("session_id"):
        return None
    status, reason = execution.get("status"), execution.get("reason_code")
    if status == "paused" and reason in {"wait_open", "system_access_required"}:
        kind = "attention"
    elif status == "completed":
        kind = "replies"
    elif status == "failed":
        kind = "failures"
    else:
        return None
    return kind, str(execution["session_id"]), f"{execution.get('execution_id')}:{execution.get('status_version')}"


def on_frame(frame: dict) -> None:
    """Event-bus hook: send in the background, once per execution version."""
    found = kind_of(frame)
    if found is None:
        return
    kind, session_id, key = found
    cache_key = _store_cache_key()
    with _non_empty_lock:
        hint = _non_empty_hints.get(cache_key)
    if (
        hint is not None
        and hint[0] is False
        and cache_key[0] != "postgres"
        and (time.monotonic() - hint[1]) < _NEGATIVE_HINT_TTL_S
    ):
        return
    with _lock:
        if key in _sent:
            return
        if len(_sent) > 2048:
            _sent.clear()
        _sent[key] = 1
    threading.Thread(target=send, args=(kind,), kwargs={"session_id": session_id},
                     daemon=True, name="web-push").start()


__all__ = ["CATEGORIES", "encrypt", "forget_devices", "kind_of", "on_frame", "public_key",
           "remove_subscription", "save_subscription", "send", "set_device_check", "subscription_id", "valid_endpoint"]
