import unittest
from campus_agent.item_timestamps import preserve_item_timestamps as protect

OLD = "2026-12-07T09:00:00+08:00"
NOW = "2026-12-10T09:00:00+08:00"


class ItemTimes(unittest.TestCase):
    def test_metadata_only_client(self):
        snapshot = {"tasks": [{"id": "t"}], "events": [{"id": "e"}]}
        out = protect(snapshot, None, NOW, {"t": {"first_seen_at": OLD}, "e": {"created_at": OLD}})
        self.assertEqual(out["tasks"], [{"id": "t", "first_seen_at": OLD}])
        self.assertEqual(out["events"], [{"id": "e", "created_at": OLD}])
        self.assertEqual(snapshot["tasks"], [{"id": "t"}])

    def test_server_history(self):
        old = {"tasks": [{"id": "t", "first_seen_at": OLD, "created_at": OLD}]}
        new = {"tasks": [{"id": "t", "first_seen_at": NOW, "created_at": NOW}]}
        self.assertEqual(protect(new, old, NOW), old)

    def test_ignore_malformed_optional_metadata(self):
        for entry in (None, [], {"created_at": "2026-02-31T12:00:00Z"}, {"created_at": "2026-01-01T00:00:00"}):
            self.assertEqual(protect({"tasks": [{"id": "t"}]}, None, NOW, {"t": entry})["tasks"],
                             [{"id": "t", "first_seen_at": NOW}])
