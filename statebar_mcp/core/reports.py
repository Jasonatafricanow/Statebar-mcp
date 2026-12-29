"""Doses taken and workouts done, as the user reported them (O40).

Like sleep, these are the user's real state: the host's model writes them in the <state> block, statebar
checks them against the user's own words, keeps them, and hands them one way to the health plugin
(nutrition-tracker), which computes "when can the next dose be taken" and the week's exercise.

  {"type":"dose","who"?,"medication":"美林","taken_at"?:"2026-11-20T08:00:00+08:00","amount"?:"5ml"}
  {"type":"workout","who"?,"activity":"游泳","duration_min"?:40,"date"?:"2026-11-19"}

Checks (the model must not put words in the user's mouth):
- the medicine / activity name appears in the user's message literally or via known synonym/alias
  normalization (e.g. 美林 <-> 布洛芬, 撸铁 <-> 力量训练);
- a dose time is either the message time (said as just now) or a clock time the user said;
- a workout length is a duration the user said (minutes or hours);
- a workout day is the message day, yesterday when the user said 昨天, or an explicitly stated date;
- when the caller attaches a verified screenshot, explicit numeric values from the screenshot are
  allowed (and cross-checked against caller-provided OCR text if present).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, Optional, Tuple

from .models import statebar_tz
from .sleep_episodes import (
    SCREENSHOT,
    _NUM,
    _clock_stated,
    _num,
    duration_mentions,
    item_claims_screenshot,
)
from .synonyms import match_medication, match_workout

KINDS = ("dose", "workout")
_MINUTES_RE = re.compile(rf"(?<![点:：])({_NUM}|[0-9]{{1,3}})\s*(?:分钟|min\b|分\b)", re.IGNORECASE)
_MAX_DOSE_AGE = timedelta(hours=36)
_MAX_SCREENSHOT_WORKOUT_AGE = timedelta(days=7)
_YMD_RE = re.compile(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b")
_MD_CN_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?")
_MD_SEP_RE = re.compile(r"(?<![\d\-/.])(\d{1,2})[-/](\d{1,2})(?![\d\-/.])")


def minute_mentions(text: str) -> set:
    out = {m for m in duration_mentions(text) if 0 < m <= 600}
    for m in _MINUTES_RE.finditer(text or ""):
        n = _num(m.group(1)) if not m.group(1).isdigit() else int(m.group(1))
        if n and 0 < n <= 600:
            out.add(n)
    return out


def date_mentioned(day: date, text: str) -> bool:
    """True when ``text`` explicitly names ``day`` (YYYY-MM-DD, M月D日, MM-DD, MM/DD)."""
    src = text or ""
    for m in _YMD_RE.finditer(src):
        if int(m.group(1)) == day.year and int(m.group(2)) == day.month and int(m.group(3)) == day.day:
            return True
    for m in _MD_CN_RE.finditer(src):
        if int(m.group(1)) == day.month and int(m.group(2)) == day.day:
            return True
    for m in _MD_SEP_RE.finditer(src):
        if int(m.group(1)) == day.month and int(m.group(2)) == day.day:
            return True
    return False


def _said(name: str, text: str) -> bool:
    n = re.sub(r"\s+", "", name or "")
    return bool(n) and n in re.sub(r"\s+", "", text or "")


def _rej(code: str, field: str, reason: str) -> Tuple[None, Dict[str, str]]:
    return None, {"code": code, "field": field, "reason": reason}


@dataclass
class Report:
    subject_id: str
    kind: str
    event_id: str
    index: int
    at: datetime
    payload: Dict[str, Any]
    source_text: str
    source_message_id: str

    @property
    def report_id(self) -> str:
        return hashlib.sha256(f"{self.subject_id}|{self.kind}|{self.event_id}|{self.index}".encode()).hexdigest()[:32]

    def to_dict(self) -> Dict[str, Any]:
        return {"report_id": self.report_id, "subject_id": self.subject_id, "kind": self.kind,
                "at": self.at.isoformat(), **self.payload}


def validate_detailed(
    raw: Dict[str, Any],
    *,
    subject_id: str,
    event_id: str,
    index: int,
    text: str,
    observed_at: datetime,
    message_id: str = "",
    has_screenshot: bool = False,
    screenshot_text: str = "",
) -> Tuple[Optional[Report], Optional[Dict[str, str]]]:
    """Return ``(report, None)`` or ``(None, {code, field, reason})``."""
    if not isinstance(raw, dict):
        return _rej("invalid_item", "", "report item must be an object")

    claims_ss = item_claims_screenshot(raw)
    if claims_ss and not has_screenshot:
        return _rej(
            "missing_screenshot_evidence",
            "evidence",
            "screenshot evidence claimed but request has no screenshot attachment",
        )
    ss_text = (screenshot_text or "").strip()
    allow_vision_ss = has_screenshot and not ss_text

    kind = raw.get("type")
    if kind == "dose":
        med = str(raw.get("medication") or "").strip()[:60]
        if not med:
            return _rej("missing_required_field", "medication", "dose needs the medicine's name")
        used_screenshot = False
        matched_via = ""
        ok_text, _, mode_text = match_medication(med, text)
        if ok_text:
            matched_via = mode_text
        elif ss_text and match_medication(med, ss_text)[0]:
            used_screenshot = True
            matched_via = SCREENSHOT
        elif allow_vision_ss:
            used_screenshot = True
            matched_via = SCREENSHOT
        else:
            return _rej("unmentioned_medication", "medication", f"medicine {med!r} is not in the user's words")

        at = observed_at
        if raw.get("taken_at"):
            try:
                at = datetime.fromisoformat(str(raw["taken_at"]))
            except ValueError:
                return _rej("invalid_time_format", "taken_at", "taken_at must be ISO time with offset")
            if at.tzinfo is None:
                return _rej("invalid_time_format", "taken_at", "taken_at needs a UTC offset")
            if _clock_stated(at, text):
                pass
            elif ss_text and _clock_stated(at, ss_text):
                used_screenshot = True
            elif allow_vision_ss:
                used_screenshot = True
            else:
                return _rej("unmentioned_clock_time", "taken_at", "dose time was not said by the user")
            if at > observed_at + timedelta(minutes=5) or observed_at - at > _MAX_DOSE_AGE:
                return _rej("out_of_range", "taken_at", "dose time must be within the last day and a half")

        payload: Dict[str, Any] = {"medication": med}
        if raw.get("amount"):
            payload["amount"] = str(raw["amount"])[:40]
        if used_screenshot or claims_ss:
            payload["evidence"] = SCREENSHOT
        elif matched_via == "synonym":
            payload["matched_via"] = "synonym"
        return Report(subject_id, kind, event_id, index, at, payload, text, message_id), None

    if kind == "workout":
        activity = str(raw.get("activity") or "").strip()[:40]
        if not activity:
            return _rej("missing_required_field", "activity", "workout needs the activity")
        used_screenshot = False
        matched_via = ""
        ok_text, _, mode_text = match_workout(activity, text)
        if ok_text:
            matched_via = mode_text
        elif ss_text and match_workout(activity, ss_text)[0]:
            used_screenshot = True
            matched_via = SCREENSHOT
        elif allow_vision_ss:
            used_screenshot = True
            matched_via = SCREENSHOT
        else:
            return _rej("unmentioned_activity", "activity", f"activity {activity!r} is not in the user's words")

        local = observed_at.astimezone(statebar_tz()).date()
        day = local
        if raw.get("date"):
            try:
                day = datetime.fromisoformat(str(raw["date"])).date()
            except ValueError:
                return _rej("invalid_time_format", "date", "date must be YYYY-MM-DD")
            if day != local:
                if day > local:
                    return _rej("out_of_range", "date", "workout day cannot be in the future")
                if day == local - timedelta(days=1) and "昨" in (text or ""):
                    pass
                elif date_mentioned(day, text) and local - day <= _MAX_SCREENSHOT_WORKOUT_AGE:
                    pass
                elif ss_text and (
                    (day == local - timedelta(days=1) and "昨" in ss_text)
                    or date_mentioned(day, ss_text)
                ) and local - day <= _MAX_SCREENSHOT_WORKOUT_AGE:
                    used_screenshot = True
                elif allow_vision_ss and local - day <= _MAX_SCREENSHOT_WORKOUT_AGE:
                    used_screenshot = True
                elif allow_vision_ss and local - day > _MAX_SCREENSHOT_WORKOUT_AGE:
                    return _rej("out_of_range", "date", "workout day must be within the last 7 days")
                else:
                    return _rej("unmentioned_date", "date", "workout day must be today, or yesterday when the user said so")

        payload = {"activity": activity, "date": day.isoformat()}
        if raw.get("duration_min") is not None:
            try:
                minutes = int(raw["duration_min"])
            except (TypeError, ValueError):
                return _rej("invalid_duration", "duration_min", "duration_min must be a number")
            if not 1 <= minutes <= 600:
                return _rej("out_of_range", "duration_min", "workout length must be between 1 and 600 minutes")
            if minutes in minute_mentions(text):
                pass
            elif ss_text and minutes in minute_mentions(ss_text):
                used_screenshot = True
            elif allow_vision_ss:
                used_screenshot = True
            else:
                return _rej("unmentioned_duration", "duration_min", "workout length was not said by the user")
            payload["duration_min"] = minutes
        if used_screenshot or claims_ss:
            payload["evidence"] = SCREENSHOT
        elif matched_via == "synonym":
            payload["matched_via"] = "synonym"
        return Report(subject_id, kind, event_id, index, observed_at, payload, text, message_id), None

    return _rej("unknown_report_type", "type", "unknown report type")


def validate(
    raw: Dict[str, Any],
    *,
    subject_id: str,
    event_id: str,
    index: int,
    text: str,
    observed_at: datetime,
    message_id: str = "",
    has_screenshot: bool = False,
    screenshot_text: str = "",
) -> Tuple[Optional[Report], str]:
    """Backwards-compatible wrapper returning ``(report, reason_or_empty)``."""
    rep, err = validate_detailed(
        raw,
        subject_id=subject_id,
        event_id=event_id,
        index=index,
        text=text,
        observed_at=observed_at,
        message_id=message_id,
        has_screenshot=has_screenshot,
        screenshot_text=screenshot_text,
    )
    return rep, "" if err is None else err["reason"]
