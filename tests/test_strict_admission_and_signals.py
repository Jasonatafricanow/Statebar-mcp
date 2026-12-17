"""Phase 1 regression tests: strict admission ("严进宽出"), TTL hard caps,
natural decay/pruning, purge CLI, and minimal structured /v1/signals API.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from statebar_mcp.core.extractor.persistent import MockExtractor  # noqa: E402
from statebar_mcp.core.models import ObserveRequest, Source  # noqa: E402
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
    clock = FixedClock(start or datetime(2026, 12, 17, 6, 0, tzinfo=timezone.utc))
    store = SQLiteStore(":memory:")
    svc = UserStateService(store, persistent_extractor=MockExtractor(), now_fn=clock)
    return svc, store, clock


# ---------------------------------------------------------------------------
# Slice 1: Strict Admission ("严进宽出") — never hallucinate / mis-map keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,bad_key",
    [
        ("我今天腿疼", "headache"),
        ("我今天腿疼", "migraine"),
        ("我今天腿疼", "neck_pain"),
        ("我今天腿疼", "fever"),
        ("我今天腿疼", "chest_pain"),
        ("我今天腿疼", "brain_pain"),
        ("我胃疼得难受", "toothache"),
        ("我胃疼得难受", "cough"),
        ("我发烧了", "headache"),
        ("我发烧了", "diarrhea"),
    ],
)
def test_symptom_key_mismatch_strictly_rejected(text: str, bad_key: str):
    """Saying '腿疼' must NEVER admit 'headache', 'migraine', 'fever', or any wrong key."""
    svc, store, clock = _make_service()
    try:
        res = svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id=f"sym-{bad_key}",
                text=text,
                source=Source(type="conversation", platform="telegram"),
                observed_at=clock(),
                observations=[
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": bad_key,
                        "value": "active",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": text,
                    }
                ],
            )
        )
        assert res["host_rejected"] == 1
        assert store.get_state("u", "health", bad_key) is None
    finally:
        svc.close()


def test_matching_non_body_symptom_is_admitted():
    """Valid matching non-body symptom (e.g. '我发烧了' -> fever, '我偏头痛' -> migraine) passes."""
    svc, store, clock = _make_service()
    try:
        r1 = svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="sym-ok-1",
                text="我今天有点发烧，还咳嗽",
                source=Source(type="conversation", platform="telegram"),
                observed_at=clock(),
                observations=[
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "fever",
                        "value": "active",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": "我今天有点发烧，还咳嗽",
                    },
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "cough",
                        "value": "active",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": "我今天有点发烧，还咳嗽",
                    },
                ],
            )
        )
        assert r1["host_rejected"] == 0
        assert store.get_state("u", "health", "fever") is not None
        assert store.get_state("u", "health", "cough") is not None
    finally:
        svc.close()


def test_common_symptom_keys_and_llm_aliases_admitted_while_media_clarity_rejected():
    """Regression: LLM synonym keys like runny_nose, cold_symptoms, groggy, skin_itching
    must be admitted on grounded Chinese self-reports, while photo-clarity phrases and
    mismatched/negated/third-person statements remain strictly rejected."""
    svc, store, clock = _make_service()
    try:
        msg = "可不怎么样，昨天晚上有点感冒的感觉轻微流鼻涕，然后刚刚和直接被叫醒似的，有点不清晰"
        r1 = svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="sym-cold-1",
                text=msg,
                source=Source(type="conversation", platform="telegram"),
                observed_at=clock(),
                observations=[
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "runny_nose",
                        "value": "mild",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": "昨天晚上有点感冒的感觉轻微流鼻涕",
                    },
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "cold_symptoms",
                        "value": "mild",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": "昨天晚上有点感冒的感觉轻微流鼻涕",
                    },
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "groggy",
                        "value": "mild",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": "刚刚和直接被叫醒似的，有点不清晰",
                    },
                ],
            )
        )
        assert r1["host_rejected"] == 0
        assert store.get_state("u", "health", "runny_nose") is not None
        assert store.get_state("u", "health", "cold_symptoms") is not None
        assert store.get_state("u", "health", "groggy") is not None

        r2 = svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="sym-itch-1",
                text="今天浑身刺挠，还打喷嚏",
                source=Source(type="conversation", platform="telegram"),
                observed_at=clock(),
                observations=[
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "skin_itching",
                        "value": "active",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": "今天浑身刺挠",
                    },
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "sneezing",
                        "value": "active",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": "还打喷嚏",
                    },
                ],
            )
        )
        assert r2["host_rejected"] == 0
        assert store.get_state("u", "health", "skin_itching") is not None
        assert store.get_state("u", "health", "sneezing") is not None

        # Media-clarity false positive, mismatch, and negation must still be rejected.
        r_bad = svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="sym-bad-1",
                text="这张照片有点不清晰，不过我今天不流鼻涕了",
                source=Source(type="conversation", platform="telegram"),
                observed_at=clock(),
                observations=[
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "groggy",
                        "value": "mild",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": "这张照片有点不清晰",
                    },
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "runny_nose",
                        "value": "mild",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": "不过我今天不流鼻涕了",
                    },
                    {
                        "type": "symptom",
                        "category": "health",
                        "key": "diarrhea",
                        "value": "mild",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": "这张照片有点不清晰",
                    },
                ],
            )
        )
        assert r_bad["host_rejected"] == 3
    finally:
        svc.close()


@pytest.mark.parametrize(
    "text,bad_key",
    [
        ("今天挺开心的", "sad"),
        ("今天挺开心的", "anxious"),
        ("今天挺开心的", "angry"),
        ("我今天不开心", "happy"),
        ("有点焦虑", "happy"),
        ("有点焦虑", "lonely"),
        ("有点焦虑", "euphoric"),
    ],
)
def test_emotion_key_mismatch_strictly_rejected(text: str, bad_key: str):
    """Saying '开心' must never admit 'sad'/'anxious', and '不开心' must never admit 'happy'."""
    svc, store, clock = _make_service()
    try:
        res = svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id=f"emo-{bad_key}",
                text=text,
                source=Source(type="conversation", platform="telegram"),
                observed_at=clock(),
                observations=[
                    {
                        "type": "emotion",
                        "category": "emotion",
                        "key": bad_key,
                        "value": "moderate",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": text,
                    }
                ],
            )
        )
        assert res["host_rejected"] == 1
        assert store.get_state("u", "emotion", bad_key) is None
    finally:
        svc.close()


@pytest.mark.parametrize(
    "text,bad_key",
    [
        ("今天天气真不错", "meeting"),
        ("今天天气真不错", "swimming"),
        ("今天天气真不错", "yoga"),
        ("我在写代码", "driving"),
        ("刚开完会", "cooking"),
    ],
)
def test_activity_key_mismatch_strictly_rejected(text: str, bad_key: str):
    """Unrelated text must never admit fabricated activity keys."""
    svc, store, clock = _make_service()
    try:
        res = svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id=f"act-{bad_key}",
                text=text,
                source=Source(type="conversation", platform="telegram"),
                observed_at=clock(),
                observations=[
                    {
                        "type": "activity",
                        "category": "activity",
                        "key": bad_key,
                        "value": "in_progress",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": text,
                    }
                ],
            )
        )
        assert res["host_rejected"] == 1
        assert store.get_state("u", "activity", bad_key) is None
    finally:
        svc.close()


def test_matching_synonym_activity_is_admitted():
    """Workout colloquialism synonym ('我在练瑜伽' -> key='yoga') still passes."""
    svc, store, clock = _make_service()
    try:
        res = svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="act-yoga-ok",
                text="我正在练瑜伽",
                source=Source(type="conversation", platform="telegram"),
                observed_at=clock(),
                observations=[
                    {
                        "type": "activity",
                        "category": "activity",
                        "key": "yoga",
                        "value": "in_progress",
                        "certainty": "confirmed",
                        "time_expression": "now",
                        "raw_payload": "我正在练瑜伽",
                    }
                ],
            )
        )
        assert res["host_rejected"] == 0
        assert store.get_state("u", "activity", "yoga") is not None
    finally:
        svc.close()


# ---------------------------------------------------------------------------
# Slice 2: TTL hard caps, natural decay/pruning, and purge CLI
# ---------------------------------------------------------------------------


def test_ttl_hard_cap_expires_immortal_legacy_state_on_read():
    """A legacy/corrupted DB row with a 10-year valid_until must still expire by category cap."""
    from statebar_mcp.core import lifecycle
    from statebar_mcp.core.models import Certainty, State, StateStatus

    svc, store, clock = _make_service()
    try:
        t0 = clock()
        immortal = State(
            subject_id="u",
            category="health",
            key="headache",
            value="active",
            status=StateStatus.ACTIVE,
            certainty=Certainty.CONFIRMED,
            valid_from=t0,
            valid_until=t0 + timedelta(days=3650),
            relevant_until=t0 + timedelta(days=3650),
            followup_relevant=True,
            snapshot_priority=3,
            created_at=t0,
            updated_at=t0,
            last_observed_at=t0,
            last_observation_key="legacy-dev:0",
        )
        store.insert_state(immortal)

        # Within cap (5h): still visible
        clock.advance(hours=5)
        assert "headache" in svc.get_snapshot("u").text

        # Past hard health cap (6h + 5m): lazily expired despite 10-year valid_until!
        clock.advance(hours=1, minutes=5)
        assert "headache" not in svc.get_snapshot("u").text
        st = store.get_state("u", "health", "headache")
        assert st is not None and st.status == StateStatus.EXPIRED
        assert st.valid_until <= t0 + timedelta(hours=lifecycle.max_ttl_hours("health", "headache"))
    finally:
        svc.close()


def test_prune_expired_removes_aged_terminal_states_and_observations():
    """Aged expired states & old observations are physically pruned; fresh active states stay."""
    svc, store, clock = _make_service()
    try:
        svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="old-ev",
                text="我今天头疼得厉害",
                source=Source(type="conversation", platform="telegram"),
                observed_at=clock(),
            )
        )
        assert store.get_state("u", "health", "headache") is not None

        # Expire the state after 6h
        clock.advance(hours=7)
        svc.get_snapshot("u")
        assert store.get_state("u", "health", "headache").status == "expired"

        # Advance 10 days -> terminal state (>7d) is pruned, recent observation (<30d) remains
        clock.advance(days=10)
        p1 = svc.prune_expired(state_retention_days=7, observation_retention_days=30)
        assert p1["states"] >= 1
        assert store.get_state("u", "health", "headache") is None

        # Add a fresh active state, advance 25 more days -> old obs (>30d) pruned, fresh stays if within window
        clock.advance(days=25)
        svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="fresh-ev",
                text="我在开会",
                source=Source(type="conversation", platform="telegram"),
                observed_at=clock(),
            )
        )
        p2 = svc.prune_expired(state_retention_days=7, observation_retention_days=30)
        assert p2["observations"] >= 1
        assert store.get_state("u", "activity", "meeting") is not None
    finally:
        svc.close()


def test_purge_dry_run_and_apply_filters_dev_dummy_data(tmp_path):
    """purge defaults to dry-run; --apply removes matched dev/test records while keeping real data."""
    import json
    from statebar_mcp.cli import main as cli_main

    db_file = tmp_path / "statebar.db"
    store = SQLiteStore(db_file)
    clock = FixedClock(datetime(2026, 12, 17, 6, 0, tzinfo=timezone.utc))
    svc = UserStateService(store, persistent_extractor=MockExtractor(), now_fn=clock)
    try:
        # Dev dummy event
        svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="dev-seed-1",
                text="我今天头疼得厉害",
                source=Source(type="conversation", platform="dev"),
                observed_at=clock(),
            )
        )
        # Real user event
        clock.advance(minutes=10)
        svc.observe(
            ObserveRequest(
                subject_id="u",
                event_id="tg-real-1",
                text="我在开会",
                source=Source(type="conversation", platform="telegram"),
                observed_at=clock(),
            )
        )
    finally:
        svc.close()

    # Dry-run via CLI does NOT delete
    rc1 = cli_main(["--db", str(db_file), "purge", "--event-prefix", "dev-"])
    assert rc1 == 0
    s_check = SQLiteStore(db_file)
    try:
        assert s_check.get_state("u", "health", "headache") is not None
        assert s_check.get_state("u", "activity", "meeting") is not None
    finally:
        s_check.close()

    # Apply via CLI deletes ONLY dev-* records
    rc2 = cli_main(["--db", str(db_file), "purge", "--event-prefix", "dev-", "--apply"])
    assert rc2 == 0
    s_after = SQLiteStore(db_file)
    try:
        assert s_after.get_state("u", "health", "headache") is None
        assert s_after.get_state("u", "activity", "meeting") is not None
        # Ensure json dump still valid
        remaining_keys = {st.key for st in s_after.get_states("u")}
        assert remaining_keys == {"meeting", "awake"}
        assert len(json.loads(s_after.dump_json())["states"]) == 2
    finally:
        s_after.close()


# ---------------------------------------------------------------------------
# Slice 3: Minimal structured POST /v1/signals API for HomeHub / External Bus
# ---------------------------------------------------------------------------


def test_signals_api_workbench_human_idempotency_ttl_and_out_of_order_guard():
    """POST /v1/signals accepts trusted probe telemetry, honors ttl_seconds,
    is idempotent, rejects headless_agent, and enforces timestamp ordering."""
    import json
    import threading
    import urllib.error
    import urllib.request
    from statebar_mcp.transports.rest import create_server

    svc, store, clock = _make_service()
    server = create_server(svc, host="127.0.0.1", port=0, auth_token="secret-bus-token")
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    def _post(path: str, body: dict, token: str = "secret-bus-token"):
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                **({"Authorization": f"Bearer {token}"} if token else {}),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    try:
        t0 = clock()
        # 1. Missing token -> 401
        code_unauth, _ = _post(
            "/v1/signals",
            {
                "subject_id": "u",
                "event_id": "sig-unauth",
                "probe_id": "bus-1",
                "probe_kind": "workbench_human",
                "observed_at": t0.isoformat(),
                "signals": [{"category": "sleep", "key": "awake"}],
            },
            token="",
        )
        assert code_unauth == 401

        # 2. Headless agent probe_kind -> rejected 400
        code_bad, body_bad = _post(
            "/v1/signals",
            {
                "subject_id": "u",
                "event_id": "sig-headless",
                "probe_id": "wake-runner-1",
                "probe_kind": "headless_agent",
                "observed_at": t0.isoformat(),
                "signals": [{"category": "sleep", "key": "awake"}],
            },
        )
        assert code_bad == 400
        assert "probe_kind" in body_bad.get("error", "")

        # 3. Valid workbench_human signal -> awake + coding(focus_title) with 30m TTL
        payload = {
            "subject_id": "u",
            "event_id": "sig-wb-1",
            "probe_id": "homehub-bus-1",
            "probe_kind": "workbench_human",
            "observed_at": t0.isoformat(),
            "signals": [
                {"category": "sleep", "key": "awake", "ttl_seconds": 3600},
                {
                    "category": "activity",
                    "key": "coding",
                    "status": "in_progress",
                    "ttl_seconds": 1800,
                    "meta": {"focus_title": "Phase 1 Statebar"},
                },
            ],
        }
        code_ok, res_ok = _post("/v1/signals", payload)
        assert code_ok == 200
        assert res_ok["status"] == "accepted"
        assert res_ok["accepted"] == 2
        assert res_ok["rejected"] == 0

        snap_text = svc.get_snapshot("u").text
        assert "awake" in snap_text
        assert "coding: in progress (Phase 1 Statebar)" in snap_text

        # 4. Idempotent replay -> duplicate
        code_dup, res_dup = _post("/v1/signals", payload)
        assert code_dup == 200
        assert res_dup["status"] == "duplicate"

        # 5. Short probe TTL (1800s = 30m) expires naturally at 31m
        clock.advance(minutes=31)
        assert "coding" not in svc.get_snapshot("u").text
        assert store.get_state("u", "activity", "coding").status == "expired"

        # 6. Newer wearable health_device sleeping supersedes awake; older workbench_human cannot roll it back
        t_sleep = clock()
        code_sl, res_sl = _post(
            "/v1/signals",
            {
                "subject_id": "u",
                "event_id": "sig-band-sleep",
                "probe_id": "miband-11",
                "probe_kind": "health_device",
                "observed_at": t_sleep.isoformat(),
                "signals": [{"category": "sleep", "key": "sleeping", "ttl_seconds": 9999999}],
            },
        )
        assert code_sl == 200 and res_sl["accepted"] == 1
        st_sleep = store.get_state("u", "sleep", "sleeping")
        assert st_sleep is not None and st_sleep.status == "active"
        # Excessive ttl_seconds was clamped to sleep TTL (12h <= 14h hard ceiling)
        assert st_sleep.valid_until == t_sleep + timedelta(hours=12)

        # Delayed/older workbench_human awake signal (5 min earlier) must NOT roll back sleeping
        code_old, _ = _post(
            "/v1/signals",
            {
                "subject_id": "u",
                "event_id": "sig-wb-delayed",
                "probe_id": "homehub-bus-1",
                "probe_kind": "workbench_human",
                "observed_at": (t_sleep - timedelta(minutes=5)).isoformat(),
                "signals": [{"category": "sleep", "key": "awake"}],
            },
        )
        assert code_old == 200
        assert store.get_state("u", "sleep", "sleeping").status == "active"
    finally:
        server.shutdown()
        server.server_close()
        svc.close()
