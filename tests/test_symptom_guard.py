"""Regression tests for Statebar symptom false-extraction guard & explicit snapshot tightening.

Covers the 4 mandatory regression scenarios plus certainty/TTL snapshot gating:
1. Forwarded joke / quoted dialogue ("问我膝盖痛不痛") -> never enters active state.
2. Pure question ("我现在膝盖疼吗？") -> never enters active state.
3. Explicit first-person current self-report ("我今天头疼得厉害") -> enters confirmed active
   state with shortened default TTL (5h, not 12h) and appears in explicit snapshot.
4. Denial / recovery ("我没疼了") -> resolves the active symptom and immediately removes it
   from the explicit CURRENT USER STATE snapshot.
5. Explicit snapshot certainty gate: inferred / tentative / estimated states stay out of the
   per-turn explicit snapshot while remaining queryable on-demand via get_state/candidates.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from statebar_mcp.core import lifecycle  # noqa: E402
from statebar_mcp.core.extractor.fast_overlay import FastOverlayExtractor  # noqa: E402
from statebar_mcp.core.extractor.persistent import MockExtractor, _parse_llm_json  # noqa: E402
from statebar_mcp.core.extractor.validator import validate_observations  # noqa: E402
from statebar_mcp.core.models import (  # noqa: E402
    Certainty,
    Observation,
    ObserveRequest,
    Source,
    StateStatus,
    TimeExpr,
)
from statebar_mcp.core.service import UserStateService  # noqa: E402
from statebar_mcp.core.store import SQLiteStore  # noqa: E402


class FixedClock:
    def __init__(self, start: datetime):
        self.now_dt = start

    def __call__(self) -> datetime:
        return self.now_dt

    def advance(self, **kwargs) -> datetime:
        self.now_dt = self.now_dt + timedelta(**kwargs)
        return self.now_dt


def _make_service(start: datetime | None = None):
    clock = FixedClock(start or datetime(2026, 12, 11, 5, 28, tzinfo=timezone.utc))
    store = SQLiteStore(":memory:")
    svc = UserStateService(store, persistent_extractor=MockExtractor(), now_fn=clock)
    return svc, store, clock


def _observe(svc: UserStateService, clock: FixedClock, event_id: str, text: str, observations=None):
    return svc.observe(
        ObserveRequest(
            subject_id="u",
            event_id=event_id,
            text=text,
            source=Source(type="conversation", platform="telegram"),
            observed_at=clock(),
            observations=observations,
        )
    )


# ---------------------------------------------------------------------------
# 1. Joke / quoted dialogue ("问我膝盖痛不痛") must NOT enter active
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "问我膝盖痛不痛",
        "刚才群聊转发一个段子：问我膝盖痛不痛",
        "群里发了个笑话，说医生问我膝盖痛不痛",
        "朋友调侃说“你膝盖疼不疼，我膝盖疼死了”",
        "> 医生问我膝盖痛不痛",
        "转述一下群友说的话：我膝盖疼得不行",
    ],
)
def test_joke_and_quoted_dialogue_never_enter_active(text: str):
    svc, store, clock = _make_service()
    try:
        # Fast overlay path
        fast = FastOverlayExtractor().extract("u", "e-fast", text, Source(type="conversation"), clock())
        assert not any(o.type == "symptom" for o in fast), text

        # End-to-end observe (sync)
        _observe(svc, clock, "e1", text)
        assert svc.get_state("u", category="health") == [], text
        assert "knee" not in svc.get_snapshot("u", query=text).text.lower(), text

        # Host LLM & persistent validator path (even if model proposes confirmed knee_pain)
        proposed = [
            {
                "type": "symptom",
                "category": "health",
                "key": "knee_pain",
                "value": "active",
                "certainty": "confirmed",
                "time_expression": "now",
                "confidence": 0.95,
                "raw_payload": text,
            }
        ]
        host_res = _observe(svc, clock, "e1", text, observations=proposed)
        assert host_res["host_observations"] == [], text
        assert host_res["host_rejected"] == 1, text
        assert svc.get_state("u", category="health") == [], text

        req = ObserveRequest(
            subject_id="u",
            event_id="e-llm",
            text=text,
            source=Source(type="conversation"),
            observed_at=clock(),
        )
        assert _parse_llm_json(json.dumps(proposed, ensure_ascii=False), req) == [], text
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# 2. Pure question ("我现在膝盖疼吗？") must NOT enter active
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "我现在膝盖疼吗？",
        "我现在膝盖疼吗",
        "我膝盖痛不痛？",
        "我今天头疼吗？",
        "我是不是发烧了？",
        "我胃有没有不舒服？",
    ],
)
def test_pure_question_never_enters_active(text: str):
    svc, store, clock = _make_service()
    try:
        fast = FastOverlayExtractor().extract("u", "e-fast", text, Source(type="conversation"), clock())
        assert not any(o.type == "symptom" for o in fast), text

        _observe(svc, clock, "e1", text)
        assert svc.get_state("u", category="health") == [], text
        assert "knee" not in svc.get_snapshot("u", query=text).text.lower(), text
        assert "headache" not in svc.get_snapshot("u", query=text).text.lower(), text

        proposed = [
            {
                "type": "symptom",
                "category": "health",
                "key": "knee_pain" if "膝盖" in text else "headache",
                "value": "active",
                "certainty": "confirmed",
                "time_expression": "now",
                "confidence": 0.9,
                "raw_payload": text,
            }
        ]
        host_res = _observe(svc, clock, "e1", text, observations=proposed)
        assert host_res["host_observations"] == [], text
        assert svc.get_state("u", category="health") == [], text
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# 3. Explicit self-report ("我今天头疼得厉害") enters confirmed active with 5h TTL
# ---------------------------------------------------------------------------


def test_explicit_self_report_enters_confirmed_active_with_shortened_ttl():
    svc, store, clock = _make_service()
    try:
        start = clock()
        _observe(svc, clock, "e1", "我今天头疼得厉害")

        state = store.get_state("u", "health", "headache")
        assert state is not None
        assert state.status == StateStatus.ACTIVE
        assert state.certainty == Certainty.CONFIRMED
        assert state.followup_relevant is True
        assert state.snapshot_priority == 3
        assert 4.0 <= lifecycle.TTL_SYMPTOM_DEFAULT_HOURS <= 6.0
        assert state.valid_until == start + timedelta(hours=lifecycle.TTL_SYMPTOM_DEFAULT_HOURS)

        # Visible in explicit snapshot within valid window
        snap = svc.get_snapshot("u")
        assert "headache: active" in snap.text

        # Host validator also admits the explicit first-person self-report
        validated = validate_observations(
            [
                {
                    "type": "symptom",
                    "category": "health",
                    "key": "headache",
                    "value": "active",
                    "certainty": "confirmed",
                    "time_expression": "now",
                    "confidence": 0.95,
                    "raw_payload": "我今天头疼得厉害",
                }
            ],
            "u",
            "e1#host",
            Source(type="conversation"),
            start,
            source_text="我今天头疼得厉害",
        )
        assert len(validated) == 1
        assert validated[0].key == "headache"

        # After TTL expires (5h + 1m), symptom leaves explicit snapshot automatically
        clock.advance(hours=lifecycle.TTL_SYMPTOM_DEFAULT_HOURS, minutes=1)
        expired_snap = svc.get_snapshot("u")
        assert "headache" not in expired_snap.text
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# 4. Denial / recovery ("我没疼了") resolves and immediately leaves snapshot
# ---------------------------------------------------------------------------


def test_denial_and_recovery_resolves_and_leaves_snapshot_immediately():
    svc, store, clock = _make_service()
    try:
        _observe(svc, clock, "e1", "我今天头疼得厉害")
        assert "headache: active" in svc.get_snapshot("u").text

        clock.advance(minutes=20)
        _observe(svc, clock, "e2", "我没疼了")

        state = store.get_state("u", "health", "headache")
        assert state is not None
        assert state.status == StateStatus.RESOLVED
        assert state.followup_relevant is False
        assert state.relevant_until == clock()

        # Immediately gone from explicit snapshot (0s later, even with matching query)
        snap = svc.get_snapshot("u", query="头疼")
        assert "headache" not in snap.text
        assert all(item.key != "headache" for item in snap.items)
    finally:
        svc.close()


def test_host_resolve_for_denial_also_removes_from_snapshot_immediately():
    svc, store, clock = _make_service()
    try:
        _observe(svc, clock, "e1", "我今天头疼得厉害")
        assert "headache: active" in svc.get_snapshot("u").text

        clock.advance(minutes=15)
        res = _observe(
            svc,
            clock,
            "e2",
            "我没疼了",
            observations=[
                {
                    "type": "resolve",
                    "category": "health",
                    "key": "headache",
                    "value": "resolved",
                    "certainty": "confirmed",
                    "time_expression": "now",
                    "raw_payload": "我没疼了",
                }
            ],
        )
        assert len(res["host_observations"]) == 1
        assert store.get_state("u", "health", "headache").status == StateStatus.RESOLVED
        assert "headache" not in svc.get_snapshot("u").text
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# 5. Explicit snapshot certainty gating & on-demand fallback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "certainty",
    [Certainty.INFERRED, Certainty.TENTATIVE, Certainty.ESTIMATED],
)
def test_non_confirmed_states_excluded_from_snapshot_but_queryable_on_demand(certainty: str):
    svc, store, clock = _make_service()
    try:
        rec = svc.reconciler
        rec.apply(
            Observation(
                subject_id="u",
                event_id="e-plan",
                type="plan",
                category="planning",
                key="calligraphy",
                value="maybe calligraphy",
                certainty=certainty,
                time_expression=TimeExpr.AFTERNOON,
                source=Source(type="conversation"),
                observed_at=clock(),
                raw_payload="下午可能去写书法",
            )
        )
        rec.apply(
            Observation(
                subject_id="u",
                event_id="e-sym",
                type="symptom",
                category="health",
                key="knee_pain",
                value="active",
                certainty=certainty,
                time_expression=TimeExpr.NOW,
                source=Source(type="conversation"),
                observed_at=clock(),
                raw_payload="推断膝盖不舒服",
            )
        )

        # Excluded from per-turn explicit snapshot (even with matching query)
        snap = svc.get_snapshot("u", query="书法 膝盖")
        assert "calligraphy" not in snap.text
        assert "knee" not in snap.text.lower()

        # Still queryable on-demand via get_state
        states = svc.get_state("u")
        keys = {(s["category"], s["key"], s["certainty"]) for s in states}
        assert ("planning", "calligraphy", certainty) in keys
        assert ("health", "knee_pain", certainty) in keys
    finally:
        svc.close()


def test_third_person_blocked_for_self_while_family_member_remains_supported():
    from statebar_mcp.core.family import Member

    svc, store, clock = _make_service()
    svc.family = [Member(subject_id="partner", name="家人A", aliases=("家人A",))]
    try:
        # Unrelated third person cannot create self symptom
        _observe(svc, clock, "e1", "朋友今天头疼得厉害")
        assert svc.get_state("u", category="health") == []

        # Family member self-reported symptom via host block still works on family subject
        res = _observe(
            svc,
            clock,
            "e2",
            "家人A今天头疼得厉害",
            observations=[
                {
                    "who": "家人A",
                    "type": "symptom",
                    "category": "health",
                    "key": "headache",
                    "value": "active",
                    "certainty": "confirmed",
                    "time_expression": "now",
                    "raw_payload": "家人A今天头疼得厉害",
                }
            ],
        )
        assert len(res["family_observations"]) == 1
        assert svc.get_state("u", category="health") == []
        assert len(svc.get_state("partner", category="health", key="headache")) == 1
    finally:
        svc.close()
