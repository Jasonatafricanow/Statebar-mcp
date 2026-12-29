"""Data model for the User State Layer.

These are the frozen application-layer semantics of the project
(see 派单总纲 §11 / §13). Everything else in core/ operates on these
plain dataclasses; no transport code imports core internals.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# ---------------------------------------------------------------------------
# Enumerations (kept as plain strings so the package stays dependency-free)
# ---------------------------------------------------------------------------


class ObservationType:
    PLAN = "plan"
    ACTIVITY = "activity"
    EMOTION = "emotion"
    SYMPTOM = "symptom"
    SLEEP = "sleep"
    AWAKE = "awake"
    CANCEL = "cancel"
    RESOLVE = "resolve"
    STATE = "state"

    ALL = {PLAN, ACTIVITY, EMOTION, SYMPTOM, SLEEP, AWAKE, CANCEL, RESOLVE, STATE}


class SourceType:
    CONVERSATION = "conversation"
    DIARY = "diary"
    HEALTH = "health"
    ASSISTANT_QUESTION = "assistant_question"
    # V2: the user's real-time behavior itself (message received, voice,
    # confirmed action) is a first-class evidence source — distinct from the
    # language semantics of what was said.
    INTERACTION = "interaction"
    SYSTEM = "system"
    SCREENSHOT = "screenshot"

    ALL = {CONVERSATION, DIARY, HEALTH, ASSISTANT_QUESTION, INTERACTION, SYSTEM, SCREENSHOT}


class Certainty:
    CONFIRMED = "confirmed"
    PLANNED = "planned"
    TENTATIVE = "tentative"
    ESTIMATED = "estimated"
    INFERRED = "inferred"
    # V2: directly observed by the system (not extracted, not inferred) —
    # e.g. "a user interaction happened at 14:37".
    OBSERVED = "observed"

    ALL = {CONFIRMED, PLANNED, TENTATIVE, ESTIMATED, INFERRED, OBSERVED}


class StateStatus:
    CREATED = "created"
    TENTATIVE = "tentative"
    PLANNED = "planned"
    ACTIVE = "active"
    IMPROVING = "improving"
    PENDING = "pending"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    RESOLVED = "resolved"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"

    ALL = {
        CREATED,
        TENTATIVE,
        PLANNED,
        ACTIVE,
        IMPROVING,
        PENDING,
        COMPLETED,
        CANCELLED,
        RESOLVED,
        SUPERSEDED,
        EXPIRED,
    }

    # Statuses that still participate in the "current" view.
    CURRENT_LIKE = {CREATED, TENTATIVE, PLANNED, ACTIVE, IMPROVING, PENDING}
    TERMINAL = {COMPLETED, CANCELLED, RESOLVED, SUPERSEDED, EXPIRED}


class TimeExpr:
    MORNING = "morning"
    AFTERNOON = "afternoon"
    EVENING = "evening"
    TONIGHT = "tonight"
    NOW = "now"
    TODAY = "today"
    TOMORROW = "tomorrow"
    UNSPECIFIED = "unspecified"

    ALL = {MORNING, AFTERNOON, EVENING, TONIGHT, NOW, TODAY, TOMORROW, UNSPECIFIED}


DEFAULT_TIMEZONE = "Asia/Shanghai"
_FIXED_TZ_FALLBACKS: dict[str, timezone] = {
    "Asia/Shanghai": timezone(timedelta(hours=8), name="Asia/Shanghai"),
    "Asia/Chongqing": timezone(timedelta(hours=8), name="Asia/Chongqing"),
    "Asia/Hong_Kong": timezone(timedelta(hours=8), name="Asia/Hong_Kong"),
    "Asia/Taipei": timezone(timedelta(hours=8), name="Asia/Taipei"),
    "UTC": timezone.utc,
    "Etc/UTC": timezone.utc,
}


def statebar_tz(name: str | None = None) -> tzinfo:
    """Configured Statebar timezone (STATEBAR_TIMEZONE, default Asia/Shanghai)."""
    raw = (name or os.environ.get("STATEBAR_TIMEZONE") or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(raw)
    except ZoneInfoNotFoundError:
        if raw in _FIXED_TZ_FALLBACKS:
            return _FIXED_TZ_FALLBACKS[raw]
        raise ValueError(f"unknown STATEBAR_TIMEZONE: {raw!r}") from None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_dt(value: Any) -> datetime:
    """Parse an ISO8601 string (with or without tz) into an aware datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        # accept e.g. "2026-08-16 14:00:00"
        dt = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def dt_to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Source / Observation
