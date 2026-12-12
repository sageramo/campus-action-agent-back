"""Turn rule or model extraction into v3 events and tasks that can be used at once.

Complete items are adopted without a confirmation step; their evidence keeps
the source quote so the user can see where each time came from and edit it.
Anything missing stays null ("undefined") rather than being guessed.
"""
from __future__ import annotations

from datetime import datetime
import re
import uuid
from typing import Any

from .candidates import validate_extraction_input
from .extractor import parse_notice_text
from .time_parser import CLOCK_RE, DATE_RE, WEEKDAY_ANNOTATION_RE, extract_time_candidates
from .time_utils import get_zone, parse_dt

EVENT_LABELS = {"活动/比赛时间", "考试时间", "面试时间", "抽签/签到时间"}
WINDOW_LABELS = {"办理时间", "选课时间"}
SENTENCE_END = re.compile(r"[。；;！？!?\n]")
CLAUSE_END = re.compile(r"[，,。；;！？!?\n]")
MOVED_TO = re.compile(r"^(?:改为|改至|改到|调整为|调整至|更改为|变更为|移至|迁至|换到|换至)\s*")
LEADING = re.compile(
    r"^(?:请(?:于|在)?|(?:拟定?|定|将|计划|预计)(?:于|在)|于|在|"
    r"(?:之|以)?前|(?:之|以)?内(?!容|部|涵|地|外|存|核|嵌|置|向|衣|饰|科|脏))+"
)
TRAILING_PREPOSITION = re.compile(r"(?:(?:拟定?|定|将|计划|预计)?(?:于|在))$")
EVENT_VERBS = {"举行", "进行", "召开", "开始", "举办", "开展"}
LEADING_EVENT_VERB = re.compile(r"^(?:举行|举办|召开|开展)")
INLINE_VENUE_EVENT_RE = re.compile(
    r"^在\s*([^，,。；;\n！？!?]{2,20}?)\s*(?:举行|举办|召开|开展|进行|开始|开(?=(?:[^，,。；;\n！？!?]*(?:例会|会议|组会|班会|说明会|会))))\s*(.*)$"
)
LOCATION_CLAUSE_PREFIX = re.compile(r"^(?:地点|地址|教室|会议室|办公室)[：:\s为在]")
PAREN_LOCATION_RE = re.compile(r"[（(]\s*(?:(?:地点|地址)[：:\s]*)?([^（）()，,。；;\n！？!?]{2,24})\s*[）)]\s*$")
VENUE_HINT_RE = re.compile(
    r"(?:图书馆|体育馆|游泳馆|博物馆|楼|室|厅|馆|堂|场|操场|广场|学活|教学楼|实验楼|办公楼|宿舍|公寓|食堂|"
    r"会议|中心|校区|礼堂|剧场|阶梯|教室|机房|实验室|腾讯会议|钉钉|飞书|线上|"
    r"[一二三四五六七八九十\d]+教)"
)
NEGATION_ONLY_RE = re.compile(r"(?:不用|不需要|无需|无须|不必|不用再|不要再|免交|取消|作废|停办|不再举行|不再举办|不去了|不开了)")
CONTRAST_POSITIVE_RE = re.compile(r"(?:只需|仍需|仍要|只需要|还要|改交|改为)")
PENDING_TIME_CUE_RE = re.compile(r"另行通知|具体(?:时间|日期)?(?:待定|暂定|另行)|待通知|暂未确定")
ACTIONABLE_CLAUSE_RE = re.compile(r"提交|上交|完成|准备|报名|参加|出席|开会|例会|组会|班会|举办|举行|召开|彩排|排练|面试|答辩|汇报|领取|补办|填写")
META_SKIP_RE = re.compile(r"^(?:【[^】]+】|@所有人|各位(?:同学|老师|好)?[：:,，]?|同学们[：:,，]?|(?:地点|地址|教室|会议室|办公室|联系人|联系方式|报名方式|网址|链接)[：:]|https?://)")
LOGISTICS_ONLY_RE = re.compile(r"(?:名额|德育\d+分|学分|加\d+分|提前\d+分钟(?:到场|入场)?(?:签到|检录)|签到|签退|入场|着装|有意向同学请填写以下链接)")
NON_LOCATION_PAREN_RE = re.compile(r"待定|未定|暂定|参加|必到|自愿|选填|截止|提交|电子版|纸质版|PDF|含|约|周一|周二|周三|周四|周五|周六|周日|星期")
DECORATIVE_PREFIX_RE = re.compile(r"^[\s⌚⏰📅📆🕒📌📍💻📢🔔👉•·▪▫▶►◆◇★☆]+")
GENERIC_TIME_LABEL_RE = re.compile(r"^(?:讲座|活动|会议|课程|培训|比赛|考试|演出|宣讲|直播|答辩|面试)?时间$")
TOPIC_LINE_RE = re.compile(
    r"(?:^|\n)[\s⌚⏰📅📆🕒📌📍💻📢🔔👉•·▪▫▶►◆◇★☆]*(?:讲座|活动|会议|课程|培训|分享|宣讲)?主题[：:]\s*([^\n]{2,80})"
)
BARE_TIME_NOISE_RE = re.compile(
    r"(?:(?:消息|时间|日期|地点|通知)?(?:错了|写错了|发错了|弄错了|搞错了|说错了|记错了|填错了)|"
    r"更正|勘误|应该是|其实是|改为|改到|改至|改期|调整(?:为|至|到)|延期(?:至|到)?|延后(?:至|到)?|"
    r"大后天|后天|明天|明早|明晚|今天|今日|今晚|今早|"
    r"(?:下个?|本|这)?周末|(?:下个?|本|这)?(?:周|星期|礼拜)[一二三四五六日天]|"
    r"清晨|早晨|早上|上午|中午|下午|傍晚|晚上|晚间|夜间|"
    r"(?:之|以)?前|以后|之后|左右|大概|大约|开始|结束|截止|到|至|"
    r"[\s，,。；;：:！!？?（）()\-—–~～/]+)"
)
FIELD_MAP = {"title": "title", "deadline_at": "deadline_at", "fixed_start_at": "start_at", "fixed_end_at": "end_at",
             "location": "location", "materials": "materials"}


