"""propose_items 认得点墨（.118）：todo 进清单为不定时的个人事项，goal 不进清单、由网页记进青云之志。"""
from datetime import datetime
import json
from pathlib import Path
from unittest import TestCase

from campus_agent.agenda_chat import _build_add_items_proposal
from campus_agent.time_utils import get_zone

ROOT = Path(__file__).resolve().parents[1]


class DianmoProposalTests(TestCase):
    def test_todo_and_goal_items(self):
        snap = json.loads((ROOT / "examples/roadshow-capacity-shortage.snapshot.json").read_text(encoding="utf-8"))
        zone = get_zone()
        now = datetime(2026, 11, 30, 9, 0, tzinfo=zone)
        proposal, err = _build_add_items_proposal(snap, {"items": [
            {"kind": "todo", "title": "买牙膏", "deadline_at": "2026-12-01T18:00:00+08:00", "estimate_minutes": 30},
            {"kind": "goal", "title": "过六级", "horizon": "term"},
            {"kind": "目标", "title": "读完三篇论文", "horizon": "decade"},
        ]}, "记一下买牙膏，这学期过六级，本月读完三篇论文", now, zone)
        self.assertIsNone(err)
        layers = [(i["layer"], i["title"]) for i in proposal["items"]]
        self.assertEqual(layers, [("todo", "买牙膏"), ("goal", "过六级"), ("goal", "读完三篇论文")])
        self.assertEqual(proposal["items"][2]["horizon"], "month", "unknown horizon falls back to a month")
        todo = next(t for t in proposal["preview_snapshot"]["tasks"] if t["title"] == "买牙膏")
        self.assertIsNone(todo["deadline_at"])
        self.assertIsNone(todo["estimate_minutes"])
        self.assertIn("个人任务", todo["notes"])
        self.assertFalse(any(t["title"] == "过六级" for t in proposal["preview_snapshot"]["tasks"]), "goals never enter the snapshot")
