"""Workspace persistence and optimistic locking. Independent of authentication and HTTP."""
from __future__ import annotations

from datetime import datetime
import json
from typing import Any

from .item_timestamps import preserve_item_timestamps
from .layers import validate_snapshot_v3
from .storage import compare_and_swap_workspace_record, get_workspace_record, utc_now_iso
from .time_utils import get_zone


class WorkspaceConflict(Exception):
    def __init__(self, workspace: dict[str, Any]):
        super().__init__("云端已有更新版本的工作区数据。")
        self.workspace = workspace


def _workspace_from_record(rec: dict[str, Any] | None) -> dict[str, Any]:
    if not rec:
        return {
            "revision": 0,
            "snapshot": None,
            "xieyi": None,
            "focus": None,
            "calibration": None,
            "memory": None,
            "updated_at": None,
        }
    return {
        "revision": int(rec["revision"]),
        "snapshot": json.loads(rec["snapshot_json"]) if rec["snapshot_json"] != "null" else None,
        "xieyi": json.loads(rec["xieyi_json"]),
        "focus": json.loads(rec["focus_json"]),
        "calibration": json.loads(rec["calibration_json"]),
        "memory": json.loads(rec["memory_json"]),
        "updated_at": rec["updated_at"],
    }


def _pick_section(payload: dict[str, Any], key: str, existing_val: Any, expected_type: type, empty_default: Any) -> Any:
    if key in payload and payload[key] is not None:
        val = payload[key]
        return val if isinstance(val, expected_type) else empty_default
    return existing_val if isinstance(existing_val, expected_type) else empty_default


def get_workspace(user: dict[str, Any]) -> dict[str, Any]:
    return _workspace_from_record(get_workspace_record(user["id"]))


def save_workspace(user_id: str, payload: object) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("同步数据必须是 JSON 对象")
    base_rev = payload.get("base_revision", 0)
    if isinstance(base_rev, bool) or not isinstance(base_rev, int) or base_rev < 0:
        raise ValueError("base_revision 必须是非负整数")
    merge_strategy = str(payload.get("merge_strategy") or "strict")

    existing_ws = _workspace_from_record(get_workspace_record(user_id))
    now_bj_iso = datetime.now(get_zone()).replace(microsecond=0).isoformat()
    xieyi = _pick_section(payload, "xieyi", existing_ws["xieyi"], dict, {})
    snapshot = payload.get("snapshot") if "snapshot" in payload else existing_ws["snapshot"]
    if snapshot is not None:
        validate_snapshot_v3(snapshot)
        snapshot = preserve_item_timestamps(snapshot, existing_ws["snapshot"], now_bj_iso, xieyi.get("itemMeta"))
        validate_snapshot_v3(snapshot)
    focus = _pick_section(payload, "focus", existing_ws["focus"], dict, {})
    calibration = _pick_section(payload, "calibration", existing_ws["calibration"], list, [])
    memory = _pick_section(payload, "memory", existing_ws["memory"], dict, {})

    now = utc_now_iso()
    ok, new_rev, conflict_row = compare_and_swap_workspace_record(
        user_id=user_id,
        base_revision=base_rev,
        client_wins=merge_strategy == "client_wins",
        snapshot_json=json.dumps(snapshot, ensure_ascii=False),
        xieyi_json=json.dumps(xieyi, ensure_ascii=False),
        focus_json=json.dumps(focus, ensure_ascii=False),
        calibration_json=json.dumps(calibration, ensure_ascii=False),
        memory_json=json.dumps(memory, ensure_ascii=False),
        now=now,
    )
    if not ok:
        raise WorkspaceConflict(_workspace_from_record(conflict_row))
    return {"revision": new_rev, "updated_at": now, "snapshot": snapshot,
            "xieyi": xieyi, "calibration": calibration}