def _is_bare_time_only(text: str) -> bool:
    stripped = DATE_RE.sub(" ", text)
    stripped = WEEKDAY_ANNOTATION_RE.sub(" ", stripped)
    stripped = CLOCK_RE.sub(" ", stripped)
    stripped = BARE_TIME_NOISE_RE.sub("", stripped)
    return not stripped.strip()


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _source(text: str) -> dict:
    return {"id": _id("s"), "kind": "pasted_notice", "text": text, "published_at": None}


def _now_iso() -> str:
    return datetime.now(get_zone()).replace(microsecond=0).isoformat()


def _event(source: dict, title: str, start: str | None, end: str | None, location: str | None, evidence: list, notes: list) -> dict:
    return {"id": _id("e"), "title": title[:200], "start_at": start, "end_at": end, "location": location, "status": "active",
            "source_id": source["id"], "evidence": evidence, "notes": list(dict.fromkeys(notes))[:100], "created_at": _now_iso()}


def _task(source: dict, title: str, deadline: str | None, evidence: list, notes: list, *, earliest: str | None = None,
          location: str | None = None, materials: list | None = None) -> dict:
    return {"id": _id("t"), "title": title[:200], "deadline_at": deadline, "estimate_minutes": None, "splittable": True,
            "min_block_minutes": None, "earliest_start_at": earliest, "priority": None, "status": "active",
            "location": location, "materials": list(dict.fromkeys(materials or []))[:30], "source_id": source["id"],
            "evidence": evidence, "notes": list(dict.fromkeys(notes))[:100], "created_at": _now_iso()}


def _iso(value: str | None) -> str | None:
    parsed = parse_dt(value) if value else None
    return parsed.isoformat() if parsed else None


def _sentence(text: str, start: int, end: int) -> str:
    left = max((match.end() for match in SENTENCE_END.finditer(text, 0, start)), default=0)
    right = SENTENCE_END.search(text, end)
    return text[left:right.start() if right else len(text)].strip()


def _clean_event_title(text: str, event: bool) -> str:
    if event:
        stripped = LEADING_EVENT_VERB.sub("", text).strip("：: ")
        if len(stripped) >= 2:
            return stripped
    return text


def _extract_paren_location(title: str) -> tuple[str, str | None]:
    match = PAREN_LOCATION_RE.search(title)
    if not match:
        return title, None
    candidate = match.group(1).strip()
    explicit = bool(re.match(r"^[（(]\s*(?:地点|地址)[：:\s]", match.group(0)))
    if not explicit and (NON_LOCATION_PAREN_RE.search(candidate) or not VENUE_HINT_RE.search(candidate)):
        return title, None
    cleaned = title[:match.start()].strip("：: ")
    if len(cleaned) < 2:
        return title, None
    return cleaned, candidate


