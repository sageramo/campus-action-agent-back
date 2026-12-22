"""问道: a small daily pool of recent arXiv papers for a whitelisted set of fields.

The server only knows which *fields* were asked for. Ranking against someone's interests happens in
their browser, so what a person actually cares about is never sent here. arXiv metadata is CC0.

Source: arXiv's OAI-PMH endpoint (bulk metadata, a few days per field in one or two seconds). The
query API is the fallback: it can take 15 s or more and answers 429 under light use.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
import threading
import time
from typing import Any, Callable
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from .storage import get_app_meta, set_app_meta, utc_now_iso

CATEGORIES = {
    "cs.RO": "机器人",
    "cs.CV": "计算机视觉",
    "cs.LG": "机器学习",
    "cs.AI": "人工智能",
    "cs.MA": "多智能体",
    "cs.CL": "自然语言",
    "cs.HC": "人机交互",
    "cs.SI": "社会与信息网络",
    "eess.SY": "系统与控制",
    "physics.soc-ph": "社会物理与复杂网络",
    "math.OC": "优化与控制",
    "stat.ML": "统计学习",
}
DEFAULT_CATEGORIES = ("cs.RO", "cs.CV", "cs.MA")
MAX_CATEGORIES = 4
PER_CATEGORY = 120
WINDOW_DAYS = 4  # long enough to reach back over a weekend
FRESH_SECONDS = 6 * 3600
RETRY_SECONDS = 600
SPACING_SECONDS = 3.0  # arXiv asks for at most one request every three seconds.
_OAI = {"o": "http://www.openarchives.org/OAI/2.0/", "r": "http://arxiv.org/OAI/arXiv/"}
_ATOM = {"a": "http://www.w3.org/2005/Atom", "x": "http://arxiv.org/schemas/atom"}
_ARXIV_ID = re.compile(r"abs/((?:\d{4}\.\d{4,5})|(?:[a-z.-]+/\d{7}))(?:v\d+)?$", re.IGNORECASE)

_LOCK = threading.Lock()
_FETCH_LOCK = threading.Lock()
_CACHE: dict[str, dict[str, Any]] = {}
_FAILED_AT: dict[str, float] = {}
_LAST_CALL = 0.0


def reset_cache() -> None:
    global _LAST_CALL
    with _LOCK:
        _CACHE.clear()
        _FAILED_AT.clear()
        _LAST_CALL = 0.0


def _fetch(url: str) -> str:
    request = Request(url, headers={"User-Agent": "paper-pool/1.0"})
    with urlopen(request, timeout=20) as response:
        return response.read(16_000_000).decode("utf-8", errors="replace")


def _squash(value: str | None) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def _root(content: str) -> ET.Element:
    if "<!DOCTYPE" in content[:2000] or "<!ENTITY" in content:
        raise ValueError("论文源返回了不认识的内容")
    try:
        return ET.fromstring(content)
    except ET.ParseError as exc:
        raise ValueError("论文源返回了不认识的内容") from exc


def oai_url(category: str, now: float) -> str:
    archive = category.split(".")[0]
    group = "physics" if archive == "physics" else archive
    since = datetime.fromtimestamp(now, timezone.utc) - timedelta(days=WINDOW_DAYS)
    return f"https://oaipmh.arxiv.org/oai?verb=ListRecords&metadataPrefix=arXiv&set={group}:{archive}:{category.split('.')[1]}&from={since:%Y-%m-%d}"


def parse_oai(content: str, now: float) -> list[dict[str, Any]]:
    """Newly posted papers only: a revision of an old paper also shows up here, and is skipped."""
    root = _root(content)
    recent = f"{datetime.fromtimestamp(now, timezone.utc) - timedelta(days=45):%y%m}"
    papers = []
    for node in root.iterfind(".//r:arXiv", _OAI):
        text = lambda tag: _squash(node.findtext(f"r:{tag}", "", _OAI))
        paper_id, title = text("id"), text("title")
        if not re.fullmatch(r"\d{4}\.\d{4,5}", paper_id) or not title or paper_id[:4] < recent:
            continue
        names = [_squash(f"{a.findtext('r:forenames', '', _OAI)} {a.findtext('r:keyname', '', _OAI)}") for a in node.iterfind("r:authors/r:author", _OAI)]
        names = [name for name in names if name]
        categories = text("categories").split()
        papers.append({
            "id": paper_id, "title": title[:300], "authors": [name[:80] for name in names[:4]], "author_count": len(names),
            "summary": text("abstract")[:1800], "published": text("created")[:10], "primary": categories[0] if categories else "",
            "categories": categories[:6], "comment": text("comments")[:200], "url": f"https://arxiv.org/abs/{paper_id}",
        })
    papers.sort(key=lambda paper: (paper["published"], paper["id"]), reverse=True)
    return papers[:PER_CATEGORY]


def parse_arxiv(content: str) -> list[dict[str, Any]]:
    root = _root(content)
    papers = []
    for entry in root.findall("a:entry", _ATOM):
        match = _ARXIV_ID.search(_squash(entry.findtext("a:id", "", _ATOM)))
        title = _squash(entry.findtext("a:title", "", _ATOM))
        if not match or not title:
            continue
        authors = [_squash(node.findtext("a:name", "", _ATOM)) for node in entry.findall("a:author", _ATOM)]
        authors = [name for name in authors if name]
        primary = entry.find("x:primary_category", _ATOM)
        papers.append({
            "id": match.group(1),
            "title": title[:300],
            "authors": [name[:80] for name in authors[:4]],
            "author_count": len(authors),
            "summary": _squash(entry.findtext("a:summary", "", _ATOM))[:1800],
            "published": _squash(entry.findtext("a:published", "", _ATOM))[:25],
            "primary": primary.get("term", "") if primary is not None else "",
            "categories": [node.get("term", "") for node in entry.findall("a:category", _ATOM)][:6],
            "comment": _squash(entry.findtext("x:comment", "", _ATOM))[:200],
            "url": f"https://arxiv.org/abs/{match.group(1)}",
        })
    return papers


def _stored(category: str) -> dict[str, Any] | None:
    try:
        held = json.loads(get_app_meta(f"papers:{category}") or "null")
    except (ValueError, TypeError):
        return None
    return held if isinstance(held, dict) and isinstance(held.get("papers"), list) and isinstance(held.get("at"), (int, float)) else None


def _category(category: str, fetcher: Callable[[str], str], now: float) -> tuple[dict[str, Any] | None, bool]:
    """Return (pool, stale). Never raises: an old pool beats an empty page."""
    global _LAST_CALL
    with _LOCK:
        held = _CACHE.get(category)
    if held is None:
        held = _stored(category)
        if held is not None:
            with _LOCK:
                _CACHE[category] = held
    if held is not None and now - held["at"] < FRESH_SECONDS:
        return held, False
    if now - _FAILED_AT.get(category, -1e12) < RETRY_SECONDS:
        return held, True
    with _FETCH_LOCK:
        with _LOCK:
            again = _CACHE.get(category)
        if again is not None and now - again["at"] < FRESH_SECONDS:
            return again, False
        wait = SPACING_SECONDS - (time.monotonic() - _LAST_CALL)
        if fetcher is _fetch and _LAST_CALL and wait > 0:
            time.sleep(wait)
        try:
            try:
                papers = parse_oai(fetcher(oai_url(category, now)), now)
                if not papers:
                    raise ValueError("empty")
            except Exception:
                if held is not None:
                    raise  # Yesterday's pool is good enough; do not also lean on the slow query API.
                papers = parse_arxiv(fetcher(f"https://export.arxiv.org/api/query?search_query=cat:{category}&sortBy=submittedDate&sortOrder=descending&max_results=40"))
                if not papers:
                    raise ValueError("empty")
        except Exception:
            _FAILED_AT[category] = now
            return held, True
        finally:
            _LAST_CALL = time.monotonic()
        fresh = {"at": now, "papers": papers}
        with _LOCK:
            _CACHE[category] = fresh
        _FAILED_AT.pop(category, None)
        try:
            set_app_meta(f"papers:{category}", json.dumps(fresh, ensure_ascii=False), utc_now_iso())
        except Exception:
            pass  # The in-memory copy still serves this process.
        return fresh, False


def paper_pool(raw_categories: str | None, *, fetcher: Callable[[str], str] | None = None, now: float | None = None) -> dict[str, Any]:
    wanted = [item.strip() for item in (raw_categories or "").split(",") if item.strip()] or list(DEFAULT_CATEGORIES)
    wanted = list(dict.fromkeys(wanted))
    unknown = [item for item in wanted if item not in CATEGORIES]
    if unknown:
        raise ValueError("不认识的论文分类")
    if len(wanted) > MAX_CATEGORIES:
        raise ValueError(f"一次最多选 {MAX_CATEGORIES} 个分类")
    moment = time.time() if now is None else now
    merged: dict[str, dict[str, Any]] = {}
    stale = False
    oldest: float | None = None
    missing = []
    for category in wanted:
        held, is_stale = _category(category, fetcher or _fetch, moment)
        if held is None:
            missing.append(category)
            continue
        stale = stale or is_stale
        oldest = held["at"] if oldest is None else min(oldest, held["at"])
        for paper in held["papers"]:
            merged.setdefault(paper["id"], paper)
    papers = sorted(merged.values(), key=lambda paper: paper["published"], reverse=True)
    return {
        "papers": papers,
        "categories": wanted,
        "available": CATEGORIES,
        "missing": missing,
        "stale": stale,
        "fetched_at": datetime.fromtimestamp(oldest, timezone.utc).isoformat(timespec="seconds") if oldest else None,
        "source": "arXiv",
    }