# ---------------------------------------------------------------------------


@dataclass
class Source:
    type: str = SourceType.CONVERSATION
    platform: str = "cli"
    session_id: str = ""
    message_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "type": self.type,
            "platform": self.platform,
            "session_id": self.session_id,
            "message_id": self.message_id,
        }

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]]) -> "Source":
        # 兼容字符串形式：source="diary" / "conversation" → type；dict 形式完整解析。
        # 修复：REST 契约文档写 source 为标量，但原实现只接受 dict → 500 (str.get)。
        if isinstance(data, str):
            return cls(type=data or SourceType.CONVERSATION)
        data = data or {}
        return cls(
            type=str(data.get("type") or SourceType.CONVERSATION),
            platform=str(data.get("platform") or "cli"),
            session_id=str(data.get("session_id") or ""),
            message_id=str(data.get("message_id") or ""),
        )


def _parse_details(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        import json

        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError):
            pass
    return {}


@dataclass
class Observation:
    subject_id: str
    event_id: str
    type: str
    category: str = ""
    key: str = ""
    value: str = ""
    certainty: str = Certainty.CONFIRMED
    time_expression: str = TimeExpr.UNSPECIFIED
    source: Source = field(default_factory=Source)
    observed_at: datetime = field(default_factory=utc_now)
    confidence: float = 1.0
    raw_payload: str = ""
    observation_index: int = 0
    details: Dict[str, Any] = field(default_factory=dict)
    # Transient, never persisted: True when this observation is a REPLAY of
    # a persisted-but-unreconciled leftover (crash recovery). Replay mode
    # applies stricter conflict rules: a state already touched by a DIFFERENT
    # observation at the same-or-later semantic time is off-limits, so old
    # replays can never roll back or resurrect newer state.
    is_replay: bool = field(default=False, repr=False, compare=False)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "subject_id": self.subject_id,
            "event_id": self.event_id,
            "observation_index": self.observation_index,
            "type": self.type,
            "category": self.category,
            "key": self.key,
            "value": self.value,
            "certainty": self.certainty,
            "time_expression": self.time_expression,
            "source": self.source.to_dict(),
            "observed_at": dt_to_iso(self.observed_at),
            "confidence": self.confidence,
            "raw_payload": self.raw_payload,
            "details": dict(self.details),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Observation":
        return cls(
            subject_id=str(data["subject_id"]),
            event_id=str(data["event_id"]),
            observation_index=int(data.get("observation_index", 0)),
            type=str(data.get("type", "")),
            category=str(data.get("category", "")),
            key=str(data.get("key", "")),
            value=str(data.get("value", "")),
            certainty=str(data.get("certainty", Certainty.CONFIRMED)),
            time_expression=str(data.get("time_expression", TimeExpr.UNSPECIFIED)),
            source=Source.from_dict(data.get("source")),
            observed_at=parse_dt(data.get("observed_at", utc_now().isoformat())),
            confidence=float(data.get("confidence", 1.0)),
            raw_payload=str(data.get("raw_payload", "")),
            details=_parse_details(data.get("details") if "details" in data else data.get("details_json")),
        )

    def clone(self, **overrides: Any) -> "Observation":
        d = self.to_dict()
        d.update(overrides)
        return Observation.from_dict(d)


# ---------------------------------------------------------------------------
# Canonical State / Transition
# ---------------------------------------------------------------------------