def _adjacent_clause_title(text: str, start: int, end: int, event: bool) -> str | None:
    sent_left = max((m.end() for m in SENTENCE_END.finditer(text, 0, start)), default=0)
    sent_right_match = SENTENCE_END.search(text, end)
    sent_right = sent_right_match.start() if sent_right_match else len(text)
    sentence = text[sent_left:sent_right]
    rel_start, rel_end = start - sent_left, end - sent_left
    clauses = list(re.finditer(r"[^，,]+", sentence))
    idx = next((i for i, m in enumerate(clauses) if m.start() <= rel_start and rel_end <= m.end()), None)
    if idx is None:
        return None
    for step in (1, -1):
        cursor = idx + step
        while 0 <= cursor < len(clauses):
            piece = clauses[cursor].group().strip("：: ")
            if DATE_RE.search(piece) or CLOCK_RE.search(piece):
                break
            if piece and not LOCATION_CLAUSE_PREFIX.match(piece):
                candidate = _clean_event_title(LEADING.sub("", piece).strip("：: "), event)
                if len(candidate) >= 2:
                    return candidate
            cursor += step
    return None


def _title_and_location(text: str, start: int, end: int, event: bool) -> tuple[str, str | None]:
    """'请于{时间}前提交课程报告' -> '提交课程报告'; '拟于{时间}在中传礼堂举办大课' -> ('大课', '中传礼堂')."""
    left = max((match.end() for match in CLAUSE_END.finditer(text, 0, start)), default=0)
    right_match = CLAUSE_END.search(text, end)
    raw_before = DECORATIVE_PREFIX_RE.sub("", text[left:start].strip())
    raw_after = text[end:right_match.start() if right_match else len(text)].strip()
    before = TRAILING_PREPOSITION.sub("", LEADING.sub("", raw_before)).rstrip("：: ")
    inline_location: str | None = None
    after_source = raw_after
    if event:
        venue_match = INLINE_VENUE_EVENT_RE.match(raw_after)
        if venue_match:
            candidate_venue = venue_match.group(1).strip()
            rest = venue_match.group(2).strip("：: ")
            if VENUE_HINT_RE.search(candidate_venue) and not NON_LOCATION_PAREN_RE.search(candidate_venue):
                inline_location = candidate_venue
                if not rest and before:
                    return f"参加{before}", inline_location
                if rest:
                    after_source = rest
    after = LEADING.sub("", after_source).lstrip("：: ")
    if event and after in EVENT_VERBS and before:
        return f"参加{before}", inline_location
    if event and not before:
        after = _clean_event_title(after, event)
    title = DECORATIVE_PREFIX_RE.sub("", f"{before}{after}".strip("：: "))
    if event and GENERIC_TIME_LABEL_RE.fullmatch(title):
        topic_match = TOPIC_LINE_RE.search(text)
        if topic_match:
            return topic_match.group(1).strip(), inline_location
    if len(title) >= 2:
        return title, inline_location
    return _adjacent_clause_title(text, start, end, event) or _sentence(text, start, end), inline_location


def _title(text: str, start: int, end: int, event: bool) -> str:
    return _title_and_location(text, start, end, event)[0]


def _fallback_notice_title(text: str, guessed: str | None) -> str:
    if guessed and guessed not in {"user input", "未命名通知"}:
        return guessed[:200]
    cleaned = re.sub(r"^(?:各位(?:同学|老师|好)?|同学们|大家好)[，,：:\s]*", "", text.strip())
    notice_match = re.search(r"关于([^，,。；;\n]{4,46}?的通知)", cleaned)
    if notice_match:
        return f"关于{notice_match.group(1)}"
    first_clause = re.split(r"[。；;\n]", cleaned)[0].strip(" ，,：:")
    return (first_clause or text.strip())[:46]


