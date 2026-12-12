"""Desensitized request timing & structured observability for Stage 1 diagnostics.

Strictly excludes user notice text, timetables, PII, passwords, tokens, and API keys.
"""
from __future__ import annotations

import json
import os
import secrets
import time
from typing import Any


def new_request_id() -> str:
    return f"req-{secrets.token_hex(5)}"


class RequestTimer:
    def __init__(self, *, req_id: str | None = None, method: str = "POST", path: str = "", version: str = "") -> None:
        self.req_id = req_id or new_request_id()
        self.method = method
        self.path = path
        self.version = version
        self._t0 = time.perf_counter()
        self._stages: dict[str, float] = {}

    def mark(self, name: str, start_ts: float) -> float:
        ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
        self._stages[name] = ms
        return ms

    def record(self, name: str, ms: float) -> None:
        self._stages[name] = round(float(ms), 2)

    def total_ms(self) -> float:
        return round((time.perf_counter() - self._t0) * 1000.0, 2)

    def server_timing_header(self) -> str:
        parts = [f"{name};dur={val:.2f}" for name, val in self._stages.items()]
        parts.append(f"total;dur={self.total_ms():.2f}")
        return ", ".join(parts)

    def log_record(self, *, status: int, mode: str | None = None, error_code: str | None = None) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "event": "api_request",
            "req_id": self.req_id,
            "version": self.version,
            "method": self.method,
            "path": self.path,
            "status": int(status),
            "total_ms": self.total_ms(),
            "stages_ms": dict(self._stages),
        }
        if mode in {"rules", "model", "image"}:
            rec["mode"] = mode
        if error_code:
            rec["error_code"] = str(error_code)[:64]
        return rec

    def emit_log(self, *, status: int, mode: str | None = None, error_code: str | None = None) -> None:
        if os.environ.get("SIXU_QUIET_REQUEST_LOG") == "1":
            return
        print("[timing]", json.dumps(self.log_record(status=status, mode=mode, error_code=error_code), ensure_ascii=False))