@dataclass
class State:
    subject_id: str
    category: str
    key: str
    value: str = ""
    status: str = StateStatus.CREATED
    certainty: str = Certainty.CONFIRMED
    valid_from: datetime = field(default_factory=utc_now)
    valid_until: datetime = field(default_factory=utc_now)
    relevant_until: datetime = field(default_factory=utc_now)
    followup_relevant: bool = False
    snapshot_priority: int = 0
    state_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    # Semantic time of the observation that last changed this state.
    # Out-of-order guards compare against THIS (D12), never against
    # internal processing time — equal-second bursts must not be rejected.
    last_observed_at: datetime = field(default_factory=utc_now)
    # Identity of the observation that last changed this state
    # ("<event_id>:<observation_index>"). Replaying the SAME observation is
    # a no-op (crash-recovery idempotency) — never duplicate transitions.
    last_observation_key: str = ""
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state_id": self.state_id,
            "subject_id": self.subject_id,
            "category": self.category,
            "key": self.key,
            "value": self.value,
            "status": self.status,
            "certainty": self.certainty,
            "valid_from": dt_to_iso(self.valid_from),
            "valid_until": dt_to_iso(self.valid_until),
            "relevant_until": dt_to_iso(self.relevant_until),
            "followup_relevant": self.followup_relevant,
            "snapshot_priority": self.snapshot_priority,
            "created_at": dt_to_iso(self.created_at),
            "updated_at": dt_to_iso(self.updated_at),
            "last_observed_at": dt_to_iso(self.last_observed_at),
            "last_observation_key": self.last_observation_key,
            "details": dict(self.details),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "State":
        return cls(
            state_id=str(data.get("state_id") or uuid.uuid4().hex),
            subject_id=str(data["subject_id"]),
            category=str(data.get("category", "")),
            key=str(data.get("key", "")),
            value=str(data.get("value", "")),
            status=str(data.get("status", StateStatus.CREATED)),
            certainty=str(data.get("certainty", Certainty.CONFIRMED)),
            valid_from=parse_dt(data.get("valid_from") or utc_now().isoformat()),
            valid_until=parse_dt(data.get("valid_until") or utc_now().isoformat()),
            relevant_until=parse_dt(data.get("relevant_until") or utc_now().isoformat()),
            followup_relevant=bool(data.get("followup_relevant", False)),
            snapshot_priority=int(data.get("snapshot_priority", 0)),
            created_at=parse_dt(data.get("created_at") or utc_now().isoformat()),
            updated_at=parse_dt(data.get("updated_at") or utc_now().isoformat()),
            last_observed_at=parse_dt(data.get("last_observed_at") or utc_now().isoformat()),
            last_observation_key=str(data.get("last_observation_key", "") or ""),
            details=_parse_details(data.get("details") if "details" in data else data.get("details_json")),
        )


@dataclass
class StateTransition:
    state_id: str
    subject_id: str
    from_status: str
    to_status: str
    reason: str
    source_observation_id: Optional[int] = None
    created_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "state_id": self.state_id,
            "subject_id": self.subject_id,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "reason": self.reason,
            "source_observation_id": self.source_observation_id,
            "created_at": dt_to_iso(self.created_at),
        }


# ---------------------------------------------------------------------------
# Request / snapshot payloads
# ---------------------------------------------------------------------------


import re

_SCREENSHOT_TAG_RE = re.compile(
    r"(?:\[(?:截图|图片|照片|screenshot|image|photo)\]|<(?:screenshot|image|photo)>)",
    re.IGNORECASE,
)


