"""Regression tests for O6: fine-grained activity and emotion observations.

Covers:
1. Activity lifecycle: ongoing (active/in_progress) -> completed, details (detail/duration_min/started_at/ended_at),
   plan completion interplay, lazy expiration (4h), same-event host enrichment vs stale replay guard.
2. Emotion lifecycle: active (intensity/valence/trigger), improving, resolved (immediate snapshot removal),
   valence conflict superseding vs orthogonal coexistence (tired + happy), certainty gate, 4h TTL,
   legacy type="state" + category="emotion"/"mood" normalization, and context_candidates bucketing.
3. Conservative discourse admission guards ("宁漏勿误"): quotes, jokes, pure questions, negations,
   hypotheticals, third-person mentions, past-only mentions, meta-talk, and S1 assistant exclusion.
4. Persisted timeline query: GET /v1/observations + Contract.call("user_state.observations") +
   in-place SQLite schema migration adding details_json.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from statebar_mcp.core import lifecycle  # noqa: E402
from statebar_mcp.core.extractor.fast_overlay import FastOverlayExtractor  # noqa: E402
from statebar_mcp.core.extractor.persistent import PersistentExtractor  # noqa: E402
from statebar_mcp.core.models import (  # noqa: E402
    Certainty,
    Observation,
    ObserveRequest,
    Source,
    StateStatus,
)
from statebar_mcp.core.service import UserStateService  # noqa: E402
from statebar_mcp.core.store import SQLiteStore  # noqa: E402
from statebar_mcp.transports.contract import Contract  # noqa: E402
from statebar_mcp.transports.rest import create_server  # noqa: E402


class FixedClock:
    def __init__(self, start: datetime):
        self.now_dt = start

    def __call__(self) -> datetime:
        return self.now_dt

    def advance(self, **kwargs) -> datetime:
        self.now_dt = self.now_dt + timedelta(**kwargs)
        return self.now_dt


def _make_service(start: datetime | None = None):
    clock = FixedClock(start or datetime(2026, 12, 14, 6, 0, tzinfo=timezone.utc))
    store = SQLiteStore(":memory:")
    svc = UserStateService(store, persistent_extractor=PersistentExtractor(), now_fn=clock)
    return svc, store, clock


def _observe(svc: UserStateService, clock: FixedClock, event_id: str, text: str, observations=None, source_type="conversation"):
    return svc.observe(
        ObserveRequest(
            subject_id="u",
            event_id=event_id,
            text=text,
            source=Source(type=source_type, platform="telegram"),
            observed_at=clock(),
            observations=observations,
        )
    )


# ---------------------------------------------------------------------------
# 1. Fine-grained Activity lifecycle
# ---------------------------------------------------------------------------


def test_ongoing_activity_to_completed_transition_and_details():
    svc, store, clock = _make_service()
    try:
        t0 = clock()
        # Fast overlay captures ongoing activity immediately
        _observe(svc, clock, "a1", "我在开会，讨论下季度方案")
        state = store.get_state("u", "activity", "meeting")
        assert state is not None
        assert state.status == StateStatus.ACTIVE
        assert state.details["phase"] == "in_progress"
        assert "started_at" in state.details
        assert state.valid_until == t0 + timedelta(hours=lifecycle.TTL_ACTIVITY_ACTIVE_HOURS)
        assert "meeting: in progress" in svc.get_snapshot("u").text

        # Same-event host enrichment adds detail without being blocked by replay guard
        host_res = _observe(
            svc, clock, "a1", "我在开会，讨论下季度方案",
            observations=[{
                "type": "activity", "category": "activity", "key": "meeting",
                "value": "in_progress", "detail": "讨论下季度方案",
                "certainty": "confirmed", "time_expression": "now",
                "raw_payload": "我在开会，讨论下季度方案",
            }],
        )
        assert host_res["host_rejected"] == 0
        enriched = store.get_state("u", "activity", "meeting")
        assert enriched.state_id == state.state_id
        assert enriched.details["detail"] == "讨论下季度方案"
        assert "meeting: in progress (讨论下季度方案)" in svc.get_snapshot("u").text

        # One hour later: completed with stated duration -> transitions same state ACTIVE -> COMPLETED
        clock.advance(hours=1)
        _observe(svc, clock, "a2", "刚开完会，开了60分钟")
        done = store.get_state("u", "activity", "meeting")
        assert done.state_id == state.state_id
        assert done.status == StateStatus.COMPLETED
        assert done.details["phase"] == "completed"
        assert done.details["duration_min"] == 60
        assert "started_at" in done.details and "ended_at" in done.details
        assert "meeting today (60min)" in svc.get_snapshot("u").text

        # Transition history preserves creation -> enrichment -> completion
        trs = store.get_transitions(done.state_id)
        assert trs[-1].from_status == StateStatus.ACTIVE
        assert trs[-1].to_status == StateStatus.COMPLETED
    finally:
        svc.close()


def test_parenting_activity_allowed_while_third_person_kid_blocked():
    svc, store, clock = _make_service()
    try:
        _observe(svc, clock, "p1", "娃在吃饭")
        assert svc.get_state("u", category="activity") == []

        _observe(svc, clock, "p2", "我在陪娃")
        st = store.get_state("u", "activity", "parenting")
        assert st is not None and st.status == StateStatus.ACTIVE
        assert "parenting: in progress" in svc.get_snapshot("u").text
    finally:
        svc.close()


def test_fabricated_activity_duration_is_dropped_by_validator():
    svc, store, clock = _make_service()
    try:
        _observe(
            svc, clock, "d1", "刚写完代码",
            observations=[{
                "type": "activity", "category": "activity", "key": "coding",
                "value": "completed", "duration_min": 90,
                "certainty": "confirmed", "time_expression": "now",
                "raw_payload": "刚写完代码",
            }],
        )
        st = store.get_state("u", "activity", "coding")
        assert st is not None and st.status == StateStatus.COMPLETED
        assert "duration_min" not in st.details
    finally:
        svc.close()


def test_activity_resolve_and_plan_interplay():
    svc, store, clock = _make_service()
    try:
        # Plan first
        _observe(
            svc, clock, "p1", "下午去写书法",
            observations=[{
                "type": "plan", "category": "planning", "key": "calligraphy",
                "value": "go practice calligraphy", "certainty": "planned",
                "time_expression": "afternoon", "raw_payload": "下午去写书法",
            }],
        )
        # Ongoing activity starts -> plan stays planned, activity is active
        clock.advance(minutes=30)
        _observe(svc, clock, "p2", "正在写书法")
        assert store.get_state("u", "activity", "calligraphy").status == StateStatus.ACTIVE
        assert store.get_state("u", "planning", "calligraphy").status == StateStatus.PLANNED

        # Activity resolves -> both activity and matching plan become completed
        clock.advance(minutes=45)
        _observe(
            svc, clock, "p3", "写完书法了",
            observations=[{
                "type": "resolve", "category": "activity", "key": "calligraphy",
                "value": "completed", "certainty": "confirmed",
                "time_expression": "now", "raw_payload": "写完书法了",
            }],
        )
        assert store.get_state("u", "activity", "calligraphy").status == StateStatus.COMPLETED
        assert store.get_state("u", "planning", "calligraphy").status == StateStatus.COMPLETED
    finally:
        svc.close()


def test_ongoing_activity_lazy_expires_after_ttl():
    svc, store, clock = _make_service()
    try:
        _observe(svc, clock, "a1", "在开车")
        assert "driving: in progress" in svc.get_snapshot("u").text
        clock.advance(hours=lifecycle.TTL_ACTIVITY_ACTIVE_HOURS, minutes=1)
        assert "driving" not in svc.get_snapshot("u").text
        assert store.get_state("u", "activity", "driving").status == StateStatus.EXPIRED
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# 2. Fine-grained Emotion lifecycle
# ---------------------------------------------------------------------------


def test_emotion_active_enrich_improving_and_resolved():
    svc, store, clock = _make_service()
    try:
        t0 = clock()
        _observe(svc, clock, "e1", "有点焦虑，担心明天汇报")
        st = store.get_state("u", "emotion", "anxious")
        assert st is not None
        assert st.status == StateStatus.ACTIVE
        assert st.certainty == Certainty.CONFIRMED
        assert st.followup_relevant is True
        assert st.details["intensity"] == "mild"
        assert st.details["valence"] == "negative"
        assert st.valid_until == t0 + timedelta(hours=lifecycle.TTL_EMOTION_DEFAULT_HOURS)
        assert "mood: anxious (mild)" in svc.get_snapshot("u").text

        # Same-event host enrichment adds trigger
        res = _observe(
            svc, clock, "e1", "有点焦虑，担心明天汇报",
            observations=[{
                "type": "emotion", "category": "emotion", "key": "anxious",
                "value": "mild", "trigger": "担心明天汇报",
                "certainty": "confirmed", "time_expression": "now",
                "raw_payload": "有点焦虑，担心明天汇报",
            }],
        )
        assert res["host_rejected"] == 0
        st = store.get_state("u", "emotion", "anxious")
        assert st.details["trigger"] == "担心明天汇报"
        assert "mood: anxious (mild) — 担心明天汇报" in svc.get_snapshot("u").text

        # Context candidates surfaces confirmed negative emotion in followup/unresolved/recent
        cands = svc.get_context_candidates("u")
        assert any(c["key"] == "anxious" for c in cands["followup"])
        assert any(c["key"] == "anxious" for c in cands["unresolved"])
        assert any(c["key"] == "anxious" for c in cands["recent"])

        # Improving
        clock.advance(minutes=30)
        _observe(svc, clock, "e2", "现在没那么焦虑了")
        st = store.get_state("u", "emotion", "anxious")
        assert st.status == StateStatus.IMPROVING
        assert "mood: anxious (improving)" in svc.get_snapshot("u").text

        # Resolved -> immediately leaves explicit snapshot
        clock.advance(minutes=30)
        _observe(svc, clock, "e3", "不焦虑了")
        st = store.get_state("u", "emotion", "anxious")
        assert st.status == StateStatus.RESOLVED
        assert st.followup_relevant is False
        assert "anxious" not in svc.get_snapshot("u", query="焦虑").text
    finally:
        svc.close()


def test_emotion_resolution_does_not_resolve_unrelated_physical_symptom():
    svc, store, clock = _make_service()
    try:
        _observe(svc, clock, "s1", "我今天头疼得厉害")
        clock.advance(minutes=5)
        _observe(svc, clock, "e1", "有点烦躁")
        clock.advance(minutes=20)
        _observe(svc, clock, "e2", "心情好多了")

        assert store.get_state("u", "emotion", "frustrated").status == StateStatus.IMPROVING
        # Physical headache must remain untouched!
        assert store.get_state("u", "health", "headache").status == StateStatus.ACTIVE
    finally:
        svc.close()


def test_emotion_valence_superseding_vs_orthogonal_coexistence():
    svc, store, clock = _make_service()
    try:
        # Negative emotion + orthogonal tired coexist
        _observe(svc, clock, "e1", "今天太累了，而且好烦躁")
        assert store.get_state("u", "emotion", "tired").status == StateStatus.ACTIVE
        assert store.get_state("u", "emotion", "frustrated").status == StateStatus.ACTIVE

        # Mood shifts positive -> frustrated is superseded, tired stays active alongside happy
        clock.advance(minutes=40)
        _observe(svc, clock, "e2", "现在好开心")
        assert store.get_state("u", "emotion", "frustrated").status == StateStatus.SUPERSEDED
        assert store.get_state("u", "emotion", "happy").status == StateStatus.ACTIVE
        assert store.get_state("u", "emotion", "tired").status == StateStatus.ACTIVE
        assert store.get_state("u", "emotion", "happy").followup_relevant is False
    finally:
        svc.close()


def test_unhappy_is_sad_not_happy_and_legacy_state_mood_is_normalized():
    svc, store, clock = _make_service()
    try:
        _observe(svc, clock, "e1", "我今天不开心")
        assert store.get_state("u", "emotion", "sad") is not None
        assert store.get_state("u", "emotion", "happy") is None

        # Host sends legacy type="state", category="mood"
        clock.advance(minutes=15)
        res = _observe(
            svc, clock, "e2", "我有点紧张",
            observations=[{
                "type": "state", "category": "mood", "key": "紧张",
                "value": "mild", "certainty": "confirmed", "time_expression": "now",
                "raw_payload": "我有点紧张",
            }],
        )
        assert res["host_rejected"] == 0
        st = store.get_state("u", "emotion", "anxious")
        assert st is not None and st.category == "emotion" and st.details["intensity"] == "mild"
    finally:
        svc.close()


def test_inferred_emotion_excluded_from_snapshot_and_ttl_expires():
    svc, store, clock = _make_service()
    try:
        _observe(
            svc, clock, "e1", "感觉有点压力大",
            observations=[{
                "type": "emotion", "category": "emotion", "key": "stressed",
                "value": "mild", "certainty": "inferred", "time_expression": "now",
                "raw_payload": "感觉有点压力大",
            }],
        )
        # Fast overlay may also capture "压力大" as confirmed; test direct inferred via reconciler
        svc2, store2, clock2 = _make_service()
        try:
            svc2.reconciler.apply(
                Observation(
                    subject_id="u", event_id="inf1", type="emotion", category="emotion",
                    key="stressed", value="mild", certainty=Certainty.INFERRED,
                    source=Source(type="conversation"), observed_at=clock2(),
                    raw_payload="有点压力大", details={"intensity": "mild", "valence": "negative"},
                )
            )
            assert "stressed" not in svc2.get_snapshot("u", query="压力").text
            assert len(svc2.get_state("u", category="emotion", key="stressed")) == 1

            # Confirmed emotion expires lazily after 4h
            clock2.advance(minutes=5)
            _observe(svc2, clock2, "c1", "焦虑死了")
            assert "mood: anxious (high)" in svc2.get_snapshot("u").text
            clock2.advance(hours=lifecycle.TTL_EMOTION_DEFAULT_HOURS, minutes=1)
            assert "anxious" not in svc2.get_snapshot("u").text
            assert store2.get_state("u", "emotion", "anxious").status == StateStatus.EXPIRED
        finally:
            svc2.close()
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# 3. Conservative discourse admission guards ("宁漏勿误")
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "我做过一个记录心情和睡眠的 App",
        "我状态里为什么还有 anxious",
        "朋友说“我好焦虑”",
        "刚才群聊转发一个段子：我气死了",
        "你开心吗？",
        "我看起来很累吗？",
        "我不累，也没生气",
        "要是明天加班我肯定烦死了",
        "同事今天很焦虑",
        "娃今天很开心",
        "去年那会儿特别焦虑",
    ],
)
def test_non_self_or_non_assertion_emotion_never_enters_state(text: str):
    svc, store, clock = _make_service()
    try:
        fast = FastOverlayExtractor().extract("u", "ef", text, Source(type="conversation"), clock())
        assert not any(o.category == "emotion" for o in fast), text

        _observe(svc, clock, "e1", text)
        assert svc.get_state("u", category="emotion") == [], text

        res = _observe(
            svc, clock, "e1", text,
            observations=[{
                "type": "emotion", "category": "emotion", "key": "anxious",
                "value": "high", "certainty": "confirmed", "time_expression": "now",
                "raw_payload": text,
            }],
        )
        assert res["host_rejected"] == 1, text
        assert svc.get_state("u", category="emotion") == [], text
    finally:
        svc.close()


@pytest.mark.parametrize(
    "text",
    [
        "你在开会吗？",
        "我没在开会",
        "今天没去游泳",
        "朋友说“我正在写代码”",
        "同事在开会",
        "如果下午开会就改天",
        "明天去写代码",
    ],
)
def test_non_self_or_non_assertion_activity_never_enters_state(text: str):
    svc, store, clock = _make_service()
    try:
        fast = FastOverlayExtractor().extract("u", "ef", text, Source(type="conversation"), clock())
        assert not any(o.category == "activity" for o in fast), text

        _observe(svc, clock, "e1", text)
        assert svc.get_state("u", category="activity") == [], text

        res = _observe(
            svc, clock, "e1", text,
            observations=[{
                "type": "activity", "category": "activity", "key": "meeting",
                "value": "in_progress", "certainty": "confirmed", "time_expression": "now",
                "raw_payload": text,
            }],
        )
        assert res["host_rejected"] == 1, text
        assert svc.get_state("u", category="activity") == [], text
    finally:
        svc.close()


def test_assistant_question_source_never_creates_activity_or_emotion():
    svc, store, clock = _make_service()
    try:
        _observe(svc, clock, "as1", "我在开会，有点焦虑", source_type="assistant_question")
        assert svc.get_state("u", category="activity") == []
        assert svc.get_state("u", category="emotion") == []
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# 4. Persisted fine-grained timeline (/v1/observations + Contract + migration)
# ---------------------------------------------------------------------------


def test_observations_endpoint_and_contract_return_fine_grained_history():
    svc, store, clock = _make_service()
    srv = create_server(svc, "127.0.0.1", 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        _observe(svc, clock, "m1", "我在开会")
        clock.advance(minutes=30)
        _observe(svc, clock, "m2", "刚开完会，开了30分钟")
        clock.advance(minutes=10)
        _observe(svc, clock, "m3", "有点焦虑")
        clock.advance(minutes=20)
        _observe(svc, clock, "m4", "不焦虑了")

        # Both meeting (completed) and anxious (resolved) are terminal — absent from get_state,
        # but preserved in GET /v1/observations with full details, source_text, and transitions!
        assert svc.get_state("u", category="activity") == []
        assert svc.get_state("u", category="emotion") == []

        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/v1/observations?subject_id=u", timeout=5
        ) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))

        keys = {(r["category"], r["key"], r["status"]) for r in data["records"]}
        assert ("activity", "meeting", "completed") in keys
        assert ("emotion", "anxious", "resolved") in keys
        meeting = next(r for r in data["records"] if r["key"] == "meeting")
        assert meeting["details"]["duration_min"] == 30
        assert meeting["source_text"] == "刚开完会，开了30分钟"
        assert len(meeting["transitions"]) >= 2

        # Daily summary groups by user_day
        assert data["daily_summary"]
        day_bucket = next(iter(data["daily_summary"].values()))
        assert "meeting" in day_bucket["activity"]
        assert "anxious" in day_bucket["emotion"]

        # Category filter via Contract.call
        contract = Contract(svc)
        emo_only = contract.call("user_state.observations", {"subject_id": "u", "category": "emotion"})
        assert all(r["category"] == "emotion" for r in emo_only["records"])
    finally:
        srv.shutdown()
        srv.server_close()
        svc.close()


def test_sqlite_migration_adds_details_json_to_legacy_db(tmp_path):
    db_file = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE ingested_events (
            subject_id TEXT NOT NULL, event_id TEXT NOT NULL, observed_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ingested', created_at TEXT NOT NULL,
            PRIMARY KEY (subject_id, event_id)
        );
        CREATE TABLE observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, subject_id TEXT NOT NULL, event_id TEXT NOT NULL,
            observation_index INTEGER NOT NULL DEFAULT 0, type TEXT NOT NULL, category TEXT NOT NULL DEFAULT '',
            key TEXT NOT NULL DEFAULT '', value TEXT NOT NULL DEFAULT '', source_type TEXT NOT NULL DEFAULT 'conversation',
            source_platform TEXT NOT NULL DEFAULT 'cli', source_session_id TEXT NOT NULL DEFAULT '',
            source_message_id TEXT NOT NULL DEFAULT '', observed_at TEXT NOT NULL,
            certainty TEXT NOT NULL DEFAULT 'confirmed', confidence REAL NOT NULL DEFAULT 1.0,
            raw_payload TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
            UNIQUE (subject_id, event_id, observation_index)
        );
        CREATE TABLE states (
            state_id TEXT PRIMARY KEY, subject_id TEXT NOT NULL, category TEXT NOT NULL DEFAULT '',
            key TEXT NOT NULL DEFAULT '', value TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'created',
            certainty TEXT NOT NULL DEFAULT 'confirmed', valid_from TEXT NOT NULL, valid_until TEXT NOT NULL,
            relevant_until TEXT NOT NULL, followup_relevant INTEGER NOT NULL DEFAULT 0,
            snapshot_priority INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            last_observed_at TEXT NOT NULL
        );
        CREATE TABLE state_transitions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, state_id TEXT NOT NULL, subject_id TEXT NOT NULL,
            from_status TEXT NOT NULL, to_status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
            source_observation_id INTEGER, created_at TEXT NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    store = SQLiteStore(db_file)
    svc = UserStateService(store, persistent_extractor=PersistentExtractor())
    try:
        t = datetime(2026, 12, 14, 7, 0, tzinfo=timezone.utc)
        svc.observe(
            ObserveRequest(
                subject_id="u", event_id="m1", text="有点焦虑",
                source=Source(type="conversation"), observed_at=t,
            )
        )
        st = store.get_state("u", "emotion", "anxious")
        assert st is not None and st.details["intensity"] == "mild"
    finally:
        svc.close()


def test_rejected_activity_and_emotion_return_structured_interception_receipts():
    t = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
    svc, _, _ = _make_service(t)
    try:
        # 1. Pure rejection of meta-talk emotion and question activity -> structured receipt
        res = svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="merge-rej-1",
                text="我做过一个记录心情的App，你问我今天开会了吗？",
                source=Source(type="conversation"),
                observed_at=t,
                observations=[
                    {
                        "type": "emotion",
                        "category": "emotion",
                        "key": "anxious",
                        "value": "mild",
                        "certainty": "confirmed",
                        "time_expression": "now",
                    },
                    {
                        "type": "activity",
                        "category": "activity",
                        "key": "meeting",
                        "value": "in_progress",
                        "certainty": "confirmed",
                        "time_expression": "now",
                    },
                ],
            )
        )
        assert res["receipt"]["outcome"] == "rejected"
        assert res["receipt"]["blocked"] is True
        assert res["receipt"]["rejected"] == 2
        codes = [r["code"] for r in res["rejected_items"]]
        assert codes == ["emotion_guard_rejected", "activity_guard_rejected"]
        assert "已拦截 2/2 项写入" in res["receipt"]["message"]

        # 2. Mixed valid emotion + invalid symptom/sleep -> partial receipt & valid item persisted
        res2 = svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="merge-partial-1",
                text="我有点焦虑，担心明天汇报",
                source=Source(type="conversation"),
                observed_at=t + timedelta(minutes=2),
                observations=[
                    {
                        "type": "emotion",
                        "category": "emotion",
                        "key": "anxious",
                        "value": "mild",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "details": {"trigger": "明天汇报"},
                    },
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "stomach_pain",
                        "value": "active",
                        "certainty": "confirmed",
                        "time_expression": "now",
                    },
                ],
            )
        )
        assert res2["receipt"]["outcome"] == "partial"
        assert res2["receipt"]["accepted"] == 1
        assert res2["receipt"]["rejected"] == 1
        assert res2["rejected_items"][0]["code"] == "symptom_guard_rejected"
        obs_res = svc.get_fine_observations("u", category="emotion")
        assert len(obs_res["records"]) == 1
        assert obs_res["records"][0]["key"] == "anxious"
        assert obs_res["records"][0]["details"]["trigger"] == "明天汇报"
    finally:
        svc.close()


def test_merged_features_coexist_synonym_fine_observation_and_symptom_dedup():
    from statebar_mcp.core.health_sync import HealthSync

    posted = []
    t0 = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
    clock = FixedClock(t0)
    sync = HealthSync(
        url="http://health.test/api/health-webhook",
        token="t",
        subject_id="u",
        post=lambda url, token, body: posted.append((url, body)) or {"ok": True},
    )
    svc = UserStateService(
        SQLiteStore(":memory:"),
        persistent_extractor=PersistentExtractor(),
        health_sync=sync,
        now_fn=clock,
    )
    try:
        # Fast overlay picks up headache; host submits synonym medication (美林 -> 布洛芬),
        # fine-grained activity, and repeats headache within the 5-min dedup window.
        svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="combo-1",
                text="我今天头疼，刚吃了美林，现在在写代码",
                source=Source(type="conversation"),
                observed_at=t0,
            )
        )
        res = svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="combo-1",
                text="我今天头疼，刚吃了美林，现在在写代码",
                source=Source(type="conversation"),
                observed_at=t0,
                observations=[
                    {"type": "dose", "medication": "布洛芬"},
                    {
                        "type": "activity",
                        "category": "activity",
                        "key": "coding",
                        "value": "in_progress",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "details": {"detail": "合流 Statebar 优化"},
                    },
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "headache",
                        "value": "active",
                        "certainty": "confirmed",
                        "time_expression": "now",
                    },
                ],
            )
        )
        assert res["receipt"]["outcome"] == "accepted"
        assert res["receipt"]["blocked"] is False
        assert len(res["reports"]) == 1
        assert res["reports"][0]["medication"] == "布洛芬"

        fine = svc.get_fine_observations("u", category="activity")
        assert len(fine["records"]) == 1
        assert fine["records"][0]["key"] == "coding"
        assert fine["records"][0]["details"]["detail"] == "合流 Statebar 优化"

        # Symptom webhook must only fire once (deduped across fast + host within short window).
        symptom_posts = [b for u, b in posted if u.endswith("symptom-webhook")]
        assert len(symptom_posts) == 1
        assert symptom_posts[0]["symptom"] == "头疼"
    finally:
        svc.close()
