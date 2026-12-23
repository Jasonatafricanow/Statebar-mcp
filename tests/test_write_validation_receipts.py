"""Regression tests for relaxed write validation (synonym normalization, explicit
screenshot values) and structured interception receipts (never silently drop)."""

from __future__ import annotations

import json
import sys
import threading
import typing
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from statebar_mcp.core.extractor.persistent import PersistentExtractor  # noqa: E402
from statebar_mcp.core.family import parse_members  # noqa: E402
from statebar_mcp.core.health_sync import HealthSync  # noqa: E402
from statebar_mcp.core.models import ObserveRequest, Source  # noqa: E402
from statebar_mcp.core.service import UserStateService  # noqa: E402
from statebar_mcp.core.store import SQLiteStore  # noqa: E402
from statebar_mcp.core.synonyms import parse_alias_groups  # noqa: E402
from statebar_mcp.transports.contract import Contract, ContractError  # noqa: E402
from statebar_mcp.transports.rest import create_server  # noqa: E402

CN = timezone(timedelta(hours=8))
SUBJECT = "user-001"
FAMILY = {"members": [{"subject_id": "kid", "name": "娃", "aliases": ["娃", "宝宝"]}]}


def at(text_time: str) -> datetime:
    return datetime.fromisoformat(text_time).replace(tzinfo=CN)


@pytest.fixture
def svc():
    posted = []
    sync = HealthSync(
        url="http://health.test/api/health-webhook",
        token="t",
        subject_id=SUBJECT,
        members={"kid": "kid"},
        post=lambda url, token, body: posted.append((url, body)) or {"ok": True},
    )
    service = UserStateService(
        SQLiteStore(":memory:"),
        persistent_extractor=PersistentExtractor(),
        health_sync=sync,
        family_members=parse_members(FAMILY),
    )
    yield service, posted
    service.close()


def host_observe(service, event_id, text, when, observations, **kwargs):
    source = kwargs.pop("source", Source(type="conversation"))
    req = ObserveRequest(
        subject_id=SUBJECT,
        event_id=event_id,
        text=text,
        source=source,
        observed_at=when,
        observations=observations,
        **kwargs,
    )
    return service.observe(req)


# ---------------------------------------------------------------------------
# 1. Synonym normalization (medication aliases & workout colloquialisms)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,med",
    [
        ("宝宝发烧了，八点喂了美林5ml", "布洛芬"),
        ("刚给娃喂了美林", "布洛芬混悬液"),
        ("刚吃了布洛芬", "美林（布洛芬）"),
        ("刚吃了泰诺林", "对乙酰氨基酚"),
        ("喝了袋999", "999感冒灵颗粒"),
        ("刚吃了颗维c", "维生素C"),
        ("吃了思密达", "蒙脱石散"),
        ("吃了莲花清瘟", "连花清瘟胶囊"),
        ("刚吃了退烧药", "退热药"),
    ],
)
def test_medication_synonym_normalization_accepted(svc, text, med):
    service, posted = svc
    r = host_observe(
        service,
        f"med-{med}-{text[:4]}",
        text,
        at("2026-11-20T09:00"),
        [{"type": "dose", "medication": med}],
    )
    assert r["reports_rejected"] == []
    assert r["receipt"]["outcome"] == "accepted"
    assert r["receipt"]["blocked"] is False
    assert len(r["reports"]) == 1 and r["reports"][0]["medication"] == med
    assert any(u.endswith("dose-webhook") and b["medication"] == med for u, b in posted)


@pytest.mark.parametrize(
    "text,med",
    [
        ("刚吃了药", "布洛芬"),
        ("刚吃了退烧药", "布洛芬"),  # must not guess active ingredient from generic category
        ("刚吃了退烧药", "对乙酰氨基酚"),
        ("checked service status", "维生素C"),  # ASCII boundary: "vc" must not match "service"
    ],
)
def test_unsaid_or_ambiguous_medication_still_rejected_with_receipt(svc, text, med):
    service, _ = svc
    r = host_observe(
        service,
        f"med-bad-{med}-{text[:4]}",
        text,
        at("2026-11-20T09:00"),
        [{"type": "dose", "medication": med}],
    )
    assert r["reports"] == []
    assert r["receipt"]["outcome"] == "rejected"
    assert r["receipt"]["blocked"] is True
    assert r["rejected_items"][0]["code"] == "unmentioned_medication"
    assert r["rejected_items"][0]["field"] == "medication"
    assert r["receipt"]["message"]


