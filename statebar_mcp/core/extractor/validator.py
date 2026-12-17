"""Deterministic validation for Persistent (LLM) extractor output.

The LLM proposes, the validator disposes. Rules enforced here (派单总纲 §8/§11):

- ``type`` / ``certainty`` must come from the frozen enums;
- ``source`` is ALWAYS taken from the observe request — the LLM can never
  forge provenance (this keeps S1 enforceable);
- ``key`` is normalized to a canonical slug;
- ``confidence`` is clamped to [0, 1];
- assistant-question sourced events can never yield canonical-state
  observations through the persistent path (S1 belt, reconciler is the
  suspenders).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple

from ..models import (
    Certainty,
    Observation,
    ObservationType,
    Source,
    SourceType,
    TimeExpr,
)
from . import activity_emotion_guard, symptom_guard

_SLUG_RE = re.compile(r"[^a-z0-9_]+")

# Chinese → canonical English keys (kept small on purpose; the LLM prompt
# already instructs English keys — this map is the safety net).
_KNOWN_KEYS = {
    "书法": "calligraphy",
    "写字": "calligraphy",
    "游泳": "swimming",
    "跑步": "running",
    "健身": "gym",
    "锻炼": "exercise",
    "吃饭": "meal",
    "午饭": "lunch",
    "晚饭": "dinner",
    "做饭": "cooking",
    "吃药": "medication",
    "胃": "stomach_pain",
    "胃疼": "stomach_pain",
    "头疼": "headache",
    "头痛": "headache",
    "偏头痛": "migraine",
    "偏头疼": "migraine",
    "腿疼": "leg_pain",
    "腿痛": "leg_pain",
    "膝盖疼": "knee_pain",
    "膝盖痛": "knee_pain",
    "腰疼": "back_pain",
    "腰痛": "back_pain",
    "嗓子疼": "sore_throat",
    "喉咙疼": "sore_throat",
    "牙疼": "toothache",
    "脖子疼": "neck_pain",
    "肩膀疼": "shoulder_pain",
    "胸口疼": "chest_pain",
    "发烧": "fever",
    "感冒": "cold",
    "流鼻涕": "runny_nose",
    "鼻塞": "nasal_congestion",
    "打喷嚏": "sneezing",
    "发痒": "itch",
    "刺挠": "itch",
    "胀气": "bloating",
    "便秘": "constipation",
    "反酸": "acid_reflux",
    "咳嗽": "cough",
    "头晕": "dizziness",
    "恶心": "nausea",
    "拉肚子": "diarrhea",
    "腹泻": "diarrhea",
    "过敏": "allergy",
    "宿醉": "hangover",
    "失眠": "insomnia",
    "睡觉": "sleep",
    "睡觉了": "sleep",
    "游泳了": "swimming",
    "工作": "work",
    "加班": "overtime_work",
    "开会": "meeting",
    "开车": "driving",
    "通勤": "commuting",
    "出差": "business_trip",
    "旅行": "travel",
    "看书": "reading",
    "学习": "studying",
    "写代码": "coding",
    "带娃": "parenting",
    "陪娃": "parenting",
    "购物": "shopping",
    "逛街": "shopping",
    "看电影": "watching",
    "看剧": "watching",
    "休息": "resting",
    "家务": "housework",
    # emotions
    "焦虑": "anxious",
    "紧张": "anxious",
    "压力大": "stressed",
    "压力": "stressed",
    "烦躁": "frustrated",
    "烦": "frustrated",
    "郁闷": "frustrated",
    "生气": "angry",
    "愤怒": "angry",
    "难过": "sad",
    "伤心": "sad",
    "低落": "sad",
    "委屈": "sad",
    "崩溃": "overwhelmed",
    "孤单": "lonely",
    "累": "tired",
    "疲惫": "tired",
    "困": "tired",
    "无聊": "bored",
    "开心": "happy",
    "高兴": "happy",
    "兴奋": "excited",
    "激动": "excited",
    "平静": "calm",
    "放松": "calm",
    "安心": "calm",
    "轻松": "relieved",
    "释怀": "relieved",
}

_VALID_TYPES = ObservationType.ALL
_VALID_CERTAINTIES = Certainty.ALL
_VALID_TIME = TimeExpr.ALL

# Current sleep/wake state is high-impact and easy to corrupt through keyword
# mention.  Admission therefore requires lexical evidence in the authoritative
# user message, not merely a model-proposed ontology key/value.
def _boundary_class(chars: str) -> str:
    """Build a safe character class from a literal set of boundary glyphs."""
    out = []
    for ch in chars:
        if ch in r"\]^-":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "[" + "".join(out) + "]"


# Quotes and colons included so UI marks like 「醒了」 / "睡了" still count,
# while embedded words like 提醒了 / 醒目 / 睡眠记录 do not.
_BOUND = _boundary_class(
    "，,。！？!?、；;：: \t\n\r" + '"' + "“”「」『』（）()【】[]"
)
_LEFT = rf"(?:^|{_BOUND})"
_RIGHT = rf"(?=$|{_BOUND})"

_SLEEP_ASSERTION_PATTERNS = [
    re.compile(
        rf"{_LEFT}(?:我)?(?:准备|要|去)入?睡(?:觉)?了?"  # 入睡 too: 准备入睡了
        rf"{_RIGHT}"
    ),
    re.compile(
        rf"{_LEFT}(?:我)?(?:已经)?入?睡(?:觉)?了"
        rf"{_RIGHT}"
    ),
]
_AWAKE_ASSERTION_PATTERNS = [
    re.compile(
        rf"{_LEFT}(?:我)?(?:刚睡醒|刚醒(?:了|过来)?|睡醒了|刚起床|一觉醒来)"
        rf"{_RIGHT}"
    ),
    re.compile(
        # an explicit 我 needs no left boundary: 老婆我醒了 / 宝宝我醒了
        rf"(?:{_LEFT}|(?<![说讲问没不])(?=我))(?:我)?(?:已经|都)?(?:醒了|醒过来)"
        rf"{_RIGHT}"
    ),
    re.compile(
        rf"{_LEFT}(?:我)?(?:现在)?醒着"
        rf"{_RIGHT}"
    ),
]


def _has_any(patterns, text: str) -> bool:
    return any(p.search(text) for p in patterns)


def _semantic_admission_check(
    obs_type: str,
    category: str,
    key: str,
    value: str,
    source_text: str,
    *,
    is_self: bool = True,
) -> Optional[Dict[str, str]]:
    """Conservative truth gate for high-impact sleep/wake and health symptoms.

    Returns ``None`` when admitted, or ``{code, field, reason}`` when rejected.
    """
    sleep_domain = (
        category == "sleep"
        or obs_type in (ObservationType.SLEEP, ObservationType.AWAKE)
        or key in ("sleep", "sleeping", "awake")
    )
    if sleep_domain:
        if not source_text:
            return {
                "code": "sleep_assertion_required",
                "field": "text",
                "reason": "sleep/awake state requires an explicit current-state assertion in the user's words",
            }

        wants_awake = obs_type == ObservationType.AWAKE or key == "awake"
        wants_sleep = obs_type == ObservationType.SLEEP or key in ("sleep", "sleeping")

        if wants_awake:
            if _has_any(_AWAKE_ASSERTION_PATTERNS, source_text):
                return None
            return {
                "code": "sleep_assertion_required",
                "field": "type",
                "reason": "awake state requires an explicit current wake assertion in the user's words",
            }
        if wants_sleep:
            if _has_any(_SLEEP_ASSERTION_PATTERNS, source_text):
                return None
            return {
                "code": "sleep_assertion_required",
                "field": "type",
                "reason": "sleep state requires an explicit current sleep assertion in the user's words",
            }

        # Unknown sleep-domain state shapes are observation-only noise, not
        # canonical evidence.
        return {
            "code": "sleep_assertion_required",
            "field": "key",
            "reason": f"unsupported sleep-domain observation {key!r}",
        }

    health_symptom = (
        obs_type == ObservationType.SYMPTOM
        or (
            category == "health"
            and key != "medication"
            and obs_type != ObservationType.RESOLVE
            and value not in ("improving", "resolved")
        )
    )
    if health_symptom:
        if symptom_guard.validate_symptom_admission(
            source_text, key=key, is_self=is_self
        ):
            return None
        return {
            "code": "symptom_guard_rejected",
            "field": "key",
            "reason": f"symptom {key or obs_type!r} is not supported as an active assertion in the user's words",
        }

    if obs_type == ObservationType.RESOLVE and category == "health":
        if symptom_guard.is_valid_resolve_text(source_text):
            return None
        return {
            "code": "resolve_guard_rejected",
            "field": "type",
            "reason": "symptom resolve statement is not valid declarative text",
        }

    if obs_type == ObservationType.EMOTION or category in ("emotion", "mood"):
        is_resolve = obs_type == ObservationType.RESOLVE or value in ("improving", "resolved")
        if activity_emotion_guard.validate_emotion_admission(
            source_text, key=key, value=value, is_resolve=is_resolve
        ):
            return None
        return {
            "code": "emotion_guard_rejected",
            "field": "key",
            "reason": f"emotion {key or obs_type!r} is not supported as an active self-reported emotion in the user's words",
        }

    if obs_type == ObservationType.ACTIVITY and category == "activity":
        if activity_emotion_guard.validate_activity_admission(
            source_text, category=category, key=key, value=value
        ):
            return None
        return {
            "code": "activity_guard_rejected",
            "field": "key",
            "reason": f"activity {key or obs_type!r} is not supported as an active assertion in the user's words",
        }

    if obs_type == ObservationType.RESOLVE and category == "activity":
        if symptom_guard.is_valid_resolve_text(source_text):
            return None
        return {
            "code": "resolve_guard_rejected",
            "field": "type",
            "reason": "activity resolve statement is not valid declarative text",
        }

    return None


def _semantic_admission_ok(
    obs_type: str,
    category: str,
    key: str,
    value: str,
    source_text: str,
    *,
    is_self: bool = True,
) -> bool:
    """Backwards-compatible boolean wrapper around ``_semantic_admission_check``."""
    return (
        _semantic_admission_check(
            obs_type, category, key, value, source_text, is_self=is_self
        )
        is None
    )


def normalize_key(raw: Any, fallback_type: str, text: str) -> str:
    raw = str(raw or "").strip()
    if not raw:
        return ""
    if raw in _KNOWN_KEYS:
        return _KNOWN_KEYS[raw]
    slug = _SLUG_RE.sub("_", raw.lower()).strip("_")
    if slug and slug[0].isdigit():
        slug = "k_" + slug
    if not re.fullmatch(r"[a-z][a-z0-9_]*", slug or ""):
        # Non-ASCII or garbage: derive a stable slug from the raw text.
        digest = hashlib.md5(raw.encode("utf-8", errors="replace")).hexdigest()[:8]
        base = _SLUG_RE.sub("_", fallback_type or "state").strip("_") or "state"
        slug = f"{base}_{digest}"
    return slug


def validate_observation_detailed(
    raw: Dict[str, Any],
    subject_id: str,
    event_id: str,
    source: Source,
    observed_at,
    index: int,
    source_text: str = "",
    *,
    is_self: bool = True,
) -> Tuple[Optional[Observation], Optional[Dict[str, str]]]:
    """Validate one observation dict, returning ``(Observation, None)`` or ``(None, rejection)``."""
    if not isinstance(raw, dict):
        return None, {
            "code": "invalid_item",
            "field": "",
            "reason": "observation must be an object",
        }

    obs_type = str(raw.get("type", "")).strip().lower()
    if obs_type not in _VALID_TYPES:
        return None, {
            "code": "invalid_type",
            "field": "type",
            "reason": f"invalid observation type {obs_type!r}",
        }

    certainty_raw = raw.get("certainty")
    if certainty_raw is None:
        return None, {
            "code": "invalid_certainty",
            "field": "certainty",
            "reason": "certainty is required",
        }
    certainty = str(certainty_raw).strip().lower()
    if certainty not in _VALID_CERTAINTIES:
        return None, {
            "code": "invalid_certainty",
            "field": "certainty",
            "reason": f"invalid certainty {certainty!r}",
        }

    time_expr = str(raw.get("time_expression", TimeExpr.UNSPECIFIED)).strip().lower()
    if time_expr not in _VALID_TIME:
        time_expr = TimeExpr.UNSPECIFIED

    # Never trust model-supplied raw_payload as evidence.  The caller owns the
    # authoritative user message; model text is only a fallback for direct
    # validator callers/tests that do not provide source_text.
    text = str(source_text or raw.get("raw_payload", "") or "")
    key = normalize_key(raw.get("key"), obs_type, text)
    category = str(raw.get("category", "") or "").strip().lower()
    value = str(raw.get("value", "") or "").strip()

    # Canonicalize emotion/mood and typed state observations.
    if category == "mood":
        category = "emotion"
    if obs_type == ObservationType.EMOTION and not category:
        category = "emotion"
    if obs_type == ObservationType.STATE and category == "emotion":
        obs_type = ObservationType.EMOTION
    elif obs_type == ObservationType.STATE and category == "activity":
        obs_type = ObservationType.ACTIVITY
    if obs_type == ObservationType.ACTIVITY and not category:
        category = "activity"

    rejection = _semantic_admission_check(
        obs_type, category, key, value, text, is_self=is_self
    )
    if rejection is not None:
        return None, rejection

    details: Dict[str, Any] = {}
    if obs_type == ObservationType.EMOTION and value not in ("improving", "resolved"):
        details = activity_emotion_guard.build_emotion_details(raw, text, key)
        if not value or value.lower() in ("active", "present"):
            value = details["intensity"]
    elif obs_type == ObservationType.ACTIVITY and category == "activity":
        details = activity_emotion_guard.build_activity_details(raw, text, value)
        if not value:
            value = details["phase"]
    elif isinstance(raw.get("details"), dict):
        details = {
            str(k)[:40]: v
            for k, v in raw["details"].items()
            if isinstance(v, (str, int, float, bool))
        }

    try:
        confidence = float(raw.get("confidence", 1.0))
    except (TypeError, ValueError):
        confidence = 1.0
    confidence = max(0.0, min(1.0, confidence))

    return (
        Observation(
            subject_id=subject_id,
            event_id=event_id,
            observation_index=index,
            type=obs_type,
            category=category,
            key=key,
            value=value,
            certainty=certainty,
            time_expression=time_expr,
            source=source,  # provenance is caller-owned, never LLM-owned
            observed_at=observed_at,
            confidence=confidence,
            raw_payload=text,
            details=details,
        ),
        None,
    )


def validate_observation(
    raw: Dict[str, Any],
    subject_id: str,
    event_id: str,
    source: Source,
    observed_at,
    index: int,
    source_text: str = "",
    *,
    is_self: bool = True,
) -> Optional[Observation]:
    obs, _ = validate_observation_detailed(
        raw,
        subject_id,
        event_id,
        source,
        observed_at,
        index,
        source_text=source_text,
        is_self=is_self,
    )
    return obs


def validate_observations_detailed(
    payload: Any,
    subject_id: str,
    event_id: str,
    source: Source,
    observed_at,
    start_index: int = 0,
    source_text: str = "",
    *,
    is_self: bool = True,
) -> Tuple[List[Observation], List[Tuple[int, Any, Dict[str, str]]]]:
    """Validate a payload into ``(accepted_observations, [(pos, raw_item, rejection), ...])``."""
    if not isinstance(payload, list):
        return [], []
    out: List[Observation] = []
    rejected: List[Tuple[int, Any, Dict[str, str]]] = []
    for i, item in enumerate(payload):
        obs, err = validate_observation_detailed(
            item,
            subject_id,
            event_id,
            source,
            observed_at,
            start_index + i,
            source_text=source_text,
            is_self=is_self,
        )
        if obs is not None:
            out.append(obs)
        elif err is not None:
            rejected.append((i, item, err))
    return out, rejected


def validate_observations(
    payload: Any,
    subject_id: str,
    event_id: str,
    source: Source,
    observed_at,
    start_index: int = 0,
    source_text: str = "",
    *,
    is_self: bool = True,
) -> List[Observation]:
    """Validate an LLM payload (list of dicts) into Observations."""
    out, _ = validate_observations_detailed(
        payload,
        subject_id,
        event_id,
        source,
        observed_at,
        start_index=start_index,
        source_text=source_text,
        is_self=is_self,
    )
    return out


EXTRACTOR_SYSTEM_PROMPT = """You are the User State extractor for an AI agent's short-term state layer.
Given ONE user message, output ONLY a JSON array of state observations. No prose.