def _sanitize_warnings(warnings: list[str]) -> list[str]:
    out: list[str] = []
    for w in warnings:
        cleaned = str(w or "").replace("reference_date", "原通知参照日")
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def items_from_rules(text: str, reference_date: str | None) -> dict[str, Any]:
    text, reference_date, timezone = validate_extraction_input({"text": text, "reference_date": reference_date})
    if _is_bare_time_only(text):
        raise ValueError("只识别到时间，没看到具体事项名称；请写清要做什么，例如「周一中午到下午5点开会」。")
    parsed = parse_notice_text(text, source="user input", reference_date=reference_date, timezone=timezone).to_dict()
    unresolved: list[dict[str, Any]] = []
    if reference_date is None:
        extract_time_candidates(text, reference_date=None, timezone=timezone, warnings=[], unresolved_out=unresolved)
    source = _source(text)
    events, tasks = [], []
    pending_confirmations: list[dict[str, Any]] = []
    extra_warnings = list(parsed["warnings"])
    covered_sentences: set[str] = set()
    had_negation_skip = False

    for point in parsed["time_points"]:
        sentence = _sentence(text, point["source_start"], point["source_end"]) or point["evidence"]
        covered_sentences.add(sentence)
        if NEGATION_ONLY_RE.search(sentence) and not CONTRAST_POSITIVE_RE.search(sentence):
            had_negation_skip = True
            extra_warnings.append("原文包含否定或取消表述，未自动创建待办；如需修改既有日程请使用变更核对。")
            continue
        evidence = [{"field": "title", "origin": "source_text", "source_id": source["id"], "quote": sentence}]
        notes = list(point["warnings"])
        start, end = _iso(point["value"]) if point["precision"] == "datetime" else None, _iso(point["end_value"])
        label = point["time_type"]
        title, inline_location = _title_and_location(text, point["source_start"], point["source_end"], label in EVENT_LABELS)
        title, paren_location = _extract_paren_location(title)
        location = next((place for place in parsed["locations"] if place in sentence), None) or paren_location or inline_location
        # A change notice says "地点改为学活305"; the place is what follows the verb (still a literal quote).
        if location:
            location = MOVED_TO.sub("", location) or location
        if start is None:
            notes.append(f"原文时间「{point['evidence']}」缺少具体日期或时刻，请补填。")
            tasks.append(_task(source, title, None, evidence, notes, location=location))
            continue
        quote = {"origin": "source_text", "source_id": source["id"], "quote": point["evidence"]}
        if label in EVENT_LABELS:
            fields = [{"field": "start_at", **quote}] + ([{"field": "end_at", **quote}] if end else [])
            if location:
                fields.append({"field": "location", "origin": "source_text", "source_id": source["id"], "quote": location})
            events.append(_event(source, title, start, end if point["kind"] == "interval" else None, location, evidence + fields, notes))
        elif label in WINDOW_LABELS and point["kind"] == "interval" and end:
            notes.append("这是办理窗口，可在开始与结束之间任选时间完成。")
            tasks.append(_task(source, title, end, evidence + [{"field": "earliest_start_at", **quote}, {"field": "deadline_at", **quote}],
                               notes, earliest=start, location=location))
        else:
            if location:
                evidence.append({"field": "location", "origin": "source_text", "source_id": source["id"], "quote": location})
            tasks.append(_task(source, title, end or start, evidence + [{"field": "deadline_at", **quote}], notes, location=location))

    for u in unresolved:
        sentence = _sentence(text, u["source_start"], u["source_end"]) or u["evidence"]
        covered_sentences.add(sentence)
        if parsed["time_points"] and (
            re.search(r"具体安排如下|安排如下|现将[^。；;\n]{0,12}通知如下", sentence)
            or (sentence.lstrip().startswith("【") and "通知】" in sentence)
        ):
            continue
        if NEGATION_ONLY_RE.search(sentence) and not CONTRAST_POSITIVE_RE.search(sentence):
            had_negation_skip = True
            extra_warnings.append("原文包含否定或取消表述，未自动创建待办；如需修改既有日程请使用变更核对。")
            continue
        is_ev = u["time_type"] in EVENT_LABELS or (
            u["is_interval"] and any(w in sentence for w in ("例会", "会议", "组会", "班会", "举行", "举办", "召开", "排练", "彩排", "面试", "答辩", "讲座", "比赛"))
        )
        title, inline_loc = _title_and_location(text, u["source_start"], u["source_end"], is_ev)
        title, paren_loc = _extract_paren_location(title)
        if len(unresolved) == 1 and not parsed["time_points"] and re.search(r"关于[^，,。；;\n]{4,46}?的通知", text):
            title = _fallback_notice_title(text, parsed["task_name"])
        location = next((place for place in parsed["locations"] if place in sentence), None) or paren_loc or inline_loc
        if location:
            location = MOVED_TO.sub("", location) or location
        evidence = [{"field": "title", "origin": "source_text", "source_id": source["id"], "quote": sentence}]
        if location and location in sentence:
            evidence.append({"field": "location", "origin": "source_text", "source_id": source["id"], "quote": location})
        reason = f"原文包含相对时间「{u['evidence']}」，缺少原通知参照日，暂未确定具体日期；请按今天计算或指定通知日期。"
        if is_ev:
            created_item = _event(source, title, None, None, location, evidence, [reason])
            events.append(created_item)
            item_kind = "event"
        else:
            created_item = _task(source, title, None, evidence, [reason], location=location)
            tasks.append(created_item)
            item_kind = "task"
        pending_confirmations.append({
            "kind": "missing_reference_date",
            "item_id": created_item["id"],
            "item_kind": item_kind,
            "title": created_item["title"],
            "quote": sentence,
            "raw_date": u["raw_date"],
            "reason": reason,
            "suggested_actions": ["use_today", "pick_reference_date"],
        })

    all_sentences = [s.strip() for s in SENTENCE_END.split(text) if s.strip()]
    if len(all_sentences) > 1:
        for raw_sent in all_sentences:
            if raw_sent in covered_sentences:
                continue
            cleaned_sent = DECORATIVE_PREFIX_RE.sub("", raw_sent).strip()
            if not cleaned_sent or META_SKIP_RE.match(cleaned_sent) or LOGISTICS_ONLY_RE.search(cleaned_sent):
                continue
            if NEGATION_ONLY_RE.search(cleaned_sent) and not CONTRAST_POSITIVE_RE.search(cleaned_sent):
                had_negation_skip = True
                extra_warnings.append("原文包含否定或取消表述，未自动创建待办；如需修改既有日程请使用变更核对。")
                continue
            if not (PENDING_TIME_CUE_RE.search(cleaned_sent) or ACTIONABLE_CLAUSE_RE.search(cleaned_sent)):
                continue
            # Preserve standalone undated action sentences so multi-sentence notices never silently drop them.
            title_cand = re.split(r"[，,](?=[^，,]*(?:时间|日期)?(?:另行通知|待定|暂定))", cleaned_sent)[0]
            title_cand = LEADING.sub("", title_cand).strip(" ，,：:")
            title_cand, paren_loc = _extract_paren_location(title_cand)
            if len(title_cand) < 2:
                continue
            ev_list = [{"field": "title", "origin": "source_text", "source_id": source["id"], "quote": raw_sent}]
            is_ev = any(k in title_cand for k in ("说明会", "座谈会", "讲座", "会议", "例会", "组会", "答辩", "面试", "晚会", "比赛")) and not re.search(
                r"报名|提交|准备|材料|填写", title_cand
            )
            if is_ev:
                events.append(_event(source, title_cand, None, None, paren_loc, ev_list, ["原文未给出具体日期或时刻，请核对补充。"]))
            else:
                tasks.append(_task(source, title_cand, None, ev_list, ["没有找到可计算的时间，截止未定义；有截止时请补填。"], location=paren_loc))

    if not events and not tasks and not had_negation_skip:
        trimmed = text.strip()
        quote_ev = [{"field": "title", "origin": "source_text", "source_id": source["id"], "quote": trimmed[:3000]}] if trimmed else []
        tasks.append(_task(source, _fallback_notice_title(text, parsed["task_name"]), None,
                           quote_ev, ["没有找到可计算的时间，截止未定义；有截止时请补填。"]))
    return {
        "source": source,
        "events": events,
        "tasks": tasks,
        "warnings": _sanitize_warnings(extra_warnings),
        "mode": "rules",
        "pending_confirmations": pending_confirmations,
        "reference_context": {
            "reference_date": reference_date,
            "source": "explicit" if reference_date else ("unresolved" if pending_confirmations else "not_needed"),
            "input_style": "notice",
        },
    }