@pytest.mark.parametrize(
    "text,activity,duration",
    [
        ("刚去撸铁了40分钟", "力量训练", 40),
        ("今天举铁一小时", "健身", 60),
        ("晚上去遛弯30分钟", "散步", 30),
        ("饭后压马路半小时", "步行", 30),
        ("跳了半小时帕梅拉", "有氧操", 30),
        ("打羽球一小时", "羽毛球", 60),
        ("骑单车45分钟", "骑行", 45),
        ("早上去慢跑了1小时15分", "跑步", 75),
        ("下午泳池游了1.5小时", "游泳", 90),
    ],
)
def test_workout_colloquialism_normalization_accepted(svc, text, activity, duration):
    service, posted = svc
    r = host_observe(
        service,
        f"wk-{activity}-{duration}",
        text,
        at("2026-11-20T20:00"),
        [{"type": "workout", "activity": activity, "duration_min": duration}],
    )
    assert r["reports_rejected"] == []
    assert r["receipt"]["outcome"] == "accepted"
    assert len(r["reports"]) == 1
    assert r["reports"][0]["activity"] == activity
    assert r["reports"][0]["duration_min"] == duration
    assert any(u.endswith("workout-webhook") and b["durationMin"] == duration for u, b in posted)


def test_workout_unrelated_or_ascii_substring_still_rejected(svc):
    service, _ = svc
    r1 = host_observe(
        service,
        "wk-wrong",
        "今天去跑步了40分钟",
        at("2026-11-20T20:00"),
        [{"type": "workout", "activity": "游泳", "duration_min": 40}],
    )
    assert r1["reports"] == []
    assert r1["rejected_items"][0]["code"] == "unmentioned_activity"

    r2 = host_observe(
        service,
        "wk-ascii",
        "had brunch for 30 min",
        at("2026-11-20T20:00"),
        [{"type": "workout", "activity": "跑步", "duration_min": 30}],
    )
    assert r2["reports"] == []
    assert r2["rejected_items"][0]["code"] == "unmentioned_activity"


def test_operator_env_alias_groups_extend_synonyms(svc, monkeypatch):
    service, _ = svc
    monkeypatch.setenv("STATEBAR_MEDICATION_ALIASES", json.dumps([["小蓝片", "西地那非"]]))
    monkeypatch.setenv("STATEBAR_WORKOUT_ALIASES", json.dumps({"核心训练": ["平板卷腹"]}))
    r = host_observe(
        service,
        "env-alias",
        "刚吃了小蓝片，然后做了平板卷腹20分钟",
        at("2026-11-20T20:00"),
        [
            {"type": "dose", "medication": "西地那非"},
            {"type": "workout", "activity": "核心训练", "duration_min": 20},
        ],
    )
    assert r["receipt"]["outcome"] == "accepted"
    assert len(r["reports"]) == 2


def test_parse_alias_groups_type_hints_resolve():
    hints = typing.get_type_hints(parse_alias_groups)
    assert hints["raw"] is typing.Any
    assert parse_alias_groups([["美林", "布洛芬"]]) == [("美林", "布洛芬")]


# ---------------------------------------------------------------------------
# 2. Strict clock-time / duration checks remain enforced on plain text
# ---------------------------------------------------------------------------


def test_unmentioned_clock_and_duration_remain_strict_even_with_synonym_match(svc):
    service, _ = svc
    r = host_observe(
        service,
        "strict-1",
        "刚喂了美林，下午去撸铁了",
        at("2026-11-20T20:00"),
        [
            {"type": "dose", "medication": "布洛芬", "taken_at": at("2026-11-20T07:00").isoformat()},
            {"type": "workout", "activity": "力量训练", "duration_min": 45},
        ],
    )
    assert r["reports"] == []
    assert r["receipt"]["outcome"] == "rejected"
    assert [x["code"] for x in r["rejected_items"]] == ["unmentioned_clock_time", "unmentioned_duration"]
    assert [x["field"] for x in r["rejected_items"]] == ["taken_at", "duration_min"]


def test_clock_minutes_not_confused_with_workout_duration(svc):
    service, _ = svc
    r = host_observe(
        service,
        "strict-clock-min",
        "八点十分去跑步了",
        at("2026-11-20T09:00"),
        [{"type": "workout", "activity": "跑步", "duration_min": 10}],
    )
    assert r["reports"] == []
    assert r["rejected_items"][0]["code"] == "unmentioned_duration"


