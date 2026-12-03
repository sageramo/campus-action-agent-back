"""PWA Web Push (RFC 8291 aes128gcm + RFC 8292 VAPID ES256) with zero external push SDK.

Enables iOS Home-Screen PWA (iOS 16.4+) and desktop/Android browsers to receive lock-screen
notifications natively through APNs/browser push endpoints without native app packaging.
"""
from __future__ import annotations

import base64
import json
import os
import secrets
import struct
import threading
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .storage import get_app_meta, set_app_meta, utc_now_iso

VAPID_META_KEY = "vapid_keys_v1"
DEFAULT_VAPID_SUBJECT = "https://sageramo.github.io/zhinengtijie/"
RECORD_SIZE = 4096
_VAPID_LOCK = threading.Lock()


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    cleaned = str(text or "").strip()
    if not cleaned:
        raise ValueError("base64url 文本为空")
    padded = cleaned + "=" * (-len(cleaned) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _public_uncompressed(pub: ec.EllipticCurvePublicKey) -> bytes:
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def _load_private_key(raw: str) -> ec.EllipticCurvePrivateKey:
    text = raw.strip()
    if "BEGIN" in text:
        loaded = serialization.load_pem_private_key(text.encode("utf-8"), password=None)
        if not isinstance(loaded, ec.EllipticCurvePrivateKey):
            raise ValueError("VAPID 私钥必须是 P-256 椭圆曲线密钥")
        return loaded
    raw_bytes = b64url_decode(text)
    if len(raw_bytes) != 32:
        raise ValueError("VAPID 原始私钥必须是 32 字节")
    return ec.derive_private_key(int.from_bytes(raw_bytes, "big"), ec.SECP256R1())


def _serialize_keypair(priv: ec.EllipticCurvePrivateKey) -> dict[str, str]:
    d_bytes = priv.private_numbers().private_value.to_bytes(32, "big")
    pub_bytes = _public_uncompressed(priv.public_key())
    return {
        "private_d_b64": b64url_encode(d_bytes),
        "public_uncompressed_b64": b64url_encode(pub_bytes),
    }


def _subject() -> str:
    subj = os.environ.get("SIXU_VAPID_SUBJECT", "").strip()
    lower = subj.lower()
    if not subj or lower.endswith(".local") or lower.endswith("@localhost"):
        return DEFAULT_VAPID_SUBJECT
    return subj


def get_vapid_keys() -> tuple[ec.EllipticCurvePrivateKey, str, str]:
    """Return (private_key, public_b64url_65B, subject).

    Reads SIXU_VAPID_PRIVATE_KEY if configured; otherwise lazily generates and persists
    a stable P-256 keypair in `app_meta` so keys survive restarts when backed by PostgreSQL.
    """
    env_priv = os.environ.get("SIXU_VAPID_PRIVATE_KEY", "").strip()
    if env_priv:
        priv = _load_private_key(env_priv)
        env_pub = os.environ.get("SIXU_VAPID_PUBLIC_KEY", "").strip()
        pub_b64 = env_pub or b64url_encode(_public_uncompressed(priv.public_key()))
        return priv, pub_b64, _subject()

    with _VAPID_LOCK:
        stored = get_app_meta(VAPID_META_KEY)
        if stored:
            try:
                parsed = json.loads(stored)
                if isinstance(parsed, dict) and parsed.get("private_d_b64"):
                    priv = _load_private_key(str(parsed["private_d_b64"]))
                    pub_b64 = b64url_encode(_public_uncompressed(priv.public_key()))
                    return priv, pub_b64, _subject()
            except Exception:
                pass
        priv = ec.generate_private_key(ec.SECP256R1())
        record = _serialize_keypair(priv)
        set_app_meta(VAPID_META_KEY, json.dumps(record), utc_now_iso())
        return priv, record["public_uncompressed_b64"], _subject()


def vapid_public_key() -> str:
    _, pub_b64, _ = get_vapid_keys()
    return pub_b64


def encrypt_web_push(payload: bytes, p256dh_b64: str, auth_b64: str) -> bytes:
    """Encrypt payload bytes strictly per RFC 8291 (aes128gcm content coding)."""
    if not isinstance(payload, (bytes, bytearray)):
        raise TypeError("payload 必须是 bytes")
    ua_pub_bytes = b64url_decode(p256dh_b64)
    if len(ua_pub_bytes) != 65 or ua_pub_bytes[0] != 0x04:
        raise ValueError("订阅公钥 p256dh 格式无效")
    auth_secret = b64url_decode(auth_b64)
    if len(auth_secret) != 16:
        raise ValueError("订阅密钥 auth 长度必须为 16 字节")

    ua_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub_bytes)
    as_priv = ec.generate_private_key(ec.SECP256R1())
    as_pub_bytes = _public_uncompressed(as_priv.public_key())

    shared_secret = as_priv.exchange(ec.ECDH(), ua_pub)
    salt = secrets.token_bytes(16)

    prk_info = b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=prk_info,
    ).derive(shared_secret)

    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)

    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)

    plaintext = bytes(payload) + b"\x02"
    ciphertext = AESGCM(cek).encrypt(nonce, plaintext, None)
    header = salt + struct.pack("!I", RECORD_SIZE) + bytes([len(as_pub_bytes)]) + as_pub_bytes
    return header + ciphertext


