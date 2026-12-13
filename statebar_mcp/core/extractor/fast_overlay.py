"""Fast Overlay extractor.

Rule-based, synchronous, deliberately SMALL (派单总纲 §8): only a handful of
high-confidence immediate states so the current turn never makes low-level
state mistakes (e.g. nagging about sleep right after "我刚睡醒").

Design:
- rules run in a fixed priority order;
- when a rule fires it MASKS its matched span, so later rules test the
  remaining text ("好多了，吃了点药" → resolve + medication both fire,
  while "睡醒了" is claimed by the awake rule before the sleep rule can
  match the embedded "睡了").
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from ..models import (
    Certainty,
    Observation,
    ObservationType,
    Source,
    TimeExpr,
)
from .activity_emotion_guard import (
    extract_self_activities,
    extract_self_emotion_resolutions,
    extract_self_emotions,
)
from .symptom_guard import (
    BODY_ALT as _BODY_ALT,
    SYMPTOM_LEXICON,
    extract_self_symptoms,
    is_question_clause,
    is_reported_or_joke_clause,
    strip_quoted_spans,
)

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

_AWAKE_PATTERNS = [
    # Longer / existing phrases (may appear mid-sentence without a leading punct).
    re.compile(r"刚睡醒|刚醒(?:了|过来)?|睡醒了|刚起床|一觉醒来|睡了个好觉刚醒"),
    # Short marks used in the statebar UI and casual chat: 醒了 / 我醒了.
    # _SLEEP_WAKE_WORDS used to list 醒了 but was never applied, so a lone
    # 「醒了」 produced no sleep observation and only presence/interaction.
    re.compile(
        rf"(?:{_LEFT}|(?<![说讲问没不])(?=我))(?:我)?(?:已经|都)?(?:醒了|醒过来){_RIGHT}"
    ),
]

_SLEEP_PATTERNS = [
    # Fast Overlay is a high-confidence path: only admit an explicit,
    # sentence-level current self sleep transition.  Do not fire on mentions
    # such as "睡眠记录", "为什么系统显示我睡了", "我没说我睡了",
    # quotations, or historical duration reports.
    re.compile(
        rf"{_LEFT}(?:我)?(?:准备|要|去)入?睡(?:觉)?了?"  # 入睡 too: 准备入睡了
        rf"{_RIGHT}"
    ),
    re.compile(
        rf"{_LEFT}(?:我)?(?:已经)?入?睡(?:觉)?了"
        rf"{_RIGHT}"
    ),
]

_CANCEL_PATTERNS = [
    re.compile(r"算了[，,。\s]*不去了|不去了|取消了|不写了|不游了|不练了|不看了|改天再(?:说|约)"),
]

_RESOLVE_WITH_BODY = re.compile(
    rf"({_BODY_ALT})(?:现在|已经|也)?(?:有点)?(?:不疼了|不痛了|没疼了|没痛了|不再疼了|不再痛了|好了|好多了|不难受了|没事了)"
)
_RESOLVE_GENERIC_RESOLVED = re.compile(
    r"(?:现在|已经|也)?(?:不疼了|不痛了|没疼了|没痛了|不再疼了|不再痛了|不难受了|没事了|完全好了|已经好了|都好了)"
)
_RESOLVE_GENERIC_IMPROVING = re.compile(
    r"好多了|好很多了|舒服多了|缓解多了|轻多了|没那么疼了|没那么痛了"
)

_MEDICATION = re.compile(r"吃(?:了点?|过|完)?药(?:了)?|刚(?:才)?吃药|服药了|刚吃完药")

_CONFIRM_PLAN = re.compile(r"确认|说好了|就这么定|一定去|肯定去")


def _mask(text: str, span: tuple[int, int]) -> str:
    start, end = span
    return text[:start] + " " * (end - start) + text[end:]


def _find_symptom(body: str) -> tuple[str, str]:
    for part, key, value in SYMPTOM_LEXICON:
        if body.startswith(part):
            return key, value
    return "symptom", "discomfort"


class FastOverlayExtractor:
    """Extract high-confidence immediate states from a single user message."""

    name = "fast_overlay"

    def extract(
        self,
        subject_id: str,
        event_id: str,
        text: str,
        source: Source,
        observed_at,
    ) -> List[Observation]:
        if not text or not text.strip():
            return []
        remaining = text
        found: List[Observation] = []

        def add(
            obs_type: str,
            category: str,
            key: str,
            value: str,
            time_expr: str = TimeExpr.NOW,
            certainty: str = Certainty.CONFIRMED,
            details: Optional[Dict[str, Any]] = None,
        ) -> None:
            found.append(
                Observation(
                    subject_id=subject_id,
                    event_id=event_id,
                    type=obs_type,
                    category=category,
                    key=key,
                    value=value,
                    certainty=certainty,
                    time_expression=time_expr,
                    source=source,
                    observed_at=observed_at,
                    confidence=1.0,
                    raw_payload=text,
                    details=dict(details) if details else {},
                )
            )

        # 1. awake (must win over the embedded "睡了" in "睡醒了")
        for pat in _AWAKE_PATTERNS:
            m = pat.search(remaining)
            if m:
                add(ObservationType.AWAKE, "sleep", "awake", "awake")
                remaining = _mask(remaining, m.span())
                break

        # 2. sleep preparing / sleeping
        if _SLEEP_PATTERNS[0].search(remaining):
            m = _SLEEP_PATTERNS[0].search(remaining)
            add(ObservationType.SLEEP, "sleep", "sleeping", "preparing_sleep")
            remaining = _mask(remaining, m.span())
        elif _SLEEP_PATTERNS[1].search(remaining):
            m = _SLEEP_PATTERNS[1].search(remaining)
            add(ObservationType.SLEEP, "sleep", "sleeping", "sleeping")
            remaining = _mask(remaining, m.span())

        # 3. cancel(plan)
        for pat in _CANCEL_PATTERNS:
            m = pat.search(remaining)
            if m:
                add(ObservationType.CANCEL, "planning", "", "cancel")
                remaining = _mask(remaining, m.span())
                break

        # 4. symptom resolved with explicit body part (ignore quoted/question/reported text)
        symptom_text = strip_quoted_spans(remaining)
        resolve_clauses = [
            c.strip()
            for c in re.split(r"(?<=[?？])|[，,。！!；;\n\r]+", symptom_text)
            if c and c.strip()
            and not is_question_clause(c.strip())
            and not is_reported_or_joke_clause(c.strip())
        ]
        resolve_surface = "，".join(resolve_clauses)
        resolved_keys = set()
        while True:
            m = _RESOLVE_WITH_BODY.search(resolve_surface)
            if not m:
                break
            key, value = _find_symptom(m.group(1))
            if key not in resolved_keys:
                resolved_keys.add(key)
                add(ObservationType.RESOLVE, "health", key, "resolved")
            resolve_surface = _mask(resolve_surface, m.span())

        # 5. symptom active with explicit body part (strict first-person current self-report gate)
        for key, _value in extract_self_symptoms(remaining):
            if key in resolved_keys:
                continue
            add(ObservationType.SYMPTOM, "health", key, "active")

        # 6. emotion resolution / improvement (before generic symptom resolve so
        #    "心情好多了" resolves emotion rather than an unrelated physical symptom)
        emotion_resolutions = extract_self_emotion_resolutions(remaining)
        for emo_key, emo_val in emotion_resolutions:
            add(ObservationType.RESOLVE, "emotion", emo_key, emo_val)
        if emotion_resolutions:
            resolve_surface = re.sub(
                r"(?:心情|情绪)(?:好多了|好些了|好点了|平复了|稳住了)",
                " ",
                resolve_surface,
            )

        # 7. generic symptom resolution / improvement (no body part; reconciler
        #    targets the most recent active symptom — R7/R8)
        m = _RESOLVE_GENERIC_RESOLVED.search(resolve_surface)
        if m:
            add(ObservationType.RESOLVE, "health", "", "resolved")
            resolve_surface = _mask(resolve_surface, m.span())
        else:
            m = _RESOLVE_GENERIC_IMPROVING.search(resolve_surface)
            if m:
                add(ObservationType.RESOLVE, "health", "", "improving")
                resolve_surface = _mask(resolve_surface, m.span())

        # 8. medication taken
        m = _MEDICATION.search(remaining)
        if m:
            add(
                ObservationType.ACTIVITY,
                "health",
                "medication",
                "taken",
                time_expr=TimeExpr.TODAY,
            )
            remaining = _mask(remaining, m.span())

        # 9. explicit first-person ongoing / just-completed activity
        for act_key, act_val, act_details in extract_self_activities(remaining):
            add(
                ObservationType.ACTIVITY,
                "activity",
                act_key,
                act_val,
                time_expr=TimeExpr.NOW,
                details=act_details,
            )

        # 10. explicit first-person current emotion
        for emo_key, emo_val, emo_details in extract_self_emotions(remaining):
            add(
                ObservationType.EMOTION,
                "emotion",
                emo_key,
                emo_val,
                time_expr=TimeExpr.NOW,
                details=emo_details,
            )

        # index observations in rule order (0, 1, 2, ...)
        for i, obs in enumerate(found):
            obs.observation_index = i
        return found
