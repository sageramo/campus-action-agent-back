"""Local development guard, not a public authentication or billing system."""
from collections import deque
import ipaddress
import os
import threading
import time


def local_extraction_allowed(client_ip: str, origin: str | None) -> bool:
    try:
        if not ipaddress.ip_address(client_ip).is_loopback:
            return False
    except ValueError:
        return False
    defaults = "http://127.0.0.1:8873,http://localhost:8873"
    allowed = {value.strip() for value in os.environ.get("SIXU_MODEL_ALLOWED_ORIGINS", defaults).split(",") if value.strip()}
    # Absence of Origin is allowed only from the real loopback peer (CLI/tests).
    return origin is None or origin in allowed


class ExtractionBudget:
    def __init__(
        self,
        clock=time.monotonic,
        *,
        max_concurrency: int | None = None,
        per_minute: int | None = None,
        per_hour: int | None = None,
    ):
        self.clock = clock
        self.lock = threading.Lock()
        self.events = deque()
        self.active_count = 0
        self._max_concurrency = max_concurrency
        self._per_minute = per_minute
        self._per_hour = per_hour

    @property
    def active(self) -> bool:
        return self.active_count > 0

    def acquire(self) -> str | None:
        max_conc = self._max_concurrency if self._max_concurrency is not None else _int_env("SIXU_MODEL_MAX_CONCURRENCY", 10)
        per_min = self._per_minute if self._per_minute is not None else _int_env("SIXU_MODEL_PER_MINUTE_LIMIT", 60)
        per_hr = self._per_hour if self._per_hour is not None else _int_env("SIXU_MODEL_PER_HOUR_LIMIT", 600)
        with self.lock:
            now = self.clock()
            while self.events and self.events[0] <= now - 3600:
                self.events.popleft()
            if self.active_count >= max_conc:
                if max_conc <= 1:
                    return "已有一份通知正在调用模型，请等待完成后再试。"
                return "当前同时调用模型的人数较多，请稍后再试。"
            if len(self.events) >= per_hr or sum(value > now - 60 for value in self.events) >= per_min:
                return f"模型提取已达请求上限（每分钟{per_min}次、每小时{per_hr}次），请稍后再试。"
            self.events.append(now)
            self.active_count += 1
            return None

    def release(self) -> None:
        with self.lock:
            if self.active_count > 0:
                self.active_count -= 1


EXTRACTION_BUDGET = ExtractionBudget()


# ---- Public access to the model features (GitHub Pages -> Render) ---------------------------------
# Off unless SIXU_MODEL_ACCESS_CODE is set on the server. Then a request from an allowed page origin
# must carry the code in X-Sixu-Access; wrong codes are counted per IP and lock that IP for an hour
# after 10 tries; successful calls are capped per Beijing day for the whole site and for each IP, so
# the worst-case spend is bounded. The Origin header alone is not trusted (it can be forged); the
# code and the caps are the protection.
import hmac
from datetime import datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))
DEFAULT_PUBLIC_ORIGINS = "https://sageramo.github.io"


def _int_env(name: str, default: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


class PublicModelGate:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.day = None
        self.total = 0
        self.by_ip: dict[str, int] = {}
        self.failures: dict[str, deque] = {}

    @staticmethod
    def code() -> str:
        return os.environ.get("SIXU_MODEL_ACCESS_CODE", "").strip()

    def configured(self) -> bool:
        return len(self.code()) >= 6

    def check(self, client_ip: str, origin: str | None, supplied: str | None, *, actor_key: str | None = None) -> tuple[str, int, str] | None:
        """None when the call may go ahead; otherwise (message, HTTP status, error code)."""
        if not self.configured():
            return ("模型功能目前只在本机开放；线上使用需要作者在服务器上开启访问口令。", 403, "local_access_required")
        allowed = {value.strip() for value in os.environ.get("SIXU_PUBLIC_ORIGINS", DEFAULT_PUBLIC_ORIGINS).split(",") if value.strip()}
        if origin not in allowed:
            return ("这个页面地址不能使用模型功能。", 403, "origin_not_allowed")
        key = (actor_key or client_ip).strip() or client_ip
        with self.lock:
            now = self.clock()
            fails = self.failures.setdefault(key, deque())
            while fails and fails[0] <= now - 3600:
                fails.popleft()
            if len(fails) >= 10:
                return ("口令错误次数过多，请一小时后再试。", 429, "access_code_locked")
            if not supplied:
                return ("使用模型功能需要访问口令。", 401, "access_code_required")
            if not hmac.compare_digest(supplied.strip().encode("utf-8"), self.code().encode("utf-8")):
                fails.append(now)
                return ("访问口令不对，请重新输入。", 401, "access_code_invalid")
            day = datetime.fromtimestamp(now, BEIJING).date()
            if day != self.day:
                self.day, self.total, self.by_ip = day, 0, {}
            if self.total >= _int_env("SIXU_MODEL_DAILY_LIMIT", 3000):
                return ("今天全站的模型调用次数已用完，明天再试，或先用规则提取。", 429, "model_daily_limit")
            if self.by_ip.get(key, 0) >= _int_env("SIXU_MODEL_IP_DAILY_LIMIT", 600):
                return ("你今天的模型调用次数已用完，明天再试，或先用规则提取。", 429, "model_ip_daily_limit")
            self.total += 1
            self.by_ip[key] = self.by_ip.get(key, 0) + 1
            return None

    def refund(self, client_ip: str) -> None:
        """Undo a daily-cap debit when the request is rejected before reaching any model."""
        with self.lock:
            if self.total > 0:
                self.total -= 1
            current = self.by_ip.get(client_ip, 0)
            if current > 1:
                self.by_ip[client_ip] = current - 1
            elif current == 1:
                self.by_ip.pop(client_ip, None)

    def status(self) -> dict[str, bool]:
        return {"code_required": self.configured()}


PUBLIC_MODEL_GATE = PublicModelGate()


def forwarded_client_ip(peer: str, forwarded_for: str | None) -> str:
    """The address the hosting proxy saw: the last X-Forwarded-For entry (it appends the real peer)."""
    if forwarded_for:
        last = forwarded_for.split(",")[-1].strip()
        if last:
            return last
    return peer