def vapid_auth_header(endpoint: str, *, now: int | None = None) -> str:
    """Build RFC 8292 `vapid t=<jwt>, k=<pub>` Authorization header for an endpoint."""
    parsed = urlparse(endpoint)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        raise ValueError("推送 endpoint 必须是完整的 https:// 地址")
    port = parsed.port
    aud = f"https://{host}" if port in (None, 443) else f"https://{host}:{port}"
    priv, pub_b64, subj = get_vapid_keys()
    issued_at = int(time.time()) if now is None else int(now)

    jwt_header = b64url_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8"))
    jwt_claims = b64url_encode(
        json.dumps({"aud": aud, "exp": issued_at + 43200, "sub": subj}, separators=(",", ":")).encode("utf-8")
    )
    signing_input = f"{jwt_header}.{jwt_claims}".encode("ascii")
    der_sig = priv.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    jwt = f"{jwt_header}.{jwt_claims}.{b64url_encode(raw_sig)}"
    return f"vapid t={jwt}, k={pub_b64}"


def validate_push_subscription(sub: object) -> dict[str, Any]:
    """Validate incoming browser PushSubscription JSON without trusting client metadata."""
    if not isinstance(sub, dict):
        raise ValueError("推送订阅数据必须是 JSON 对象")
    from .proactive import validate_public_url

    endpoint = validate_public_url(str(sub.get("endpoint") or "").strip(), verify_dns=False)
    if not endpoint.startswith("https://"):
        raise ValueError("Web Push 订阅地址必须使用 https://")

    keys = sub.get("keys")
    if not isinstance(keys, dict):
        raise ValueError("订阅缺少 keys 字段")
    p256dh = str(keys.get("p256dh") or "").strip()
    auth = str(keys.get("auth") or "").strip()
    try:
        ua_pub = b64url_decode(p256dh)
    except Exception as exc:
        raise ValueError("订阅公钥 p256dh 无法解码") from exc
    if len(ua_pub) != 65 or ua_pub[0] != 0x04:
        raise ValueError("订阅公钥 p256dh 必须是 65 字节未压缩 P-256 点")
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_pub)
    except Exception as exc:
        raise ValueError("订阅公钥 p256dh 不是合法的 P-256 公钥") from exc

    try:
        auth_bytes = b64url_decode(auth)
    except Exception as exc:
        raise ValueError("订阅密钥 auth 无法解码") from exc
    if len(auth_bytes) != 16:
        raise ValueError("订阅密钥 auth 必须是 16 字节")

    label = str(sub.get("label") or "本机设备").strip()[:60] or "本机设备"
    return {
        "endpoint": endpoint,
        "keys": {"p256dh": b64url_encode(ua_pub), "auth": b64url_encode(auth_bytes)},
        "label": label,
        "updated_at": utc_now_iso(),
    }


WebPushSender = Callable[[str, bytes, dict[str, str]], tuple[int, str]]


def _default_web_push_send(endpoint: str, body: bytes, headers: dict[str, str]) -> tuple[int, str]:
    from .proactive import validate_public_url

    checked = validate_public_url(endpoint, verify_dns=True)
    req = Request(checked, data=body, headers=headers, method="POST")
    try:
        with urlopen(req, timeout=10) as resp:
            status = getattr(resp, "status", 200) or 200
            return int(status), ""
    except HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(512).decode("utf-8", errors="ignore").strip()
        except Exception:
            pass
        return int(exc.code), detail or str(exc.reason or "HTTP error")
    except URLError as exc:
        return 0, str(exc.reason or exc)


def send_web_push(sub: dict[str, Any], payload: dict[str, Any], *, sender: WebPushSender | None = None) -> tuple[bool, int, str]:
    """Encrypt and dispatch one Web Push message. Returns (ok, status_code, error_message)."""
    try:
        endpoint = str(sub.get("endpoint") or "").strip()
        keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
        body = encrypt_web_push(
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            str(keys.get("p256dh") or ""),
            str(keys.get("auth") or ""),
        )
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Encoding": "aes128gcm",
            "Content-Length": str(len(body)),
            "TTL": "86400",
            "Urgency": "high",
            "Authorization": vapid_auth_header(endpoint),
            "User-Agent": "sixu-reach/1",
        }
        status, err = (sender or _default_web_push_send)(endpoint, body, headers)
        if 200 <= status < 300:
            return True, status, ""
        if status in (404, 410):
            return False, status, "订阅已失效"
        return False, status, (err or f"推送返回状态 {status}")[:160]
    except Exception as exc:
        return False, 0, str(exc)[:160]
