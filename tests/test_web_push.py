"""End-to-end cryptographic and API verification for Web Push (RFC 8291/8292)."""
from __future__ import annotations

import json
import os
import secrets
import struct
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from campus_agent import proactive, storage, web_push
from campus_agent.auth import register_user
from campus_agent.layers import validate_snapshot_v3
from campus_agent.reach_api import reach_state, subscribe_web_push, test_push, unsubscribe_web_push


def _decrypt_aes128gcm(blob: bytes, ua_priv: ec.EllipticCurvePrivateKey, auth_secret: bytes) -> bytes:
    """Reference RFC 8291 client-side decryption to prove wire-level interoperability."""
    salt = blob[:16]
    rs = struct.unpack("!I", blob[16:20])[0]
    idlen = blob[20]
    assert rs == 4096 and idlen == 65
    as_pub_bytes = blob[21 : 21 + idlen]
    ciphertext = blob[21 + idlen :]
    ua_pub_bytes = ua_priv.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    as_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub_bytes)
    shared = ua_priv.exchange(ec.ECDH(), as_pub)
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes,
    ).derive(shared)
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
    padded = AESGCM(cek).decrypt(nonce, ciphertext, None)
    assert padded.endswith(b"\x02")
    return padded[:-1]


class WebPushTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_db = os.environ.get("SIXU_DB_PATH")
        self._prev_vapid = os.environ.get("SIXU_VAPID_PRIVATE_KEY")
        os.environ["SIXU_DB_PATH"] = str(Path(self._tmp.name) / "test.db")
        os.environ.pop("SIXU_VAPID_PRIVATE_KEY", None)
        storage.init_db()

    def tearDown(self) -> None:
        if self._prev_db is not None:
            os.environ["SIXU_DB_PATH"] = self._prev_db
        else:
            os.environ.pop("SIXU_DB_PATH", None)
        if self._prev_vapid is not None:
            os.environ["SIXU_VAPID_PRIVATE_KEY"] = self._prev_vapid
        else:
            os.environ.pop("SIXU_VAPID_PRIVATE_KEY", None)
        self._tmp.cleanup()

    def _client_sub(self, endpoint: str = "https://web.push.apple.com/QTestEndpoint123"):
        ua_priv = ec.generate_private_key(ec.SECP256R1())
        ua_pub_bytes = ua_priv.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        auth_secret = secrets.token_bytes(16)
        sub = {
            "endpoint": endpoint,
            "keys": {
                "p256dh": web_push.b64url_encode(ua_pub_bytes),
                "auth": web_push.b64url_encode(auth_secret),
            },
            "label": "iPhone 主屏幕",
        }
        return ua_priv, auth_secret, sub

    def test_vapid_persists_in_app_meta_and_signs_valid_jwt(self) -> None:
        pub1 = web_push.vapid_public_key()
        pub2 = web_push.vapid_public_key()
        self.assertEqual(pub1, pub2)
        self.assertEqual(len(web_push.b64url_decode(pub1)), 65)

        header = web_push.vapid_auth_header("https://web.push.apple.com/QAbc", now=1_700_000_000)
        self.assertTrue(header.startswith("vapid t="))
        jwt_part, key_part = header[len("vapid t=") :].split(", k=", 1)
        self.assertEqual(key_part, pub1)
        h_b64, c_b64, s_b64 = jwt_part.split(".")
        claims = json.loads(web_push.b64url_decode(c_b64))
        self.assertEqual(claims["aud"], "https://web.push.apple.com")
        self.assertEqual(claims["exp"], 1_700_043_200)
        self.assertEqual(claims["sub"], "https://sageramo.github.io/zhinengtijie/")
        self.assertNotIn(".local", claims["sub"])

        norm_header = web_push.vapid_auth_header("https://Web.Push.Apple.Com:443/QAbc", now=1_700_000_000)
        norm_jwt = norm_header[len("vapid t=") :].split(", k=", 1)[0]
        norm_claims = json.loads(web_push.b64url_decode(norm_jwt.split(".")[1]))
        self.assertEqual(norm_claims["aud"], "https://web.push.apple.com")

        raw_sig = web_push.b64url_decode(s_b64)
        self.assertEqual(len(raw_sig), 64)
        der_sig = encode_dss_signature(int.from_bytes(raw_sig[:32], "big"), int.from_bytes(raw_sig[32:], "big"))
        pub_obj = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), web_push.b64url_decode(pub1))
        pub_obj.verify(der_sig, f"{h_b64}.{c_b64}".encode("ascii"), ec.ECDSA(hashes.SHA256()))

    def test_encrypt_web_push_roundtrips_with_client_private_key(self) -> None:
        ua_priv, auth_secret, sub = self._client_sub()
        msg = {"title": "司序提醒", "body": "今晚 23:59 提交实验报告", "url": "./#/calendar"}
        wire = web_push.encrypt_web_push(
            json.dumps(msg, ensure_ascii=False).encode("utf-8"),
            sub["keys"]["p256dh"],
            sub["keys"]["auth"],
        )
        decrypted = json.loads(_decrypt_aes128gcm(wire, ua_priv, auth_secret).decode("utf-8"))
        self.assertEqual(decrypted, msg)

    def test_subscribe_test_unsubscribe_and_proactive_prunes_gone_device(self) -> None:
        auth = register_user({"email": "wp@example.com", "password": "Password123!"})
        user = auth["user"]
        ua_priv, auth_secret, sub = self._client_sub("https://web.push.apple.com/QDeviceOne")

        state = subscribe_web_push(user, sub)
        self.assertTrue(state["web_push"]["enabled"])
        self.assertEqual(state["web_push"]["count"], 1)
        self.assertEqual(state["web_push"]["devices"][0]["label"], "iPhone 主屏幕")

        # Prepare a snapshot with an item due within 1 hour
        ws_snap = {
            "schema_version": 3,
            "revision": 1,
            "timezone": "Asia/Shanghai",
            "reference_time": "2026-12-03T18:00:00+08:00",
            "sources": [],
            "daily_window": None,
            "routines_confirmed": False,
            "routines": [],
            "free_adjustments": [],
            "events": [],
            "tasks": [
                {
                    "id": "t-due-soon",
                    "title": "交高等数学作业",
                    "deadline_at": "2026-12-03T19:00:00+08:00",
                    "estimate_minutes": None,
                    "splittable": True,
                    "min_block_minutes": None,
                    "earliest_start_at": None,
                    "priority": None,
                    "status": "active",
                    "location": None,
                    "materials": [],
                    "source_id": None,
                    "evidence": [],
                    "notes": ["畅课同步"],
                }
            ],
        }
        validate_snapshot_v3(ws_snap)
        storage.upsert_workspace_record(
            user_id=user["id"],
            revision=1,
            snapshot_json=json.dumps(ws_snap, ensure_ascii=False),
            xieyi_json="{}",
            focus_json="{}",
            calibration_json="[]",
            memory_json="[]",
            now="2026-12-03T18:00:00+08:00",
        )

        delivered: list[dict] = []

        def fake_sender(endpoint: str, body: bytes, headers: dict[str, str]) -> tuple[int, str]:
            plain = json.loads(_decrypt_aes128gcm(body, ua_priv, auth_secret).decode("utf-8"))
            delivered.append({"endpoint": endpoint, "payload": plain, "auth": headers.get("Authorization", "")})
            return 201, ""

        prev = proactive._WEB_PUSH_SENDER
        try:
            proactive._WEB_PUSH_SENDER = fake_sender
            res = proactive.reach_user(user, now_iso="2026-12-03T18:10:00+08:00")
            self.assertEqual(res["pushed"], 1)
            self.assertEqual(len(delivered), 1)
            self.assertIn("交高等数学作业", delivered[0]["payload"]["title"])
            self.assertTrue(delivered[0]["auth"].startswith("vapid t="))

            # Now simulate 410 Gone pruning
            _, _, sub2 = self._client_sub("https://fcm.googleapis.com/fcm/send/gone-id")
            subscribe_web_push(user, sub2)
            storage.upsert_workspace_record(
                user_id=user["id"],
                revision=2,
                snapshot_json=json.dumps({
                    **ws_snap,
                    "tasks": [{**ws_snap["tasks"][0], "id": "t-due-2"}],
                }, ensure_ascii=False),
                xieyi_json="{}",
                focus_json="{}",
                calibration_json="[]",
                memory_json="[]",
                now="2026-12-03T18:15:00+08:00",
            )

            def gone_sender(endpoint: str, body: bytes, headers: dict[str, str]) -> tuple[int, str]:
                return (410, "Gone") if "gone-id" in endpoint else (201, "")

            proactive._WEB_PUSH_SENDER = gone_sender
            proactive.reach_user(user, now_iso="2026-12-03T18:16:00+08:00")
            after = reach_state(user)
            self.assertEqual(after["web_push"]["count"], 1)
            self.assertEqual(after["web_push"]["devices"][0]["endpoint"], "https://web.push.apple.com/QDeviceOne")
        finally:
            proactive._WEB_PUSH_SENDER = prev

        # Test manual unsubscribe
        cleared = unsubscribe_web_push(user, {"endpoint": "https://web.push.apple.com/QDeviceOne"})
        self.assertEqual(cleared["web_push"]["count"], 0)


if __name__ == "__main__":
    unittest.main()
