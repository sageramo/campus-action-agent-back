"""六司 private sync: the server stores ciphertext only, merges by clock, and never mixes accounts."""
import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import random
import tempfile
import threading
import unittest

from campus_agent import life_vault
from campus_agent.auth import AuthError
from campus_agent.server import CampusAgentHandler
from campus_agent.storage import reset_db_for_tests

SALT = "c2FsdHNhbHRzYWx0c2FsdA=="
CHECK = {"iv": "aXZpdml2aXZpdml2", "ct": "Y2hlY2tjaGVja2NoZWNrY2hlY2s="}


def rid(n):
    return f"opaque-record-{n:08d}"


def clock(n, device="aaaaaa"):
    return f"{n:09d}-0000-{device}"


def record(n, at, ct="Y2lwaGVydGV4dGNpcGhlcg==", device="aaaaaa"):
    return {"id": rid(n), "hlc": clock(at, device), "iv": "aXZpdml2aXZpdml2", "ct": ct}


class QuietHandler(CampusAgentHandler):
    def log_message(self, *args):
        pass


class LifeVaultTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        reset_db_for_tests(Path(self.tmpdir.name) / "life.db")
        self.me, self.other = {"id": "u1"}, {"id": "u2"}

    def tearDown(self):
        reset_db_for_tests(None)
        self.tmpdir.cleanup()

    def create(self, user=None, **extra):
        return life_vault.change_vault(user or self.me, {"action": "create", "salt": SALT, "check": CHECK, "iterations": 600_000, **extra})

    def test_vault_is_created_once_and_accounts_are_separate(self):
        self.assertEqual(life_vault.vault_state(self.me), {"exists": False})
        made = self.create()
        self.assertEqual((made["exists"], made["salt"], made["check"], made["seq"]), (True, SALT, CHECK, 0))
        with self.assertRaises(AuthError) as caught:
            self.create()
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "vault_exists"))
        self.assertEqual(life_vault.vault_state(self.other), {"exists": False})
        theirs = self.create(self.other)
        life_vault.sync_life(self.me, {"epoch": made["epoch"], "since": 0, "records": [record(1, 5)]})
        self.assertEqual(life_vault.sync_life(self.other, {"epoch": theirs["epoch"], "since": 0})["records"], [])

    def test_larger_clock_wins_in_any_order_and_repeats_change_nothing(self):
        epoch = self.create()["epoch"]
        push = lambda *rows: life_vault.sync_life(self.me, {"epoch": epoch, "since": 0, "records": list(rows)})
        newer = record(1, 9, ct="bmV3ZXJuZXdlcm5ld2VybmV3ZXI=")
        self.assertEqual(push(newer)["accepted"], 1)
        self.assertEqual(push(record(1, 3))["accepted"], 0)
        self.assertEqual(push(newer)["accepted"], 0)
        self.assertEqual(push()["records"], [newer])

    def test_devices_converge_whatever_the_order(self):
        rng = random.Random(4)
        epoch = self.create()["epoch"]
        history = [record(rng.randrange(12), rng.randrange(500), ct=f"Y2lwaGVydGV4dA{i:06d}", device=rng.choice(["aaaaaa", "bbbbbb"])) for i in range(160)]
        expected = {}
        for row in history:
            if row["id"] not in expected or row["hlc"] > expected[row["id"]]["hlc"]:
                expected[row["id"]] = row
        rng.shuffle(history)
        cursor, seen = 0, {}
        while history:
            batch, history = history[:7], history[7:]
            reply = life_vault.sync_life(self.me, {"epoch": epoch, "since": cursor, "records": batch})
            cursor = reply["seq"]
            for row in reply["records"]:
                if row["id"] not in seen or row["hlc"] >= seen[row["id"]]["hlc"]:
                    seen[row["id"]] = row
        # A second device that only follows the cursor ends up with exactly the same table.
        self.assertEqual({key: row["hlc"] for key, row in seen.items()}, {key: row["hlc"] for key, row in expected.items()})

    def test_paging_never_skips_a_record(self):
        epoch = self.create()["epoch"]
        for start in range(0, 2300, 500):
            life_vault.sync_life(self.me, {"epoch": epoch, "since": 10**9, "records": [record(n, 1) for n in range(start, min(2300, start + 500))]})
        cursor, ids, pages = 0, [], 0
        while True:
            reply = life_vault.sync_life(self.me, {"epoch": epoch, "since": cursor})
            ids += [row["id"] for row in reply["records"]]
            cursor, pages = reply["seq"], pages + 1
            if not reply["more"]:
                break
        self.assertEqual((pages, len(ids), len(set(ids))), (3, 2300, 2300))
        self.assertEqual(life_vault.sync_life(self.me, {"epoch": epoch, "since": cursor})["records"], [])

    def test_reset_needs_confirmation_and_locks_out_the_old_key(self):
        old = self.create()["epoch"]
        life_vault.sync_life(self.me, {"epoch": old, "since": 0, "records": [record(1, 5)]})
        with self.assertRaises(ValueError):
            self.create(action="reset")
        fresh = life_vault.change_vault(self.me, {"action": "reset", "confirm": True, "salt": SALT, "check": CHECK, "iterations": 600_000})
        self.assertNotEqual(fresh["epoch"], old)
        self.assertEqual(fresh["count"], 0)
        with self.assertRaises(AuthError) as caught:
            life_vault.sync_life(self.me, {"epoch": old, "since": 0, "records": [record(1, 5)]})
        self.assertEqual(caught.exception.code, "vault_changed")
        self.assertEqual(life_vault.change_vault(self.me, {"action": "delete", "confirm": True}), {"exists": False})

    def test_malformed_input_is_rejected_whole(self):
        epoch = self.create()["epoch"]
        good = record(1, 5)
        for bad in [{**good, "id": "short"}, {**good, "hlc": "zzz"}, {**good, "ct": "明文不该到这里来，它必须是密文"}, {**good, "ct": "A" * 9000}, {**good, "iv": None}, "text"]:
            with self.assertRaises(ValueError):
                life_vault.sync_life(self.me, {"epoch": epoch, "since": 0, "records": [good, bad]})
        self.assertEqual(life_vault.vault_state(self.me)["count"], 0)
        for payload in [None, {"epoch": epoch, "since": -1}, {"epoch": epoch, "since": True}, {"epoch": epoch, "records": [good] * 501}]:
            with self.assertRaises(ValueError):
                life_vault.sync_life(self.me, payload)
        for iterations in (1000, True, "600000"):
            with self.assertRaises(ValueError):
                self.create(self.other, iterations=iterations)

    def test_http_requires_login_and_round_trips(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def call(method, path, payload=None, token=None):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            try:
                conn.request(method, path, json.dumps(payload) if payload is not None else None, {"Authorization": f"Bearer {token}"} if token else {})
                reply = conn.getresponse()
                return reply.status, json.loads(reply.read())
            finally:
                conn.close()

        self.assertEqual(call("GET", "/api/v3/life/vault")[0], 401)
        self.assertEqual(call("POST", "/api/v3/life/sync", {"since": 0})[0], 401)
        token = call("POST", "/api/v3/auth/register", {"email": "life@example.edu.cn", "password": "password123"})[1]["token"]
        self.assertEqual(call("POST", "/api/v3/life/sync", {"since": 0}, token)[1]["code"], "vault_missing")
        status, made = call("POST", "/api/v3/life/vault", {"action": "create", "salt": SALT, "check": CHECK, "iterations": 600_000}, token)
        self.assertEqual(status, 200)
        status, reply = call("POST", "/api/v3/life/sync", {"epoch": made["epoch"], "since": 0, "records": [record(1, 5)]}, token)
        self.assertEqual((status, reply["accepted"], len(reply["records"])), (200, 1, 1))
        self.assertEqual(call("GET", "/api/v3/life/vault", token=token)[1]["count"], 1)


if __name__ == "__main__":
    unittest.main()