Schema per observation:
{
  "type": "plan | activity | emotion | symptom | sleep | awake | cancel | resolve | state",
  "category": "planning | health | activity | emotion | sleep | ...",
  "key": "stable lowercase english slug, e.g. calligraphy / coding / meeting / anxious / tired / stomach_pain",
  "value": "short value, e.g. 'in_progress' / 'completed' for activity, 'mild' / 'moderate' / 'high' for emotion, 'improving' / 'resolved'",
  "certainty": "confirmed | planned | tentative | estimated | inferred",
  "time_expression": "morning | afternoon | evening | tonight | now | today | tomorrow | unspecified",
  "confidence": 0.0-1.0,
  "details": {"phase": "in_progress|completed", "detail": "optional", "intensity": "mild|moderate|high", "trigger": "optional"},
  "raw_payload": "the original sentence"
}

Rules (hard):
1. Only facts the USER stated. If the user merely answers a question without
   confirming the assistant's guess, do NOT create a state for that guess.
2. Distinguish plan vs idea strictly:
   "下午去写书法"    -> type plan, certainty planned
   "下午可能去写书法" -> type plan, certainty tentative
   "下午三点去写书法" -> type plan, certainty planned, value "3pm calligraphy"
3. "算了，不去了" -> type cancel.
   Ongoing activity: "我在开会" -> type activity, category activity, key meeting, value in_progress.
   Completed activity: "今天去游泳了" / "开完会了" -> type activity, category activity, key swimming/meeting, value completed.