def _normalize_attachments(raw: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: List[Dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            out.append({"type": item.strip().lower()})
        elif isinstance(item, dict):
            out.append(dict(item))
    return out


def _is_image_attachment(att: Dict[str, Any]) -> bool:
    kind = str(att.get("type") or att.get("kind") or "").strip().lower()
    mime = str(att.get("mime_type") or att.get("media_type") or "").strip().lower()
    return kind in ("screenshot", "image", "photo") or mime.startswith("image/")


@dataclass
class ObserveRequest:
    subject_id: str
    event_id: str
    text: str
    source: Source = field(default_factory=Source)
    observed_at: datetime = field(default_factory=utc_now)
    # Host-extracted observations (same JSON shape as the persistent LLM extractor's output).
    # When present, the host's own model did the extraction as part of its normal inference;
    # statebar still validates them against `text` and reconciles them. None = classic observe.
    observations: Optional[List[Dict[str, Any]]] = None
    # Caller-trusted screenshot/image provenance (never inferred from model-supplied raw_payload).
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    has_screenshot: bool = False
    screenshot_text: str = ""

    def has_screenshot_evidence(self) -> bool:
        """True when the caller attached a screenshot/image (structured provenance or gateway tag)."""
        if self.has_screenshot or self.source.type == SourceType.SCREENSHOT:
            return True
        if (self.screenshot_text or "").strip():
            return True
        if any(_is_image_attachment(att) for att in self.attachments):
            return True
        return bool(_SCREENSHOT_TAG_RE.search(self.text or ""))

    def effective_screenshot_text(self) -> str:
        """Caller-provided OCR/extracted text from attached screenshots, if any."""
        parts: List[str] = []
        if (self.screenshot_text or "").strip():
            parts.append(self.screenshot_text.strip())
        for att in self.attachments:
            if not _is_image_attachment(att):
                continue
            for key in ("ocr_text", "screenshot_text", "text", "caption"):
                val = str(att.get(key) or "").strip()
                if val:
                    parts.append(val)
        return "\n".join(parts)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ObserveRequest":
        raw_source = data.get("source")
        src_dict = raw_source if isinstance(raw_source, dict) else {}
        has_ss = bool(
            data.get("has_screenshot")
            or data.get("has_image")
            or src_dict.get("has_screenshot")
            or src_dict.get("has_image")
        )
        ss_text = str(
            data.get("screenshot_text")
            or data.get("ocr_text")
            or src_dict.get("screenshot_text")
            or src_dict.get("ocr_text")
            or ""
        )
        raw_attachments = data.get("attachments")
        if raw_attachments is None and isinstance(src_dict.get("attachments"), list):
            raw_attachments = src_dict.get("attachments")
        return cls(
            subject_id=str(data["subject_id"]),
            event_id=str(data["event_id"]),
            text=str(data.get("text", "")),
            source=Source.from_dict(raw_source),
            observed_at=parse_dt(data.get("observed_at") or utc_now().isoformat()),
            observations=data.get("observations"),
            attachments=_normalize_attachments(raw_attachments),
            has_screenshot=has_ss,
            screenshot_text=ss_text,
        )


# ---------------------------------------------------------------------------
# V2: Transition Intent (Inference Engine → Reconciler protocol)
# ---------------------------------------------------------------------------


class IntentAction:
    ESTABLISH = "ESTABLISH"
    UPDATE = "UPDATE"
    SUPERSEDE = "SUPERSEDE"
    RESOLVE = "RESOLVE"
    EXPIRE = "EXPIRE"
    NOOP = "NOOP"

    ALL = {ESTABLISH, UPDATE, SUPERSEDE, RESOLVE, EXPIRE, NOOP}


@dataclass
class TransitionIntent:
    """A bounded state-mutation request produced by the Inference Engine.

    NOT an LLM output contract. The Reconciler validates and executes it
    deterministically (stale guards, idempotency, transition legality,
    history), and remains the only writer of Canonical State.
    """
    action: str
    reason: str
    evidence: List[str] = field(default_factory=list)  # observation keys
    # SUPERSEDE / UPDATE / RESOLVE / EXPIRE target:
    target_state_id: str = ""
    target_category: str = ""
    target_key: str = ""
    # ESTABLISH payload (also the semantic windows carried by every action
    # that touches them; None = "no change" for UPDATE, "compute default"
    # for ESTABLISH):
    category: str = ""
    key: str = ""
    value: str = ""
    status: str = StateStatus.ACTIVE
    certainty: str = Certainty.OBSERVED
    valid_from: Optional[datetime] = None
    valid_until: Optional[datetime] = None
    relevant_until: Optional[datetime] = None
    followup_relevant: Optional[bool] = None
    snapshot_priority: int = 0
    details: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action,
            "reason": self.reason,
            "evidence": self.evidence,
            "target_state_id": self.target_state_id,
            "target_category": self.target_category,
            "target_key": self.target_key,
            "category": self.category,
            "key": self.key,
            "value": self.value,
            "status": self.status,
            "certainty": self.certainty,
            "details": dict(self.details) if self.details else {},
        }


@dataclass
class SnapshotItem:
    text: str
    category: str = ""
    key: str = ""
    value: str = ""
    status: str = ""
    source_state_id: str = ""
    details: Dict[str, Any] = field(default_factory=dict)

    def render(self) -> str:
        return f"- {self.text}"


@dataclass
class Snapshot:
    subject_id: str
    text: str
    items: List[SnapshotItem] = field(default_factory=list)
    base_items: List[SnapshotItem] = field(default_factory=list)
    query_items: List[SnapshotItem] = field(default_factory=list)
    # The user's current day (changes when they sleep, not at midnight) and the calendar date.
    user_day: Optional[str] = None
    calendar_day: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "subject_id": self.subject_id,
            "text": self.text,
            "user_day": self.user_day,
            "calendar_day": self.calendar_day,
            "items": [
                {
                    "text": i.text,
                    "category": i.category,
                    "key": i.key,
                    "value": i.value,
                    "status": i.status,
                    # the state behind the line, so the console can open its history
                    "state_id": i.source_state_id,
                    "details": dict(i.details),
                }
                for i in self.items
            ],
            "base_count": len(self.base_items),
            "query_count": len(self.query_items),
        }