def test_plain_text_cannot_forge_screenshot_evidence(svc):
    service, _ = svc
    r1 = host_observe(
        service,
        "forge-1",
        "凌晨四点才睡",
        at("2026-11-13T11:00"),
        [
            {
                "type": "sleep_episode",
                "start": at("2026-11-13T04:20").isoformat(),
                "end": at("2026-11-13T10:00").isoformat(),
                "evidence": "screenshot",
            }
        ],
    )
    assert r1["sleep_episodes"] == []
    assert r1["rejected_items"][0]["code"] == "missing_screenshot_evidence"
    assert r1["rejected_items"][0]["field"] == "evidence"

    # Talking *about* sending a screenshot later is plain text, not an attachment.
    r2 = host_observe(
        service,
        "forge-2",
        "我等下发你截图，刚跑完",
        at("2026-11-20T20:00"),
        [{"type": "workout", "activity": "跑步", "duration_min": 42, "from_screenshot": True}],
    )
    assert r2["reports"] == []
    assert r2["rejected_items"][0]["code"] == "missing_screenshot_evidence"


def test_colloquial_sleep_word_admits_stated_duration_but_rejects_unstated(svc):
    service, _ = svc
    ok = host_observe(
        service,
        "nap-ok",
        "下午午休了45分钟",
        at("2026-11-20T16:00"),
        [{"type": "sleep_episode", "duration_min": 45, "wake_date": "2026-11-20"}],
    )
    assert ok["receipt"]["outcome"] == "accepted" and len(ok["sleep_episodes"]) == 1

    bad = host_observe(
        service,
        "nap-bad",
        "下午午休了一下",
        at("2026-11-20T16:00"),
        [{"type": "sleep_episode", "duration_min": 45, "wake_date": "2026-11-20"}],
    )
    assert bad["sleep_episodes"] == []
    assert bad["rejected_items"][0]["code"] == "unmentioned_duration"


# ---------------------------------------------------------------------------
# 3. Explicit screenshot values accepted (multimodal & OCR-backed)
# ---------------------------------------------------------------------------


def test_multimodal_screenshot_allows_explicit_sleep_workout_and_dose(svc):
    service, posted = svc
    r = host_observe(
        service,
        "ss-1",
        "",  # user sent a screenshot with no caption
        at("2026-11-20T09:00"),
        [
            {
                "type": "sleep_episode",
                "start": at("2026-11-20T01:23").isoformat(),
                "end": at("2026-11-20T07:45").isoformat(),
                "evidence": "screenshot",
            },
            {
                "type": "workout",
                "activity": "跑步",
                "duration_min": 42,
                "date": "2026-11-18",
                "evidence": "screenshot",
            },
            {
                "type": "dose",
                "medication": "美林",
                "taken_at": at("2026-11-20T08:15").isoformat(),
                "amount": "5ml",
                "evidence": "screenshot",
            },
        ],
        has_screenshot=True,
    )
    assert r["receipt"]["outcome"] == "accepted"
    assert r["receipt"]["blocked"] is False
    assert len(r["sleep_episodes"]) == 1
    assert r["sleep_episodes"][0]["basis"] == "screenshot"
    assert r["sleep_episodes"][0]["minutes"] == 382
    assert len(r["reports"]) == 2
    assert all(rep["evidence"] == "screenshot" for rep in r["reports"])
    assert any(u.endswith("health-webhook") and b["sleepHours"] == 6.37 for u, b in posted)
    assert any(u.endswith("workout-webhook") and b["durationMin"] == 42 for u, b in posted)
    assert any(u.endswith("dose-webhook") and b["medication"] == "美林" for u, b in posted)


def test_screenshot_sleep_supersedes_inferred_and_rejects_empty_or_out_of_range(svc):
    service, _ = svc
    # Seed an inferred sleep first
    service.observe(ObserveRequest(subject_id=SUBJECT, event_id="m0", text="晚安", observed_at=at("2026-11-20T01:00")))
    service.observe(
        ObserveRequest(
            subject_id=SUBJECT,
            event_id="m1",
            text="老婆我醒了",
            observed_at=at("2026-11-20T08:00"),
            observations=[{"type": "sleep_episode"}],
        )
    )
    # Explicit screenshot sleep replaces inferred sleep
    r = host_observe(
        service,
        "ss-override",
        "[截图] 昨晚睡眠",
        at("2026-11-20T08:30"),
        [
            {
                "type": "sleep_episode",
                "start": at("2026-11-20T01:23").isoformat(),
                "end": at("2026-11-20T07:45").isoformat(),
                "evidence": "screenshot",
            },
            # Empty sleep_episode has no explicit numbers -> still rejected
            {"type": "sleep_episode", "evidence": "screenshot"},
            # Implausible workout duration -> still rejected
            {"type": "workout", "activity": "跑步", "duration_min": 900, "evidence": "screenshot"},
        ],
    )
    assert r["receipt"]["outcome"] == "partial"
    assert r["receipt"]["accepted"] == 1
    assert r["receipt"]["rejected"] == 2
    assert [x["code"] for x in r["rejected_items"]] == ["missing_required_field", "out_of_range"]
    assert service.get_sleep(SUBJECT)["daily_minutes"] == {"2026-11-20": 382}


