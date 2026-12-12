"""Stateless, deterministic academic progress evaluation for Stage 2.

Pure stdlib implementation: never touches database/workspaces, never calls
external models, never fabricates class timeslots, GPA formulas, or graduation
conclusions, and never echoes sensitive values in validation errors.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal, InvalidOperation
import re
from typing import Any

SUPPORTED_SCHEMA_VERSION = 1
MAX_ACADEMIC_BODY_BYTES = 262_144

MAX_GROUPS = 200
MAX_COURSES = 2000
MAX_ATTEMPTS = 2000
MAX_TEACHING_PLAN = 2000
MAX_SUBSTITUTIONS = 500
MAX_GROUP_COURSE_IDS = 500
MAX_MANUAL_RULES = 20
MAX_UNRECOGNIZED_RULES = 100

VALID_GROUP_KINDS = frozenset({"all", "choose", "credits", "exclusive_branch", "manual_rule"})
VALID_ATTEMPT_STATUSES = frozenset({"passed", "in_progress", "failed", "withdrawn"})
VALID_SUBSTITUTION_STATUSES = frozenset({"unverified", "pending", "disputed", "rejected"})

TOP_LEVEL_KEYS = frozenset({"schema_version", "plan", "attempts", "teaching_plan", "substitutions"})
PLAN_KEYS = frozenset({"id", "version", "source", "title", "groups", "courses", "unrecognized_rules"})
COURSE_KEYS = frozenset({"id", "title", "credits", "recommended_term"})
GROUP_KEYS = frozenset(
    {"id", "label", "kind", "course_ids", "min_courses", "min_credits", "exclusive_group_ids", "manual_rules"}
)
UNRECOGNIZED_RULE_KEYS = frozenset({"id", "group_ids", "description"})
ATTEMPT_KEYS = frozenset({"id", "course_id", "term", "status", "title", "credits", "group_id", "substitute_for"})
TEACHING_PLAN_KEYS = frozenset({"course_id", "recommended_term", "group_id", "note"})
SUBSTITUTION_KEYS = frozenset({"id", "from_course_id", "to_course_id", "status", "group_id", "reason"})

SENSITIVE_FORBIDDEN_FIELDS = frozenset(
    {
        "student_id",
        "student_no",
        "student_name",
        "name",
        "id_card",
        "phone",
        "email",
        "score",
        "grade",
        "gpa",
        "grade_point",
        "rank",
        "raw_html",
        "raw_text",
        "transcript",
        "attachment",
        "file_content",
        "captcha",
        "password",
        "cookie",
        "token",
    }
)

SOURCE_RE = re.compile(r"^[a-z0-9_-]{1,40}$")
DECIMAL_CREDIT_RE = re.compile(r"^\d+(?:\.\d{1,2})?$")
MAX_COURSE_CREDITS = Decimal("50")
MAX_GROUP_CREDITS = Decimal("999")

_CN_DIGIT_MAP = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_ACAD_SPAN_RE = re.compile(
    r"^(?P<y1>(?:19|20)\d{2})\s*[-~—–]\s*(?P<y2>(?:19|20)\d{2})\s*(?:学年第?\s*|年|[-/(\s]*)(?P<sub>0?[1-3]|一|二|三|上|下|秋|春|夏|暑|小学期|fall|autumn|spring|summer)(?:[)）\s]*(?:季)?(?:学期|期)?)$",
    re.IGNORECASE,
)
_ACAD_SUB_MAP = {
    "1": 1, "01": 1, "一": 1, "上": 1, "秋": 1, "fall": 1, "autumn": 1,
    "2": 2, "02": 2, "二": 2, "下": 2, "春": 2, "spring": 2,
    "3": 3, "03": 3, "三": 3, "夏": 3, "暑": 3, "小学期": 3, "summer": 3,
}
_YEAR_SEQ_RE = re.compile(
    r"^(?P<y>(?:19|20)\d{2})\s*(?:(?:[-/.]|[(（]|年?\s*第?)\s*(?P<sub>0?[1-3]|一|二|三)\s*(?:[)）]|学期|期)?|年?\s*(?P<half>上|下)\s*(?:半年|学期|期)?)$"
)
_YEAR_SEASON_RE = re.compile(
    r"^(?P<y>(?:19|20)\d{2})\s*(?:[-/\s]*|(?:年)?\s*)(?P<season>spring|summer|fall|autumn|winter|春季?|夏季?|暑期?|秋季?|冬季?)(?:学期|期)?$",
    re.IGNORECASE,
)
_SEASON_SUB_MAP = {
    "spring": 1, "春": 1, "春季": 1,
    "summer": 2, "夏": 2, "夏季": 2, "暑": 2, "暑期": 2,
    "fall": 3, "autumn": 3, "秋": 3, "秋季": 3,
    "winter": 4, "冬": 4, "冬季": 4,
}
_CN_TERM_RE = re.compile(r"^第\s*(?P<num>[0-9]{1,2}|[一二三四五六七八九十两]{1,3})\s*学期?$")
_GRADE_TERM_RE = re.compile(
    r"^(?P<level>大|研)(?P<gr>[一二三四五六1-6])\s*(?:(?P<sub>上|下|秋|春|夏|暑|小学期)(?:季?(?:学期|期))?|第\s*(?P<nth>[1-3一二三])\s*学期?)$"
)
_GRADE_NUM_MAP = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6}
_GRADE_SUB_MAP = {"上": 1, "秋": 1, "1": 1, "一": 1, "下": 2, "春": 2, "2": 2, "二": 2, "夏": 3, "暑": 3, "小学期": 3, "3": 3, "三": 3}


def _parse_cn_small_int(text: str) -> int | None:
    s = text.strip()
    if not s:
        return None
    if s.isdigit():
        val = int(s)
        return val if 1 <= val <= 99 else None
    if s == "十":
        return 10
    if len(s) == 1:
        val = _CN_DIGIT_MAP.get(s)
        return val if val and 1 <= val <= 9 else None
    if len(s) == 2 and s[0] == "十":
        ones = _CN_DIGIT_MAP.get(s[1])
        return (10 + ones) if ones and 1 <= ones <= 9 else None
    if len(s) == 2 and s[1] == "十":
        tens = _CN_DIGIT_MAP.get(s[0])
        return (tens * 10) if tens and 2 <= tens <= 9 else None
    if len(s) == 3 and s[1] == "十":
        tens = _CN_DIGIT_MAP.get(s[0])
        ones = _CN_DIGIT_MAP.get(s[2])
        if tens and 2 <= tens <= 9 and ones and 1 <= ones <= 9:
            return tens * 10 + ones
    return None


def _parse_term(term: str) -> tuple[str, tuple[int, ...]] | None:
    """Parse explicitly recognized academic term representations into comparable keys."""
    s = term.strip()
    if not s:
        return None
    if s.isdigit() and len(s) <= 2:
        n = int(s)
        return ("numeric", (n,)) if 1 <= n <= 99 else None
    m_cn = _CN_TERM_RE.fullmatch(s)
    if m_cn:
        n = _parse_cn_small_int(m_cn.group("num"))
        return ("numeric", (n,)) if n is not None else None
    m_acad = _ACAD_SPAN_RE.fullmatch(s)
    if m_acad:
        y1, y2 = int(m_acad.group("y1")), int(m_acad.group("y2"))
        if y2 == y1 + 1:
            return ("acad_span", (y1, _ACAD_SUB_MAP[m_acad.group("sub").lower()]))
        return None
    m_yseq = _YEAR_SEQ_RE.fullmatch(s)
    if m_yseq:
        y = int(m_yseq.group("y"))
        raw_sub = m_yseq.group("sub") or m_yseq.group("half")
        return ("year_seq", (y, _ACAD_SUB_MAP[raw_sub]))
    m_ysea = _YEAR_SEASON_RE.fullmatch(s)
    if m_ysea:
        y = int(m_ysea.group("y"))
        return ("year_season", (y, _SEASON_SUB_MAP[m_ysea.group("season").lower()]))
    m_gr = _GRADE_TERM_RE.fullmatch(s)
    if m_gr:
        lvl = m_gr.group("level")
        if lvl == "研" and m_gr.group("gr") in {"六", "6"}:
            return None
        scheme = "grade_term" if lvl == "大" else "grad_term"
        gr = _GRADE_NUM_MAP[m_gr.group("gr")]
        sub = _GRADE_SUB_MAP[m_gr.group("sub") or m_gr.group("nth")]
        return (scheme, (gr, sub))
    return None


def _compare_terms(term_a: str, term_b: str) -> int | None:
    """Compare chronological order of two terms; returns None when uncomparable."""
    pa = _parse_term(term_a)
    pb = _parse_term(term_b)
    if pa is not None and pb is not None and pa[0] == pb[0]:
        return -1 if pa[1] < pb[1] else (1 if pa[1] > pb[1] else 0)
    if term_a == term_b:
        return 0
    return None


def _term_sort_key(attempt: dict[str, Any]) -> tuple[int, str, tuple[int, ...], str, str]:
    parsed = _parse_term(attempt["term"])
    if parsed is not None:
        return (0, parsed[0], parsed[1], attempt["term"], attempt["id"])
    return (1, "", (), attempt["term"], attempt["id"])


class AcademicValidationError(ValueError):
    """Sanitized validation error with deterministic HTTP status & machine code."""

    def __init__(self, message: str, code: str = "academic_invalid_payload", status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _format_decimal(value: Decimal) -> str:
    """Format Decimal as fixed-point string with >=1 fractional digit, never scientific."""
    text = format(value, "f")
    if "." not in text:
        return f"{text}.0"
    int_part, frac_part = text.split(".", 1)
    frac_part = frac_part.rstrip("0") or "0"
    return f"{int_part}.{frac_part}"


def _has_control_chars(text: str, *, allow_newlines: bool = False) -> bool:
    for ch in text:
        code = ord(ch)
        if code == 127 or (code < 32 and (not allow_newlines or ch not in "\t\n\r")):
            return True
    return False


def _check_dict_keys(obj: object, allowed: frozenset[str], location: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise AcademicValidationError(f"{location}必须是对象", "academic_invalid_type")
    for raw_key in obj.keys():
        if not isinstance(raw_key, str):
            raise AcademicValidationError(f"{location}存在非字符串键名", "academic_invalid_type")
        if raw_key.lower() in SENSITIVE_FORBIDDEN_FIELDS:
            raise AcademicValidationError(
                f"{location}包含禁止上传的敏感身份或原始成绩字段",
                "academic_forbidden_field",
            )
    for key in obj.keys():
        if key not in allowed:
            raise AcademicValidationError(f"{location}包含未定义字段「{key}」", "academic_unknown_field")
    return obj


def _require_identifier(obj: dict[str, Any], key: str, location: str, max_len: int = 80) -> str:
    if key not in obj or obj[key] is None:
        raise AcademicValidationError(f"{location}缺少必填字段「{key}」", "academic_missing_field")
    val = obj[key]
    if not isinstance(val, str):
        raise AcademicValidationError(f"{location}.{key} 必须是字符串", "academic_invalid_type")
    if not val or val != val.strip() or len(val) > max_len or _has_control_chars(val):
        raise AcademicValidationError(f"{location}.{key} 格式无效或包含首尾空白/控制字符", "academic_invalid_type")
    return val


def _optional_identifier(obj: dict[str, Any], key: str, location: str, max_len: int = 80) -> str | None:
    if key not in obj or obj[key] is None:
        return None
    val = obj[key]
    if not isinstance(val, str):
        raise AcademicValidationError(f"{location}.{key} 必须是字符串或 null", "academic_invalid_type")
    if not val:
        return None
    if val != val.strip() or len(val) > max_len or _has_control_chars(val):
        raise AcademicValidationError(f"{location}.{key} 格式无效或包含首尾空白/控制字符", "academic_invalid_type")
    return val


def _require_text(obj: dict[str, Any], key: str, location: str, max_len: int = 120) -> str:
    if key not in obj or obj[key] is None:
        raise AcademicValidationError(f"{location}缺少必填字段「{key}」", "academic_missing_field")
    val = obj[key]
    if not isinstance(val, str):
        raise AcademicValidationError(f"{location}.{key} 必须是字符串", "academic_invalid_type")
    stripped = val.strip()
    if not stripped or len(stripped) > max_len or _has_control_chars(val):
        raise AcademicValidationError(f"{location}.{key} 须为 1 到 {max_len} 字的有效文本", "academic_invalid_type")
    return stripped


def _optional_text(obj: dict[str, Any], key: str, location: str, max_len: int = 120) -> str | None:
    if key not in obj or obj[key] is None:
        return None
    val = obj[key]
    if not isinstance(val, str):
        raise AcademicValidationError(f"{location}.{key} 必须是字符串或 null", "academic_invalid_type")
    stripped = val.strip()
    if not stripped:
        return None
    if len(stripped) > max_len or _has_control_chars(val):
        raise AcademicValidationError(f"{location}.{key} 须为不超过 {max_len} 字的有效文本", "academic_invalid_type")
    return stripped


def _require_int(obj: dict[str, Any], key: str, location: str, *, min_value: int = 1) -> int:
    if key not in obj or obj[key] is None:
        raise AcademicValidationError(f"{location}缺少必填整数字段「{key}」", "academic_missing_field")
    val = obj[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise AcademicValidationError(f"{location}.{key} 必须是整数", "academic_invalid_type")
    if val < min_value:
        raise AcademicValidationError(f"{location}.{key} 不得小于 {min_value}", "academic_invalid_rule")
    return val


def _parse_credit(
    val: object,
    location: str,
    *,
    allow_zero: bool = True,
    max_credits: Decimal = MAX_COURSE_CREDITS,
) -> Decimal:
    if not isinstance(val, str) or not DECIMAL_CREDIT_RE.fullmatch(val):
        raise AcademicValidationError(
            f"{location} 必须是非负且最多两位小数的十进制字符串",
            "academic_invalid_credit",
        )
    try:
        dec = Decimal(val)
    except InvalidOperation as exc:
        raise AcademicValidationError(f"{location} 学分格式无法解析", "academic_invalid_credit") from exc
    if (not allow_zero and dec <= Decimal("0")) or dec < Decimal("0") or dec > max_credits:
        raise AcademicValidationError(f"{location} 学分超出允许范围", "academic_invalid_credit")
    return dec


def _require_list(obj: dict[str, Any], key: str, location: str, *, max_items: int) -> list[Any]:
    if key not in obj or obj[key] is None:
        raise AcademicValidationError(f"{location}缺少必填数组「{key}」", "academic_missing_field")
    val = obj[key]
    if not isinstance(val, list):
        raise AcademicValidationError(f"{location}.{key} 必须是数组", "academic_invalid_type")
    if len(val) > max_items:
        raise AcademicValidationError(f"{location}.{key} 超出上限 {max_items} 条", "academic_limit_exceeded")
    return val


def _optional_list(obj: dict[str, Any], key: str, location: str, *, max_items: int) -> list[Any]:
    if key not in obj or obj[key] is None:
        return []
    val = obj[key]
    if not isinstance(val, list):
        raise AcademicValidationError(f"{location}.{key} 必须是数组", "academic_invalid_type")
    if len(val) > max_items:
        raise AcademicValidationError(f"{location}.{key} 超出上限 {max_items} 条", "academic_limit_exceeded")
    return val


def _validate_and_normalize(payload: object) -> dict[str, Any]:
    root = _check_dict_keys(payload, TOP_LEVEL_KEYS, "request")

    if "schema_version" not in root:
        raise AcademicValidationError("请求缺少 schema_version", "academic_missing_field")
    schema_version = root["schema_version"]
    if isinstance(schema_version, bool) or schema_version != SUPPORTED_SCHEMA_VERSION:
        raise AcademicValidationError("仅支持 schema_version = 1", "academic_unsupported_schema")

    if "plan" not in root:
        raise AcademicValidationError("请求缺少 plan 对象", "academic_missing_field")
    plan_raw = _check_dict_keys(root["plan"], PLAN_KEYS, "plan")
    plan_id = _require_identifier(plan_raw, "id", "plan", max_len=120)
    plan_version = _require_identifier(plan_raw, "version", "plan", max_len=64)
    source = "manual"
    if "source" in plan_raw and plan_raw["source"] is not None:
        if not isinstance(plan_raw["source"], str) or not SOURCE_RE.fullmatch(plan_raw["source"]):
            raise AcademicValidationError("plan.source 格式无效", "academic_invalid_type")
        source = plan_raw["source"]
    _optional_text(plan_raw, "title", "plan", max_len=120)

    raw_courses = _require_list(plan_raw, "courses", "plan", max_items=MAX_COURSES)
    courses: dict[str, dict[str, Any]] = {}
    for idx, entry in enumerate(raw_courses):
        cobj = _check_dict_keys(entry, COURSE_KEYS, f"plan.courses[{idx}]")
        cid = _require_identifier(cobj, "id", f"plan.courses[{idx}]", max_len=64)
        if cid in courses:
            raise AcademicValidationError("plan.courses 存在重复课程号", "academic_duplicate_id")
        title = _require_text(cobj, "title", f"plan.courses[{idx}]", max_len=120)
        if "credits" not in cobj or cobj["credits"] is None:
            raise AcademicValidationError(f"plan.courses[{idx}]缺少必填字段「credits」", "academic_missing_field")
        credits = _parse_credit(cobj["credits"], f"plan.courses[{idx}].credits", allow_zero=True)
        _optional_identifier(cobj, "recommended_term", f"plan.courses[{idx}]", max_len=32)
        courses[cid] = {"id": cid, "title": title, "credits": credits}

    raw_groups = _require_list(plan_raw, "groups", "plan", max_items=MAX_GROUPS)
    groups: list[dict[str, Any]] = []
    group_map: dict[str, dict[str, Any]] = {}
    for idx, entry in enumerate(raw_groups):
        loc = f"plan.groups[{idx}]"
        gobj = _check_dict_keys(entry, GROUP_KEYS, loc)
        gid = _require_identifier(gobj, "id", loc, max_len=80)
        if gid in group_map:
            raise AcademicValidationError("plan.groups 存在重复组 ID", "academic_duplicate_id")
        label = _require_text(gobj, "label", loc, max_len=120)
        if "kind" not in gobj or gobj["kind"] is None:
            raise AcademicValidationError(f"{loc}缺少必填字段「kind」", "academic_missing_field")
        kind = gobj["kind"]
        if not isinstance(kind, str):
            raise AcademicValidationError(f"{loc}.kind 必须是字符串", "academic_invalid_type")
        if kind not in VALID_GROUP_KINDS:
            raise AcademicValidationError(f"{loc}.kind 取值不受支持", "academic_invalid_group_kind")

        cids_raw = _require_list(gobj, "course_ids", loc, max_items=MAX_GROUP_COURSE_IDS)
        seen_cids: set[str] = set()
        course_ids: list[str] = []
        for c_idx, raw_cid in enumerate(cids_raw):
            if not isinstance(raw_cid, str) or not raw_cid or raw_cid != raw_cid.strip() or _has_control_chars(raw_cid):
                raise AcademicValidationError(f"{loc}.course_ids[{c_idx}] 格式无效", "academic_invalid_type")
            if raw_cid in seen_cids:
                raise AcademicValidationError(f"{loc}.course_ids 存在重复课程号", "academic_duplicate_id")
            if raw_cid not in courses:
                raise AcademicValidationError(f"{loc}.course_ids 引用了方案中不存在的课程号", "academic_invalid_reference")
            seen_cids.add(raw_cid)
            course_ids.append(raw_cid)

        min_courses: int | None = None
        min_credits: Decimal | None = None
        if kind == "choose":
            min_courses = _require_int(gobj, "min_courses", loc, min_value=1)
            if gobj.get("min_credits") is not None:
                raise AcademicValidationError(f"{loc} 为 choose 组，不应同时设置 min_credits", "academic_invalid_rule")
        elif kind == "credits":
            if "min_credits" not in gobj or gobj["min_credits"] is None:
                raise AcademicValidationError(f"{loc} 缺少必填字段「min_credits」", "academic_missing_field")
            min_credits = _parse_credit(
                gobj["min_credits"],
                f"{loc}.min_credits",
                allow_zero=False,
                max_credits=MAX_GROUP_CREDITS,
            )
            if gobj.get("min_courses") is not None:
                raise AcademicValidationError(f"{loc} 为 credits 组，不应同时设置 min_courses", "academic_invalid_rule")
        else:
            if gobj.get("min_courses") is not None or gobj.get("min_credits") is not None:
                raise AcademicValidationError(f"{loc}.kind={kind} 不允许设置 min_courses 或 min_credits", "academic_invalid_rule")

        raw_excl = _optional_list(gobj, "exclusive_group_ids", loc, max_items=MAX_GROUPS)
        excl_ids: list[str] = []
        for ex_idx, ex_id in enumerate(raw_excl):
            if not isinstance(ex_id, str) or not ex_id or ex_id != ex_id.strip() or _has_control_chars(ex_id):
                raise AcademicValidationError(f"{loc}.exclusive_group_ids[{ex_idx}] 格式无效", "academic_invalid_type")
            excl_ids.append(ex_id)

        raw_manual = _optional_list(gobj, "manual_rules", loc, max_items=MAX_MANUAL_RULES)
        manual_rules: list[str] = []
        for mr_idx, mr in enumerate(raw_manual):
            if not isinstance(mr, str) or not mr.strip() or len(mr.strip()) > 200 or _has_control_chars(mr):
                raise AcademicValidationError(f"{loc}.manual_rules[{mr_idx}] 须为 1 到 200 字文本", "academic_invalid_type")
            manual_rules.append(mr.strip())

        g_norm = {
            "id": gid,
            "label": label,
            "kind": kind,
            "course_ids": course_ids,
            "course_set": seen_cids,
            "min_courses": min_courses,
            "min_credits": min_credits,
            "exclusive_group_ids": excl_ids,
            "manual_rules": manual_rules,
        }
        groups.append(g_norm)
        group_map[gid] = g_norm

    for g in groups:
        for ex_id in g["exclusive_group_ids"]:
            if ex_id == g["id"] or ex_id not in group_map:
                raise AcademicValidationError("exclusive_group_ids 引用了自身或不存在的课程组", "academic_invalid_reference")

    raw_unrec = _optional_list(plan_raw, "unrecognized_rules", "plan", max_items=MAX_UNRECOGNIZED_RULES)
    unrecognized_rules: list[dict[str, Any]] = []
    seen_rule_ids: set[str] = set()
    for idx, entry in enumerate(raw_unrec):
        loc = f"plan.unrecognized_rules[{idx}]"
        robj = _check_dict_keys(entry, UNRECOGNIZED_RULE_KEYS, loc)
        rid = _require_identifier(robj, "id", loc, max_len=80)
        if rid in seen_rule_ids:
            raise AcademicValidationError("plan.unrecognized_rules 存在重复 ID", "academic_duplicate_id")
        seen_rule_ids.add(rid)
        rgids_raw = _require_list(robj, "group_ids", loc, max_items=MAX_GROUPS)
        rgids: list[str] = []
        for g_idx, rgid in enumerate(rgids_raw):
            if not isinstance(rgid, str) or rgid not in group_map:
                raise AcademicValidationError(f"{loc}.group_ids[{g_idx}] 引用了不存在的课程组", "academic_invalid_reference")
            rgids.append(rgid)
        desc = _optional_text(robj, "description", loc, max_len=200)
        unrecognized_rules.append({"id": rid, "group_ids": rgids, "description": desc})

    raw_attempts = _require_list(root, "attempts", "request", max_items=MAX_ATTEMPTS)
    attempts: list[dict[str, Any]] = []
    seen_attempt_ids: set[str] = set()
    for idx, entry in enumerate(raw_attempts):
        loc = f"attempts[{idx}]"
        aobj = _check_dict_keys(entry, ATTEMPT_KEYS, loc)
        aid = _require_identifier(aobj, "id", loc, max_len=80)
        if aid in seen_attempt_ids:
            raise AcademicValidationError("attempts 存在重复修读记录 ID", "academic_duplicate_id")
        seen_attempt_ids.add(aid)
        if "course_id" not in aobj:
            raise AcademicValidationError(f"{loc}缺少必填字段「course_id」", "academic_missing_field")
        cid = _optional_identifier(aobj, "course_id", loc, max_len=64)
        term = _require_identifier(aobj, "term", loc, max_len=32)
        if "status" not in aobj or aobj["status"] is None:
            raise AcademicValidationError(f"{loc}缺少必填字段「status」", "academic_missing_field")
        status = aobj["status"]
        if not isinstance(status, str):
            raise AcademicValidationError(f"{loc}.status 必须是字符串", "academic_invalid_type")
        if status not in VALID_ATTEMPT_STATUSES:
            raise AcademicValidationError(f"{loc}.status 取值无效", "academic_invalid_status")

        title = _optional_text(aobj, "title", loc, max_len=120)
        credits_val: Decimal | None = None
        if aobj.get("credits") is not None:
            credits_val = _parse_credit(aobj["credits"], f"{loc}.credits", allow_zero=True)

        group_id = _optional_identifier(aobj, "group_id", loc, max_len=80)
        if group_id is not None:
            if group_id not in group_map:
                raise AcademicValidationError(f"{loc}.group_id 引用了不存在的课程组", "academic_invalid_reference")
            if cid is not None and cid not in group_map[group_id]["course_set"]:
                raise AcademicValidationError(f"{loc}.group_id 与该课程所属方案组不一致", "academic_invalid_reference")

        substitute_for = _optional_identifier(aobj, "substitute_for", loc, max_len=64)
        if substitute_for is not None and substitute_for not in courses:
            raise AcademicValidationError(f"{loc}.substitute_for 引用了方案中不存在的课程号", "academic_invalid_reference")

        attempts.append(
            {
                "id": aid,
                "course_id": cid,
                "term": term,
                "status": status,
                "title": title,
                "credits": credits_val,
                "group_id": group_id,
                "substitute_for": substitute_for,
            }
        )

    raw_teaching = _optional_list(root, "teaching_plan", "request", max_items=MAX_TEACHING_PLAN)
    for idx, entry in enumerate(raw_teaching):
        loc = f"teaching_plan[{idx}]"
        tobj = _check_dict_keys(entry, TEACHING_PLAN_KEYS, loc)
        tcid = _require_identifier(tobj, "course_id", loc, max_len=64)
        if tcid not in courses:
            raise AcademicValidationError(f"{loc}.course_id 引用了方案中不存在的课程号", "academic_invalid_reference")
        _require_identifier(tobj, "recommended_term", loc, max_len=32)
        tgid = _optional_identifier(tobj, "group_id", loc, max_len=80)
        if tgid is not None and tgid not in group_map:
            raise AcademicValidationError(f"{loc}.group_id 引用了不存在的课程组", "academic_invalid_reference")
        _optional_text(tobj, "note", loc, max_len=120)

    raw_subs = _optional_list(root, "substitutions", "request", max_items=MAX_SUBSTITUTIONS)
    substitutions: list[dict[str, Any]] = []
    seen_sub_ids: set[str] = set()
    for idx, entry in enumerate(raw_subs):
        loc = f"substitutions[{idx}]"
        sobj = _check_dict_keys(entry, SUBSTITUTION_KEYS, loc)
        sid = _require_identifier(sobj, "id", loc, max_len=80)
        if sid in seen_sub_ids:
            raise AcademicValidationError("substitutions 存在重复 ID", "academic_duplicate_id")
        seen_sub_ids.add(sid)
        from_cid = _require_identifier(sobj, "from_course_id", loc, max_len=64)
        to_cid = _require_identifier(sobj, "to_course_id", loc, max_len=64)
        if to_cid not in courses:
            raise AcademicValidationError(f"{loc}.to_course_id 引用了方案中不存在的课程号", "academic_invalid_reference")
        if "status" not in sobj or sobj["status"] is None:
            raise AcademicValidationError(f"{loc}缺少必填字段「status」", "academic_missing_field")
        s_status = sobj["status"]
        if not isinstance(s_status, str) or s_status not in VALID_SUBSTITUTION_STATUSES:
            raise AcademicValidationError(f"{loc}.status 取值无效", "academic_invalid_status")
        sgid = _optional_identifier(sobj, "group_id", loc, max_len=80)
        if sgid is not None:
            if sgid not in group_map:
                raise AcademicValidationError(f"{loc}.group_id 引用了不存在的课程组", "academic_invalid_reference")
            if to_cid not in group_map[sgid]["course_set"]:
                raise AcademicValidationError(f"{loc}.group_id 与被替代目标课程所属方案组不一致", "academic_invalid_reference")
        reason = _optional_text(sobj, "reason", loc, max_len=120)
        substitutions.append(
            {
                "id": sid,
                "from_course_id": from_cid,
                "to_course_id": to_cid,
                "status": s_status,
                "group_id": sgid,
                "reason": reason,
            }
        )

    return {
        "schema_version": schema_version,
        "plan": {
            "id": plan_id,
            "version": plan_version,
            "source": source,
            "groups": groups,
            "group_map": group_map,
            "courses": courses,
            "unrecognized_rules": unrecognized_rules,
        },
        "attempts": attempts,
        "substitutions": substitutions,
    }


def evaluate_academic_progress(payload: object) -> dict[str, Any]:
    """Deterministically evaluate academic progress from plan & attempt evidence."""
    data = _validate_and_normalize(payload)
    plan = data["plan"]
    groups: list[dict[str, Any]] = plan["groups"]
    group_map: dict[str, dict[str, Any]] = plan["group_map"]
    courses: dict[str, dict[str, Any]] = plan["courses"]
    attempts: list[dict[str, Any]] = data["attempts"]
    substitutions: list[dict[str, Any]] = data["substitutions"]

    course_to_groups: dict[str, list[str]] = defaultdict(list)
    for g in groups:
        for cid in g["course_ids"]:
            course_to_groups[cid].append(g["id"])
    for cid in course_to_groups:
        course_to_groups[cid].sort()

    title_to_groups: dict[str, set[str]] = defaultdict(set)
    for cid, course in courses.items():
        for gid in course_to_groups.get(cid, ()):
            title_to_groups[course["title"]].add(gid)

    pending_map: dict[tuple[str, tuple[str, ...], tuple[str, ...]], dict[str, Any]] = {}
    pending_group_ids: set[str] = set()

    def add_pending(code: str, group_ids: list[str] | set[str], attempt_ids: list[str] | set[str], message: str) -> None:
        gids = tuple(sorted(set(group_ids)))
        aids = tuple(sorted(set(attempt_ids)))
        key = (code, gids, aids)
        if key not in pending_map:
            pending_map[key] = {
                "code": code,
                "group_ids": list(gids),
                "attempt_ids": list(aids),
                "message": message,
            }

    # 1. Group-level rules requiring manual confirmation (exclusive branches & manual rules).
    for g in groups:
        if g["kind"] == "exclusive_branch" or g["exclusive_group_ids"]:
            involved = sorted({g["id"], *g["exclusive_group_ids"]})
            add_pending(
                "exclusive_branch",
                involved,
                [],
                f"课程组「{', '.join(involved)}」涉及方向互斥规则，需人工核对所选培养方向。",
            )
            pending_group_ids.update(involved)
        if g["kind"] == "manual_rule" or g["manual_rules"]:
            add_pending(
                "unsupported_rule",
                [g["id"]],
                [],
                f"课程组「{g['label']}」包含暂未结构化的人工校规，请人工核对认定要求。",
            )
            pending_group_ids.add(g["id"])

    for rule in plan["unrecognized_rules"]:
        gids = sorted(rule["group_ids"])
        desc = rule["description"] or f"规则 {rule['id']} 暂不支持自动核算"
        add_pending("unsupported_rule", gids, [], f"培养方案存在未自动识别校规（{desc}），请人工核对。")
        pending_group_ids.update(gids)

    # 2. Index active substitutions by from_course_id and handle explicit declaration entries.
    sub_by_from: dict[str, list[dict[str, Any]]] = defaultdict(list)
    active_attempts_by_from: dict[str, list[str]] = defaultdict(list)
    for sub in substitutions:
        if sub["status"] != "rejected":
            sub_by_from[sub["from_course_id"]].append(sub)

    for a in attempts:
        if a["course_id"] and a["status"] in {"passed", "in_progress"}:
            active_attempts_by_from[a["course_id"]].append(a["id"])

    sub_covered_attempt_ids: set[str] = set()
    for from_cid, subs in sorted(sub_by_from.items()):
        matched_aids = sorted(active_attempts_by_from.get(from_cid, ()))
        for sub in subs:
            if not matched_aids and sub["status"] != "disputed":
                continue
            target_groups = [sub["group_id"]] if sub["group_id"] else course_to_groups.get(sub["to_course_id"], [])
            add_pending(
                "unverified_substitution",
                target_groups,
                matched_aids,
                f"存在待认定课程替代声明（{from_cid} 替代 {sub['to_course_id']}），未自动计入学分。",
            )
            pending_group_ids.update(target_groups)
            sub_covered_attempt_ids.update(matched_aids)

    # 3. Bucket attempts: missing course_id, substitute_for, unmapped, or known plan course_id.
    known_attempts_by_course: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unmapped_attempt_ids: list[str] = []

    for a in attempts:
        cid = a["course_id"]
        if a["substitute_for"] is not None:
            if a["status"] in {"passed", "in_progress"}:
                target_groups = course_to_groups.get(a["substitute_for"], [])
                add_pending(
                    "unverified_substitution",
                    target_groups,
                    [a["id"]],
                    f"修读记录「{a['id']}」声明替代「{a['substitute_for']}」，尚未认定，不自动抵扣。",
                )
                pending_group_ids.update(target_groups)
            continue

        if cid is None:
            affected = [a["group_id"]] if a["group_id"] else (
                sorted(title_to_groups.get(a["title"] or "", set()))
                if a["status"] in {"passed", "in_progress"}
                else []
            )
            add_pending(
                "missing_course_id",
                affected,
                [a["id"]],
                f"修读记录「{a['id']}」缺少课程号，禁止按课名自动匹配，请补充课程号后核对。",
            )
            if a["status"] in {"passed", "in_progress"}:
                pending_group_ids.update(affected)
            continue

        if a["id"] in sub_covered_attempt_ids:
            continue

        if cid not in courses:
            if a["status"] in {"passed", "in_progress"}:
                unmapped_attempt_ids.append(a["id"])
            continue

        known_attempts_by_course[cid].append(a)

    if unmapped_attempt_ids:
        add_pending(
            "unmapped_course",
            [],
            unmapped_attempt_ids,
            "存在未归入当前培养方案课程目录的修读记录，请确认是否纳入选修或替代认定。",
        )

    # 4. Evaluate each known course deterministically (retakes, conflicts, credit mismatches, cross-group ambiguity).
    group_passed: dict[str, list[tuple[str, str]]] = defaultdict(list)       # gid -> [(course_id, attempt_id)]
    group_in_progress: dict[str, list[tuple[str, str]]] = defaultdict(list)  # gid -> [(course_id, attempt_id)]

    for cid, course_attempts in sorted(known_attempts_by_course.items()):
        groups_for_course = course_to_groups.get(cid, [])
        if not groups_for_course:
            active_orphans = [a["id"] for a in course_attempts if a["status"] in {"passed", "in_progress"}]
            if active_orphans:
                add_pending(
                    "unmapped_course",
                    [],
                    active_orphans,
                    f"课程「{cid}」未绑定任何课程组，请人工确认归属组。",
                )
            continue

        # 4a. Check conflicting evidence on the same course_id.
        by_term: dict[tuple[str, tuple[Any, ...]], set[str]] = defaultdict(set)
        passed_list: list[dict[str, Any]] = []
        in_progress_list: list[dict[str, Any]] = []
        failed_list: list[dict[str, Any]] = []
        for a in course_attempts:
            st = a["status"]
            if st != "withdrawn":
                tkey = _parse_term(a["term"]) or ("raw", (a["term"],))
                by_term[tkey].add(st)
            if st == "passed":
                passed_list.append(a)
            elif st == "in_progress":
                in_progress_list.append(a)
            elif st == "failed":
                failed_list.append(a)

        same_term_conflict = any(len(sts) > 1 for sts in by_term.values())
        passed_and_in_progress = bool(passed_list and in_progress_list)
        term_order_unknown = False
        passed_then_later_failed = False
        for p in passed_list:
            for f in failed_list:
                cmp_res = _compare_terms(f["term"], p["term"])
                if cmp_res is None:
                    term_order_unknown = True
                elif cmp_res >= 0:
                    passed_then_later_failed = True
        if same_term_conflict or passed_and_in_progress or passed_then_later_failed or term_order_unknown:
            conflict_aids = [a["id"] for a in course_attempts if a["status"] != "withdrawn"]
            reason = (
                f"课程「{cid}」的修读学期格式不可直接比较先后，已转人工核对。"
                if term_order_unknown and not (same_term_conflict or passed_and_in_progress or passed_then_later_failed)
                else f"课程「{cid}」存在相互矛盾的修读状态证据，已转人工核对。"
            )
            add_pending(
                "evidence_conflict",
                groups_for_course,
                conflict_aids,
                reason,
            )
            pending_group_ids.update(groups_for_course)
            continue

        active_list = passed_list + in_progress_list
        if not active_list:
            continue

        # 4b. Check credit mismatch between attempt and plan.courses.
        plan_credits = course_credits = courses[cid]["credits"]
        mismatched = [
            a["id"] for a in active_list if a["credits"] is not None and a["credits"] != plan_credits
        ]
        if mismatched:
            add_pending(
                "credit_mismatch",
                groups_for_course,
                mismatched,
                f"课程「{cid}」修读学分与培养方案定义（{_format_decimal(course_credits)}）不一致，请人工核对。",
            )
            pending_group_ids.update(groups_for_course)
            continue

        # 4c. Determine target group unambiguously or emit cross_group_ambiguity.
        explicit_gids = {a["group_id"] for a in active_list if a["group_id"] is not None}
        if len(explicit_gids) > 1:
            target_groups = sorted(set(groups_for_course) | explicit_gids)
            add_pending(
                "cross_group_ambiguity",
                target_groups,
                [a["id"] for a in active_list],
                f"课程「{cid}」多条修读记录指向了不同课程组，请人工确认唯一归属组。",
            )
            pending_group_ids.update(target_groups)
            continue

        if len(explicit_gids) == 1 and all(a["group_id"] is not None for a in active_list):
            target_gid = next(iter(explicit_gids))
        elif len(groups_for_course) == 1:
            target_gid = groups_for_course[0]
        else:
            add_pending(
                "cross_group_ambiguity",
                groups_for_course,
                [a["id"] for a in active_list],
                f"课程「{cid}」同时属于多个课程组，未指定唯一归属前不得重复计入或按顺序分配。",
            )
            pending_group_ids.update(groups_for_course)
            continue

        # 4d. Deduplicate retakes / repeated passes: pick canonical chronological (term, id) attempt ID.
        if passed_list:
            canonical = min(passed_list, key=_term_sort_key)
            group_passed[target_gid].append((cid, canonical["id"]))
        elif in_progress_list:
            canonical = min(in_progress_list, key=_term_sort_key)
            group_in_progress[target_gid].append((cid, canonical["id"]))

    # Courses already passed/in-progress (anywhere in plan, including substitutions/conflicts) cannot be re-suggested.
    global_unavailable_cids: set[str] = {
        a["course_id"]
        for a in attempts
        if a["course_id"] is not None and a["status"] in {"passed", "in_progress"}
    }
    for pairs in group_passed.values():
        global_unavailable_cids.update(cid for cid, _ in pairs)
    for pairs in group_in_progress.values():
        global_unavailable_cids.update(cid for cid, _ in pairs)

    # 5. Summarize each group in original plan.groups order & build gap draft suggestions.
    group_results: list[dict[str, Any]] = []
    suggestions: list[dict[str, Any]] = []

    for g in groups:
        gid = g["id"]
        kind = g["kind"]
        passed_pairs = group_passed.get(gid, [])
        in_prog_pairs = group_in_progress.get(gid, [])
        passed_cids = {cid for cid, _ in passed_pairs}
        in_prog_cids = {cid for cid, _ in in_prog_pairs}
        counted_aids = sorted(aid for _, aid in passed_pairs)
        in_prog_aids = sorted(aid for _, aid in in_prog_pairs)

        missing_courses: int | None = None
        missing_credits: str | None = None

        if gid in pending_group_ids:
            state = "pending"
        elif kind == "all":
            total_req = len(g["course_ids"])
            missing_courses = max(0, total_req - len(passed_cids))
            if missing_courses == 0:
                state = "met"
            elif len(passed_cids) + len(in_prog_cids) >= total_req:
                state = "in_progress"
            else:
                state = "gap"
        elif kind == "choose":
            min_req = int(g["min_courses"])
            missing_courses = max(0, min_req - len(passed_cids))
            if missing_courses == 0:
                state = "met"
            elif len(passed_cids) + len(in_prog_cids) >= min_req:
                state = "in_progress"
            else:
                state = "gap"
        elif kind == "credits":
            min_cr: Decimal = g["min_credits"]
            passed_cr = sum((courses[cid]["credits"] for cid in passed_cids), Decimal("0"))
            in_prog_cr = sum((courses[cid]["credits"] for cid in in_prog_cids), Decimal("0"))
            deficit = max(Decimal("0"), min_cr - passed_cr)
            missing_credits = _format_decimal(deficit)
            if deficit == Decimal("0"):
                state = "met"
            elif passed_cr + in_prog_cr >= min_cr:
                state = "in_progress"
            else:
                state = "gap"
        else:
            state = "pending"

        group_results.append(
            {
                "id": gid,
                "state": state,
                "counted": counted_aids,
                "in_progress": in_prog_aids,
                "missing_courses": missing_courses,
                "missing_credits": missing_credits,
            }
        )

        if state == "gap":
            remaining = sorted(
                cid
                for cid in g["course_ids"]
                if cid not in passed_cids
                and cid not in in_prog_cids
                and cid not in global_unavailable_cids
            )
            limit = 5 if kind == "all" else 3
            if remaining:
                for cid in remaining[:limit]:
                    suggestions.append(
                        {
                            "group_id": gid,
                            "kind": "check_offering",
                            "course_id": cid,
                            "title": f"查询《{courses[cid]['title']}》下学期开课安排",
                        }
                    )
            else:
                suggestions.append(
                    {
                        "group_id": gid,
                        "kind": "verify_plan",
                        "course_id": None,
                        "title": f"核对「{g['label']}」可选课程清单与学分要求",
                    }
                )

    pending_sorted = [
        pending_map[key] for key in sorted(pending_map.keys(), key=lambda k: (k[0], k[1], k[2]))
    ]

    return {
        "schema_version": SUPPORTED_SCHEMA_VERSION,
        "plan_id": plan["id"],
        "plan_version": plan["version"],
        "groups": group_results,
        "pending": pending_sorted,
        "suggestions": suggestions,
    }
