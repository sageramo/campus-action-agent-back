"""Reconcile native snapshot times with older clients' per-item metadata."""
from copy import deepcopy
from datetime import datetime
import re


def _metadata_time(entry, field):
    value = entry.get(field) if isinstance(entry, dict) else None
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value
    ):
        return None
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value


def preserve_item_timestamps(snapshot: dict, existing_snapshot: dict | None, now_bj_iso: str, item_meta=None) -> dict:
    """Keep server history immutable. Only use metadata to fill missing times."""
    out = deepcopy(snapshot)
    metadata = item_meta if isinstance(item_meta, dict) else {}
    for kind in ("tasks", "events"):
        previous = {i["id"]: i for i in (existing_snapshot or {}).get(kind) or [] if isinstance(i, dict) and i.get("id")}
        for item in out.get(kind) or []:
            key = item.get("id")
            old = previous.get(key, {})
            entry = metadata.get(key)
            created = old.get("created_at") or item.get("created_at") or _metadata_time(entry, "created_at")
            if created:
                item["created_at"] = created
            if kind == "tasks":
                if old.get("first_seen_at"):
                    item["first_seen_at"] = old["first_seen_at"]
                elif not created and not item.get("first_seen_at"):
                    item["first_seen_at"] = _metadata_time(entry, "first_seen_at") or now_bj_iso
    return out