def test_screenshot_with_ocr_text_verifies_numbers_and_catches_hallucination(svc):
    service, _ = svc
    r = host_observe(
        service,
        "ss-ocr",
        "昨晚睡眠截图",
        at("2026-11-20T09:00"),
        [
            {
                "type": "sleep_episode",
                "start": at("2026-11-20T01:23").isoformat(),
                "end": at("2026-11-20T07:45").isoformat(),
                "start_basis": "screenshot",
                "end_basis": "screenshot",
            },
            {
                "type": "sleep_episode",
                "start": at("2026-11-20T02:10").isoformat(),
                "end": at("2026-11-20T07:45").isoformat(),
                "start_basis": "screenshot",
                "end_basis": "screenshot",
            },
        ],
        attachments=[{"type": "screenshot", "ocr_text": "睡眠 01:23 - 07:45 共6小时22分"}],
    )
    assert r["receipt"]["outcome"] == "partial"
    assert len(r["sleep_episodes"]) == 1
    assert r["sleep_episodes"][0]["start_local"] == "11-20 01:23"
    assert len(r["rejected_items"]) == 1
    assert r["rejected_items"][0]["index"] == 1
    assert r["rejected_items"][0]["code"] == "unmentioned_clock_time"
    assert r["rejected_items"][0]["field"] == "start"


def test_screenshot_does_not_bypass_current_sleep_state_assertion(svc):
    service, _ = svc
    r = host_observe(
        service,
        "ss-curr-sleep",
        "看下我昨晚睡眠截图",
        at("2026-11-20T09:00"),
        [
            {
                "type": "sleep",
                "category": "sleep",
                "key": "sleeping",
                "value": "sleeping",
                "certainty": "confirmed",
                "time_expression": "now",
            }
        ],
        has_screenshot=True,
    )
    assert r["host_observations"] == []
    assert r["receipt"]["outcome"] == "rejected"
    assert r["rejected_items"][0]["code"] == "sleep_assertion_required"


# ---------------------------------------------------------------------------
# 4. Structured interception receipts (no silent drops)
# ---------------------------------------------------------------------------


def test_validator_and_family_and_batch_limit_rejections_all_produce_receipts(svc):
    service, _ = svc
    # Validator rejections: joke symptom, invalid certainty, invalid type, non-dict, family question
    r = host_observe(
        service,
        "rcpt-1",
        "问我膝盖痛不痛，宝宝喉咙疼吗？下午可能去写书法",
        at("2026-11-20T09:00"),
        [
            {"type": "plan", "category": "planning", "key": "calligraphy", "value": "practice", "certainty": "tentative"},
            {"type": "symptom", "category": "health", "key": "knee_pain", "value": "active", "certainty": "confirmed"},
            {"type": "activity", "category": "activity", "key": "reading", "value": "completed", "certainty": "definitely"},
            {"type": "bogus_type", "category": "activity", "key": "x", "value": "y", "certainty": "confirmed"},
            "not-a-dict",
            {"type": "symptom", "who": "宝宝", "category": "health", "key": "sore_throat", "value": "active", "certainty": "confirmed"},
        ],
    )
    assert r["receipt"]["outcome"] == "partial"
    assert r["receipt"]["blocked"] is True
    assert r["receipt"]["submitted"] == 6
    assert r["receipt"]["accepted"] == 1
    assert r["receipt"]["rejected"] == 5
    assert r["host_rejected"] == 5
    assert len(r["rejected_items"]) == 5
    assert [x["index"] for x in r["rejected_items"]] == [1, 2, 3, 4, 5]
    assert [x["code"] for x in r["rejected_items"]] == [
        "symptom_guard_rejected",
        "invalid_certainty",
        "invalid_type",
        "invalid_item",
        "symptom_guard_rejected",
    ]
    assert len(r["family_rejected"]) == 1  # family validator rejection is no longer silently dropped
    assert "部分写入" in r["receipt"]["message"]