def items_from_candidates(result: dict, text: str, reference_date: str | None = None) -> dict[str, Any]:
    source = _source(text)
    events, tasks = [], []
    for candidate in result["candidates"]:
        evidence = []
        for item in candidate["evidence"]:
            fields = ["earliest_start_at", "deadline_at"] if item["field"] == "visit_windows" else [FIELD_MAP.get(item["field"])]
            evidence.extend({"field": field, "origin": "source_text", "source_id": source["id"], "quote": item["quote"]}
                            for field in fields if field)
        notes = list(candidate["uncertainties"])
        if candidate["kind"] == "fixed":
            if candidate["materials"]:
                notes.append("需携带：" + "、".join(candidate["materials"]))
            events.append(_event(source, candidate["title"], candidate["fixed_start_at"], candidate["fixed_end_at"],
                                 candidate["location"], evidence, notes))
        elif candidate["kind"] == "visit_window" and candidate["visit_windows"]:
            window = candidate["visit_windows"][0]
            notes.append("这是办理窗口，可在开始与结束之间任选时间完成。")
            tasks.append(_task(source, candidate["title"], window["end"], evidence, notes, earliest=window["start"],
                               location=candidate["location"], materials=candidate["materials"]))
        else:
            tasks.append(_task(source, candidate["title"], candidate["deadline_at"], evidence, notes,
                               location=candidate["location"], materials=candidate["materials"]))
    return {"source": source, "events": events, "tasks": tasks, "warnings": list(result["warnings"]), "mode": "model"}