4. "胃有点疼" -> type symptom, key stomach_pain, value active.
   "好多了" -> type resolve, key stomach_pain, value improving (only if a symptom exists;
   otherwise omit). "不疼了" -> value resolved.
5. Emotions: ONLY emit when the user explicitly expresses their own current mood/feeling.
   "有点焦虑，担心明天汇报" -> type emotion, category emotion, key anxious, value mild, details {"intensity":"mild","trigger":"担心明天汇报"}.
   "心情好多了" -> type resolve, category emotion, value improving.
   "不烦了" -> type resolve, category emotion, key frustrated, value resolved.
   Never emit emotion from meta-talk ("记录心情和睡眠的 App"), quotes, jokes, questions, or third-person mentions.
6. "我刚睡醒" -> type awake, key awake. "我要睡了" -> type sleep, key sleeping, value preparing_sleep.
7. Every observation must carry the original sentence in raw_payload.
8. If nothing state-worthy, output [].
9. Mention is NOT assertion. A state word used as a topic, field name, quoted
   text, correction, negation, historical record, app feature, or question is
   not evidence that the state is currently true.
10. For sleep/awake, emit an observation only when the user explicitly states
    their own current transition/state (e.g. "我要睡了", "我刚睡醒"). Never infer
    current sleep from "睡眠记录", "为什么还有 sleeping", "我没说我睡了",
    "昨天睡了三个小时", or quoted/reported speech.