def test_batch_cap_excess_items_return_receipt_instead_of_silent_truncation(svc):
    service, _ = svc
    items = [{"type": "dose", "medication": "布洛芬"} for _ in range(7)]
    r = host_observe(service, "cap-1", "刚吃了美林", at("2026-11-20T09:00"), items)
    assert len(r["reports"]) == 5
    assert r["receipt"]["outcome"] == "partial"
    assert r["receipt"]["rejected"] == 2
    assert [x["index"] for x in r["rejected_items"]] == [5, 6]
    assert all(x["code"] == "batch_limit_exceeded" for x in r["rejected_items"])


def test_contract_and_rest_support_screenshot_without_text_and_return_receipt():
    service = UserStateService(SQLiteStore(":memory:"), persistent_extractor=PersistentExtractor())
    contract = Contract(service)
    # Without screenshot, empty text with observations is still rejected by contract
    with pytest.raises(ContractError):
        contract.observe({"subject_id": "u", "event_id": "c0", "text": "", "observations": [{"type": "dose", "medication": "美林"}]})

    srv = create_server(service, "127.0.0.1", 0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        # 1. REST screenshot write with empty text
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/observe",
            data=json.dumps(
                {
                    "subject_id": "u",
                    "event_id": "rest-ss",
                    "text": "",
                    "observed_at": at("2026-11-20T09:00").isoformat(),
                    "attachments": [{"type": "screenshot"}],
                    "observations": [
                        {"type": "workout", "activity": "跑步", "duration_min": 35, "evidence": "screenshot"}
                    ],
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            body = json.loads(resp.read().decode("utf-8"))
        assert body["receipt"]["outcome"] == "accepted"
        assert len(body["reports"]) == 1 and body["reports"][0]["duration_min"] == 35

        # 2. REST intercepted write returns explicit structured receipt
        req2 = urllib.request.Request(
            f"http://127.0.0.1:{port}/v1/observe",
            data=json.dumps(
                {
                    "subject_id": "u",
                    "event_id": "rest-rej",
                    "text": "刚去撸铁了",
                    "observed_at": at("2026-11-20T09:05").isoformat(),
                    "observations": [{"type": "workout", "activity": "力量训练", "duration_min": 50}],
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=5) as resp2:
            assert resp2.status == 200
            body2 = json.loads(resp2.read().decode("utf-8"))
        assert body2["receipt"]["outcome"] == "rejected"
        assert body2["receipt"]["blocked"] is True
        assert body2["rejected_items"][0]["code"] == "unmentioned_duration"
        assert body2["rejected_items"][0]["field"] == "duration_min"

        # 3. MCP Contract dispatch returns screenshot + synonym combo and receipts cleanly
        mcp_ok = contract.call(
            "user_state.observe",
            {
                "subject_id": "u",
                "event_id": "mcp-ocr-syn",
                "text": "用药截图",
                "observed_at": at("2026-11-20T09:10").isoformat(),
                "attachments": [{"type": "screenshot", "ocr_text": "美林 08:15 5ml"}],
                "observations": [
                    {
                        "type": "dose",
                        "medication": "布洛芬",
                        "taken_at": at("2026-11-20T08:15").isoformat(),
                        "amount": "5ml",
                    }
                ],
            },
        )
        assert mcp_ok["receipt"]["outcome"] == "accepted"
        assert mcp_ok["reports"][0]["medication"] == "布洛芬"
        assert mcp_ok["reports"][0]["evidence"] == "screenshot"

        mcp_bad = contract.call(
            "user_state.observe",
            {
                "subject_id": "u",
                "event_id": "mcp-ocr-bad",
                "text": "用药截图",
                "observed_at": at("2026-11-20T09:15").isoformat(),
                "attachments": [{"type": "screenshot", "ocr_text": "美林 08:15 5ml"}],
                "observations": [
                    {
                        "type": "dose",
                        "medication": "布洛芬",
                        "taken_at": at("2026-11-20T07:00").isoformat(),
                    }
                ],
            },
        )
        assert mcp_bad["receipt"]["outcome"] == "rejected"
        assert mcp_bad["rejected_items"][0]["code"] == "unmentioned_clock_time"
        assert mcp_bad["rejected_items"][0]["field"] == "taken_at"
    finally:
        srv.shutdown()
        srv.server_close()
        service.close()
