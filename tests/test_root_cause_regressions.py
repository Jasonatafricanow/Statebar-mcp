"""Root-cause regression tests for SB-A1..A3, SB-B1..B2, and SB-C1."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from statebar_mcp.core import lifecycle, reports, sleep_episodes  # noqa: E402
from statebar_mcp.core.extractor.persistent import PersistentExtractor  # noqa: E402
from statebar_mcp.core.health_sync import HealthSync  # noqa: E402
from statebar_mcp.core.models import (  # noqa: E402
    Certainty,
    IntentAction,
    Observation,
    ObservationType,
    ObserveRequest,
    Source,
    StateStatus,
    TransitionIntent,
    statebar_tz,
)
from statebar_mcp.core.service import UserStateService  # noqa: E402
from statebar_mcp.core.state_rules import SYMPTOM_LIFECYCLE, validate_transition  # noqa: E402
from statebar_mcp.core.store import MAX_SYNC_ATTEMPTS, SQLiteStore  # noqa: E402
from statebar_mcp.transports.contract import TOOLS, Contract  # noqa: E402
from statebar_mcp.transports.rest import create_server  # noqa: E402


class _ManualClock:
    def __init__(self, start: datetime):
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> datetime:
        self.current = self.current + timedelta(seconds=seconds)
        return self.current


def _start_toggle_webhook():
    state = {"online": False, "calls": []}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            state["calls"].append((self.path, body))
            if not state["online"]:
                raw = json.dumps({"ok": False, "error": "downstream offline"}).encode("utf-8")
                self.send_response(503)
            else:
                raw = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, state


def test_sb_a1_dead_letter_prevents_head_of_line_deadlock_and_retry_dead_recovers():
    store = SQLiteStore(":memory:")
    online = False
    delivered_sleep: list[str] = []
    delivered_reports: list[str] = []

    def post(url: str, _token: str, body: dict[str, Any]) -> dict[str, Any]:
        if not online:
            raise RuntimeError("HTTP 503: temporary outage")
        if url.endswith("/api/health-webhook"):
            delivered_sleep.append(body["sourceEventId"])
        else:
            delivered_reports.append(body["sourceEventId"])
        return {"ok": True}

    sync = HealthSync(url="http://127.0.0.1:9/api/health-webhook", token="tok", subject_id="u1", post=post)
    service = UserStateService(store, persistent_extractor=PersistentExtractor(), health_sync=sync)
    try:
        # Queue 10 sleep days and 20 reports, then exhaust all MAX_SYNC_ATTEMPTS
        for day in range(1, 11):
            wdate = f"2026-12-{day:02d}"
            store.queue_sleep_sync(
                "u1",
                wdate,
                {"sleepHours": 7.0, "measuredAt": f"{wdate}T07:30:00+08:00", "sourceEventId": f"slp-{day}"},
            )
        base_dt = datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc)
        for i in range(20):
            store.insert_report(
                SimpleNamespace(
                    report_id=f"rep-{i:02d}",
                    subject_id="u1",
                    kind="workout",
                    event_id=f"ev-{i:02d}",
                    index=0,
                    at=base_dt + timedelta(minutes=i),
                    payload={"activity": "跑步", "date": "2026-12-10", "duration_min": 20},
                    source_text="跑步20分钟",
                    source_message_id="",
                )
            )

        for _ in range(MAX_SYNC_ATTEMPTS):
            assert sync.flush(store, limit=10) == {"configured": True, "sent": 0, "failed": 10}
            assert sync.flush_reports(store, limit=20) == {"configured": True, "sent": 0, "failed": 20}

        # Every exhausted row is now marked 'dead' and excluded from pending queries
        assert all(r["status"] == "dead" for r in store.get_sleep_sync("u1"))
        assert all(r["sync_status"] == "dead" for r in store.get_reports("u1"))
        assert store.get_sleep_sync("u1", pending_only=True, limit=10) == []
        assert store.get_reports("u1", pending_only=True, limit=20) == []

        # Day 11 and Report 21 arrive after recovery and MUST NOT be blocked by the 10/20 dead rows
        online = True
        store.queue_sleep_sync(
            "u1",
            "2026-12-11",
            {"sleepHours": 8.0, "measuredAt": "2026-12-11T07:30:00+08:00", "sourceEventId": "slp-11"},
        )
        store.insert_report(
            SimpleNamespace(
                report_id="rep-21",
                subject_id="u1",
                kind="workout",
                event_id="ev-21",
                index=0,
                at=base_dt + timedelta(hours=2),
                payload={"activity": "游泳", "date": "2026-12-11", "duration_min": 30},
                source_text="游泳30分钟",
                source_message_id="",
            )
        )
        assert sync.flush(store, limit=10) == {"configured": True, "sent": 1, "failed": 0}
        assert sync.flush_reports(store, limit=20) == {"configured": True, "sent": 1, "failed": 0}
        assert delivered_sleep == ["slp-11"]
        assert delivered_reports == ["statebar:rep-21"]

        # Manual retry_dead resets dead rows and delivers all 10 + 20 historical items
        recovered = service.flush_health_sync(retry_dead=True, sleep_limit=50, report_limit=50)
        assert recovered["reset_dead"] == {"sleep_sync": 10, "life_reports": 20}
        assert recovered["sleep"]["sent"] == 10
        assert recovered["reports"]["sent"] == 20
    finally:
        service.close()


def test_sb_a1_subject_dedup_and_throttled_recovery_on_observe_startup_rest_and_cli(tmp_path):
    srv, state = _start_toggle_webhook()
    port = srv.server_address[1]
    webhook_url = f"http://127.0.0.1:{port}/api/health-webhook"
    db_file = tmp_path / "outbox_recovery.db"
    clock = _ManualClock(datetime(2026, 12, 20, 2, 0, tzinfo=timezone.utc))

    # Overlapping subject_id="dad" + members={"dad": "dad", "mom": "mom"} with empty member_id
    sync = HealthSync(
        url=webhook_url,
        token="secret",
        subject_id="dad",
        member_id="",
        members={"dad": "dad", "mom": "mom"},
    )
    assert sync.targets() == ["dad", "mom"]
    assert sync.member_of("dad") == "dad"
    assert sync.member_of("mom") == "mom"

    service = UserStateService(
        SQLiteStore(db_file),
        persistent_extractor=PersistentExtractor(),
        now_fn=clock,
        health_sync=sync,
        auto_flush_interval_s=60.0,
    )
    try:
        # 1. Downstream offline: observe symptom + sleep
        service.observe(
            ObserveRequest(
                subject_id="dad",
                event_id="e1",
                text="我今天头疼得厉害",
                source=Source(type="conversation"),
                observed_at=clock(),
            )
        )
        service.store.queue_sleep_sync(
            "dad",
            "2026-12-20",
            {"sleepHours": 7.2, "measuredAt": "2026-12-20T07:20:00+08:00", "sourceEventId": "slp-dad-1"},
        )
        calls_after_offline = len(state["calls"])
        assert calls_after_offline == 1  # single symptom attempt, NOT double-sent for "dad"
        assert state["calls"][0][1]["memberId"] == "dad"

        # 2. Within 60s throttle window: repeated symptom (deduped) + routine chat make 0 extra HTTP attempts
        clock.advance(15)
        service.observe(
            ObserveRequest(
                subject_id="dad",
                event_id="e2",
                text="我今天头疼得厉害",
                source=Source(type="conversation"),
                observed_at=clock(),
            )
        )
        service.observe(
            ObserveRequest(
                subject_id="dad",
                event_id="e3",
                text="先看会儿书",
                source=Source(type="conversation"),
                observed_at=clock(),
            )
        )
        assert len(state["calls"]) == calls_after_offline

        # 3. After 60s and downstream recovery: a routine non-health observe auto-flushes BOTH queues!
        state["online"] = True
        clock.advance(50)
        service.observe(
            ObserveRequest(
                subject_id="dad",
                event_id="e4",
                text="下午去开会",
                source=Source(type="conversation"),
                observed_at=clock(),
            )
        )
        assert service.store.get_sleep_sync("dad", pending_only=True) == []
        assert service.store.get_reports("dad", pending_only=True) == []
        paths_hit = [p for p, _ in state["calls"][calls_after_offline:]]
        assert "/api/health-webhook" in paths_hit
        assert "/api/symptom-webhook" in paths_hit

        # 4. Queue another item while offline, close service, bring server online -> cold restart flushes on startup!
        state["online"] = False
        service.store.queue_sleep_sync(
            "mom",
            "2026-12-20",
            {"sleepHours": 8.1, "measuredAt": "2026-12-20T08:00:00+08:00", "sourceEventId": "slp-mom-1"},
        )
    finally:
        service.close()

    state["online"] = True
    restarted = UserStateService(
        SQLiteStore(db_file),
        persistent_extractor=PersistentExtractor(),
        health_sync=sync,
    )
    rest_srv = create_server(restarted, "127.0.0.1", 0)
    rest_port = rest_srv.server_address[1]
    threading.Thread(target=rest_srv.serve_forever, daemon=True).start()
    try:
        assert restarted.store.get_sleep_sync("mom", pending_only=True) == []

        # 5. Test POST /v1/flush REST endpoint (strict application/json)
        restarted.store.queue_sleep_sync(
            "dad",
            "2026-12-19",
            {"sleepHours": 6.8, "measuredAt": "2026-12-19T07:00:00+08:00", "sourceEventId": "slp-rest-1"},
        )
        req = urllib.request.Request(
            f"http://127.0.0.1:{rest_port}/v1/flush",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            flush_out = json.loads(resp.read().decode("utf-8"))
        assert resp.status == 200
        assert flush_out["sleep"]["sent"] == 1
    finally:
        rest_srv.shutdown()
        rest_srv.server_close()
        restarted.close()

    # 6. Test `statebar-mcp flush` CLI subcommand
    s2 = SQLiteStore(db_file)
    s2.queue_sleep_sync(
        "dad",
        "2026-12-18",
        {"sleepHours": 7.4, "measuredAt": "2026-12-18T07:10:00+08:00", "sourceEventId": "slp-cli-1"},
    )
    s2.close()
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "STATEBAR_HEALTH_WEBHOOK_URL": webhook_url,
        "STATEBAR_HEALTH_WEBHOOK_TOKEN": "secret",
        "STATEBAR_HEALTH_SUBJECT": "dad",
        "STATEBAR_HEALTH_MEMBERS": json.dumps({"dad": "dad", "mom": "mom"}),
    }
    cli_res = subprocess.run(
        [sys.executable, "-m", "statebar_mcp", "--db", str(db_file), "flush"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=str(ROOT),
        timeout=20,
    )
    srv.shutdown()
    srv.server_close()
    assert cli_res.returncode == 0, cli_res.stderr
    cli_payload = json.loads(cli_res.stdout)
    assert cli_payload["sleep"]["sent"] == 1


def test_sb_a2_filtered_purge_cleans_sleep_sync_alongside_episodes_and_reports():
    store = SQLiteStore(":memory:")
    service = UserStateService(
        store,
        persistent_extractor=PersistentExtractor(),
        health_sync=HealthSync(url="http://127.0.0.1:9/api/health-webhook", token="tok", subject_id="dev_u"),
    )
    try:
        t = datetime(2026, 12, 21, 2, 0, tzinfo=timezone.utc)
        service.observe(
            ObserveRequest(
                subject_id="dev_u",
                event_id="dev-1",
                text="昨晚十一点睡的，早上七点醒了",
                source=Source(type="conversation"),
                observed_at=t,
                observations=[
                    {
                        "type": "sleep_episode",
                        "start": "2026-12-20T23:00:00+08:00",
                        "end": "2026-12-21T07:00:00+08:00",
                    }
                ],
            )
        )
        store.queue_sleep_sync(
            "real_u",
            "2026-12-21",
            {"sleepHours": 7.5, "measuredAt": "2026-12-21T07:30:00+08:00", "sourceEventId": "keep-1"},
        )
        assert len(store.get_sleep_sync("dev_u")) == 1

        preview = service.purge(
            subject_id="dev_u",
            include_sleep_and_reports=True,
            dry_run=True,
        )
        assert preview["matched"]["sleep_episodes"] == 1
        assert preview["matched"]["sleep_sync"] == 1
        assert len(store.get_sleep_sync("dev_u")) == 1

        applied = service.purge(
            subject_id="dev_u",
            include_sleep_and_reports=True,
            dry_run=False,
        )
        assert applied["matched"]["sleep_sync"] == 1
        assert store.get_sleep_sync("dev_u") == []
        assert service.get_sleep("dev_u")["health_sync"]["rows"] == []
        assert len(store.get_sleep_sync("real_u")) == 1
    finally:
        service.close()


def test_sb_a3_symptom_lifecycle_allows_expire_and_supersede():
    assert StateStatus.EXPIRED in SYMPTOM_LIFECYCLE
    assert StateStatus.SUPERSEDED in SYMPTOM_LIFECYCLE

    store = SQLiteStore(":memory:")
    t0 = datetime(2026, 12, 22, 8, 0, tzinfo=timezone.utc)
    service = UserStateService(store, persistent_extractor=PersistentExtractor(), now_fn=lambda: t0)
    try:
        service.observe(
            ObserveRequest(
                subject_id="u",
                event_id="s1",
                text="我头疼",
                source=Source(type="conversation"),
                observed_at=t0,
            )
        )
        st = store.get_state("u", "health", "headache")
        assert st is not None and st.status == StateStatus.ACTIVE
        assert validate_transition(st, StateStatus.EXPIRED) is True
        assert validate_transition(st, StateStatus.SUPERSEDED) is True

        # Execute explicit EXPIRE intent through Reconciler._execute_intents
        obs_exp = Observation(
            subject_id="u",
            event_id="s2",
            observation_index=0,
            type=ObservationType.STATE,
            category="health",
            key="headache",
            value="expired",
            certainty=Certainty.CONFIRMED,
            source=Source(type="system"),
            observed_at=t0 + timedelta(hours=1),
        )
        store.insert_observations([obs_exp])
        intent = TransitionIntent(
            action=IntentAction.EXPIRE,
            target_state_id=st.state_id,
            target_category="health",
            target_key="headache",
            reason="symptom_ttl_expired",
        )
        changed = service.reconciler._execute_intents(obs_exp, [st], [intent])
        assert len(changed) == 1 and changed[0].status == StateStatus.EXPIRED
    finally:
        service.close()


def test_sb_b1_b2_c1_unified_timezone_mcp_tools_and_busy_timeout(monkeypatch):
    # SB-C1: SQLite busy_timeout == 5000ms and Dockerfile sets TZ & STATEBAR_TIMEZONE
    store = SQLiteStore(":memory:")
    try:
        timeout_ms = store._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert timeout_ms == 5000
    finally:
        store.close()

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "TZ=Asia/Shanghai" in dockerfile
    assert "STATEBAR_TIMEZONE=Asia/Shanghai" in dockerfile

    # SB-B1: Switching STATEBAR_TIMEZONE aligns snapshot, lifecycle, sleep, reports, and observations
    # At 2026-12-28T22:30:00Z -> UTC is 2026-12-28 22:30, Asia/Shanghai is 2026-12-29 06:30
    anchor = datetime(2026, 12, 28, 22, 30, tzinfo=timezone.utc)

    monkeypatch.setenv("STATEBAR_TIMEZONE", "UTC")
    assert str(statebar_tz()) == "UTC"
    _, end_utc = lifecycle._day_bounds(anchor)
    assert end_utc.date().isoformat() == "2026-12-28"
    rep_utc, err_utc = reports.validate_detailed(
        {"type": "workout", "activity": "跑步", "duration_min": 30},
        subject_id="u",
        event_id="w-utc",
        index=0,
        text="跑步30分钟",
        observed_at=anchor,
    )
    assert err_utc is None and rep_utc.payload["date"] == "2026-12-28"

    monkeypatch.setenv("STATEBAR_TIMEZONE", "Asia/Shanghai")
    _, end_sh = lifecycle._day_bounds(anchor)
    assert end_sh.astimezone(statebar_tz()).date().isoformat() == "2026-12-29"
    rep_sh, err_sh = reports.validate_detailed(
        {"type": "workout", "activity": "跑步", "duration_min": 30},
        subject_id="u",
        event_id="w-sh",
        index=0,
        text="跑步30分钟",
        observed_at=anchor,
    )
    assert err_sh is None and rep_sh.payload["date"] == "2026-12-29"
    ep_sh, ep_err = sleep_episodes.validate_episode_detailed(
        {"type": "sleep_episode", "duration_min": 420, "wake_date": "2026-12-29"},
        subject_id="u",
        event_id="slp-sh",
        index=0,
        text="昨晚睡了7个小时",
        observed_at=anchor,
    )
    assert ep_err is None and ep_sh.offset_min == 480

    # SB-B2: TOOLS exports all 7 tools including user_state.observations & user_state.sleep
    tool_names = [t["name"] for t in TOOLS]
    assert "user_state.observations" in tool_names
    assert "user_state.sleep" in tool_names
    svc = UserStateService(SQLiteStore(":memory:"), persistent_extractor=PersistentExtractor(), now_fn=lambda: anchor)
    try:
        contract = Contract(svc)
        contract.call(
            "user_state.observe",
            {
                "subject_id": "u",
                "event_id": "m1",
                "text": "睡了7个小时",
                "observed_at": anchor.isoformat(),
                "observations": [{"type": "sleep_episode", "duration_min": 420, "wake_date": "2026-12-29"}],
            },
        )
        obs_out = contract.call("user_state.observations", {"subject_id": "u", "since": "2026-12-29"})
        assert obs_out["subject_id"] == "u"
        slp_out = contract.call("user_state.sleep", {"subject_id": "u"})
        assert slp_out["daily_minutes"]["2026-12-29"] == 420
    finally:
        svc.close()