11. For health symptoms, emit confirmed active symptom ONLY when the user
    explicitly self-reports their own current discomfort (e.g. "我今天头疼得厉害",
    "胃有点疼"). Never emit from quoted lines, forwarded jokes/group chats
    ("问我膝盖痛不痛"), pure questions ("我现在膝盖疼吗？"), negations, or
    third-person mentions.

Examples:
Input: "下午可能去写书法"
Output: [{"type":"plan","category":"planning","key":"calligraphy","value":"go practice calligraphy","certainty":"tentative","time_expression":"afternoon","confidence":0.9,"raw_payload":"下午可能去写书法"}]

Input: "今天去游泳了，好累"
Output: [{"type":"activity","category":"activity","key":"swimming","value":"completed","certainty":"confirmed","time_expression":"today","confidence":1.0,"raw_payload":"今天去游泳了"}]

Input: "晚点去写书法，吃完饭以后"
Output: [{"type":"plan","category":"planning","key":"calligraphy","value":"rescheduled after dinner","certainty":"planned","time_expression":"tonight","confidence":0.9,"raw_payload":"晚点去写书法，吃完饭以后"}]


Input: "我做过一个记录心情和睡眠的 App"
Output: []

Input: "我状态里为什么还有 sleeping"
Output: []

Input: "我没说我睡了"
Output: []

Input: "昨天只睡了三个小时"
Output: []
"""


def build_user_prompt(text: str) -> str:
    return f"User message: {text}\n\nOutput JSON array only:"
