import unittest
from unittest.mock import patch

from campus_agent import workspace


class WorkspaceStoreTests(unittest.TestCase):
    def test_partial_write_preserves_unrelated_sections(self):
        row = dict(revision=3, updated_at="", snapshot_json="null", xieyi_json='{"notes":[1]}',
                   memory_json='{"a":1}', calibration_json="[2]", focus_json="{}")
        with patch.object(workspace, "get_workspace_record", return_value=row), \
             patch.object(workspace, "compare_and_swap_workspace_record", return_value=(True, 4, None)) as save:
            result = workspace.save_workspace("example", {"base_revision": 3, "focus": {"minutes": 30}})
        self.assertEqual(result["revision"], 4)
        self.assertEqual(result["xieyi"], {"notes": [1]})
        self.assertEqual(result["calibration"], [2])
        self.assertFalse(save.call_args.kwargs["client_wins"])
        self.assertEqual(save.call_args.kwargs["memory_json"], '{"a": 1}')

    def test_invalid_revision_never_reaches_store(self):
        with patch.object(workspace, "get_workspace_record") as read:
            for value in (-1, True, None, "3"):
                with self.assertRaises(ValueError):
                    workspace.save_workspace("example", {"base_revision": value})
            read.assert_not_called()
