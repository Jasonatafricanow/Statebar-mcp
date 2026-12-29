"""UserStateService — the application-layer contract (派单总纲 §6/§8/§9).

The ONLY entry point for observing user state:

    observe(request) synchronous path:
      idempotency check (subject_id, event_id)
      → Fast Overlay (rules) → provisional Observations
      → Reconciler → commit → "accepted"

    observe(request) asynchronous path (single background worker):
      Persistent LLM Extraction → deterministic Validator
      → Reconciler → commit

Event status state machine (recoverable, never swallows failures):

    pending        event row inserted, processing not committed yet
    sync_committed sync path committed (Fast Overlay + reconcile)
    complete       async path finished (successful extraction, possibly empty)
    failed         async extraction crashed → a later observe of the SAME
                   event_id resumes processing instead of being dropped

The asynchronous path is best-effort by design: when the extractor is
blocked/unavailable (D3) the synchronous path has already committed and the
snapshot stays correct.
"""

from __future__ import annotations

import logging
import hashlib
import os
import queue
import re
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from .extractor.fast_overlay import SYMPTOM_LEXICON, FastOverlayExtractor
from .extractor.persistent import PersistentExtractor
from .extractor import validator
from . import sleep_episodes
from . import reports
from .health_sync import HealthSync
from . import family
from .lifecycle import lazy_expire, max_ttl_hours
from .models import (
    Certainty,
    ObserveRequest,
    Observation,
    ObservationType,
    Snapshot,
    Source,
    SourceType,
    State,
    StateStatus,
    TimeExpr,
    parse_dt,
    statebar_tz,
    utc_now,
)
from .reconciler import Reconciler
from .snapshot import SnapshotBuilder
from .store import SQLiteStore

logger = logging.getLogger(__name__)

from .. import __version__

_SENTINEL = object()
_WORKER_JOIN_TIMEOUT_S = 5.0
DEFAULT_AUTO_FLUSH_INTERVAL_S = 60.0

VALID_PROBE_KINDS = frozenset({
    "workbench_human",
    "hid",
    "health_device",
    "homehub",
    "external_bus",
})
_SIGNAL_CATEGORIES = frozenset({"sleep", "activity", "health", "emotion", "planning"})
_SIGNAL_STATUSES = frozenset({
    "",
    "active",
    "in_progress",
    "completed",
    "resolved",
    "cancelled",
    "planned",
    "tentative",
})
_SIGNAL_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class UserStateService:
    """Stable internal Python interface (transport layer calls this)."""

    def __init__(
        self,
        store: SQLiteStore,
        fast_extractor: Optional[FastOverlayExtractor] = None,
        persistent_extractor: Optional[PersistentExtractor] = None,
        now_fn=utc_now,
        health_sync: Optional[HealthSync] = None,
        family_members: Optional[list] = None,
        auto_flush_interval_s: float | None = None,
        auto_flush_on_start: bool = True,
    ):
        self.store = store
        self.health_sync = health_sync or HealthSync.from_env()
        self.family = family.load_members() if family_members is None else family_members
        self.fast_extractor = fast_extractor or FastOverlayExtractor()
        self.persistent_extractor = persistent_extractor or PersistentExtractor()
        self._now_fn = now_fn
        self.reconciler = Reconciler(store, now_fn=now_fn)
        self.snapshot_builder = SnapshotBuilder(store, now_fn=now_fn)
        self._closed = threading.Event()
        # ONE bounded-lifecycle worker for the whole service (no per-event
        # thread growth): tasks queue up, the worker drains them, close()
        # joins it before closing the store.
        self._queue: "queue.Queue" = queue.Queue()
        self._worker: Optional[threading.Thread] = None
        self._worker_lock = threading.Lock()
        # Events whose async extraction is queued or in-flight right now.
        self._in_flight: set = set()
        self._in_flight_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._symptoms_queued = False
        self._last_sync_flush_at: datetime | None = None
        self._auto_flush_interval_s = self._resolve_flush_interval(auto_flush_interval_s)
        self._last_prune_at: Optional[datetime] = None
        if auto_flush_on_start:
            self._maybe_auto_flush_health_sync(startup=True)

    @staticmethod
    def _resolve_flush_interval(override: float | None) -> float:
        if override is not None:
            return max(0.0, float(override))
        raw = os.environ.get("STATEBAR_HEALTH_FLUSH_INTERVAL_S", "").strip()
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                return DEFAULT_AUTO_FLUSH_INTERVAL_S
        return DEFAULT_AUTO_FLUSH_INTERVAL_S

    # ------------------------------------------------------------------ observe

    def observe(self, request: ObserveRequest) -> Dict:
        """Application-layer observe. Returns a JSON-safe result dict."""
        if request.observations is not None:
            return self._observe_host(request)
        subject_id, event_id = request.subject_id, request.event_id

        existing = self.store.get_event(subject_id, event_id)
        status = existing["status"] if existing else None

        if status == "complete":
            return {"status": "duplicate", "subject_id": subject_id, "event_id": event_id}

        if status is None:
            self.store.try_ingest_event(subject_id, event_id, request.observed_at)
            resuming = False
        else:
            # pending → previous sync path crashed before commit; failed →
            # previous async extraction crashed. Both are recoverable.
            resuming = True

        # ---- synchronous path: Fast Overlay → Reconciler → commit.
        # The event row stays 'pending' until this fully commits, so a crash
        # here can be retried instead of being swallowed as duplicate.
        # ONE SQLite transaction: observation insert + state/transition
        # writes + reconciled marks + applied tombstones + event status
        # commit atomically — recovery replay can never double-apply any
        # part of it.
        sync_obs = self.fast_extractor.extract(
            subject_id, event_id, request.text, request.source, request.observed_at
        )
        # "小宝喉咙疼": the fast rules cannot tell whose body it is, so a message naming a family member
        # leaves symptoms and medicine to the host's state block, which says ``who``.
        if sync_obs and family.mentioned(request.text, self.family):
            has_self = "我" in request.text
            sync_obs = [
                o for o in sync_obs
                if o.category != "health" and (has_self or o.category not in ("activity", "emotion"))
            ]
            for i, o in enumerate(sync_obs):
                o.observation_index = i
        # V2 first-class signal: the user's real-time interaction itself is
        # evidence (observed, confidence 1.0), independent of the message's
        # language. Assistant questions never produce it (V2-T4), and diary
        # writes are not real-time interactions.
        if request.source.type == SourceType.CONVERSATION and sync_obs is not None:
            sync_obs = list(sync_obs) + [self._interaction_observation(request, len(sync_obs))]
        # leftovers = persisted-but-unreconciled rows from a crashed earlier
        # attempt; they are replayed with STRICT conflict rules (is_replay).
        leftovers = self.store.get_unreconciled_observations(subject_id, event_id)
        replay_keys = {(o.event_id, o.observation_index) for o in leftovers}
        with self.store.transaction():
            self.store.insert_observations(sync_obs)
            unreconciled = self.store.get_unreconciled_observations(subject_id, event_id)
            sync_applied = self._reconcile_all(subject_id, unreconciled, replay_keys)
            self.store.mark_observations_reconciled(subject_id, event_id, unreconciled)
            self.store.set_event_status(subject_id, event_id, "sync_committed")
        if not self._flush_symptoms():
            self._maybe_auto_flush_health_sync()

        result = {
            "status": "accepted" if not resuming else "resumed",
            "subject_id": subject_id,
            "event_id": event_id,
            "sync_observations": [o.to_dict() for o in sync_obs],
            "sync_states_changed": [self._state_out(s) for s in sync_applied],
            "async_scheduled": False,
        }
        if status in ("pending", "failed"):
            result["resumed_from"] = status

        # ---- asynchronous path: Persistent LLM extraction (best-effort).
        if self.persistent_extractor.available():
            if self._mark_in_flight(subject_id, event_id):
                if self._ensure_worker():
                    start_index = self.store.count_event_observations(subject_id, event_id)
                    self._queue.put((request, start_index))
                    result["async_scheduled"] = True
                else:
                    self._unmark_in_flight(subject_id, event_id)
        else:
            # nothing more will ever happen for this event
            self.store.set_event_status(subject_id, event_id, "complete")
        return result

    def _state_out(self, state) -> Dict:
        """State dict for observe results, plus the user's day its start belongs to
        (it changes when they sleep, not at midnight), so downstream consumers
        can date it the way the user would."""
        out = state.to_dict()
        try:
            out["user_day"] = self.reconciler.subjective_date(state.subject_id, state.valid_from).isoformat()
        except Exception:  # never let a label break observe
            logger.debug("user_day unavailable for state %s", state.state_id)
        return out

    @staticmethod
    def _compact_item(raw: Any) -> Any:
        """Bounded JSON-safe echo of a rejected input item for interception receipts."""
        if not isinstance(raw, dict):
            return str(raw)[:120]
        out: Dict[str, Any] = {}
        for k, v in list(raw.items())[:12]:
            key = str(k)[:40]
            if isinstance(v, (int, float, bool)) or v is None:
                out[key] = v
            else:
                out[key] = str(v)[:120]
        return out

    @classmethod
    def _make_rejection(
        cls,
        index: int,
        kind: str,
        raw: Any,
        code: str,
        field: str,
        reason: str,
    ) -> Dict[str, Any]:
        item_type = str(raw.get("type") or "") if isinstance(raw, dict) else "<invalid>"
        return {
            "index": index,
            "kind": kind,
            "type": item_type,
            "code": code,
            "field": field,
            "reason": reason,
            "item": cls._compact_item(raw),
        }

    @staticmethod
    def _family_error_code(reason: str) -> str:
        return "unknown_family_member" if "unknown family member" in (reason or "") else "family_member_unmentioned"

    @staticmethod
    def _build_receipt(submitted: int, accepted: int, rejected_items: List[Dict[str, Any]]) -> Dict[str, Any]:
        rejected = len(rejected_items)
        if submitted == 0:
            outcome = "empty"
        elif rejected == 0:
            outcome = "accepted"
        elif accepted == 0:
            outcome = "rejected"
        else:
            outcome = "partial"
        if rejected:
            parts = []
            for r in rejected_items[:5]:
                loc = f"{r['kind']}.{r['field']}" if r.get("field") else r["kind"]
                parts.append(f"#{r['index']} [{loc}] {r['reason']}")
            if rejected > 5:
                parts.append(f"…另 {rejected - 5} 项")
            detail = "; ".join(parts)
            if accepted == 0:
                message = f"已拦截 {rejected}/{submitted} 项写入：{detail}"
            else:
                message = f"部分写入（接受 {accepted} 项，拦截 {rejected} 项）：{detail}"
        else:
            message = ""
        return {
            "outcome": outcome,
            "blocked": bool(rejected),
            "submitted": submitted,
            "accepted": accepted,
            "rejected": rejected,
            "rejected_items": rejected_items,
            "message": message,
        }

    def _observe_host(self, request: ObserveRequest) -> Dict:
        """Host-extracted observations: the host agent's own model already read the
        user's message as part of its normal turn and proposes Observation JSON
        (same contract as the persistent extractor). Nothing is trusted as-is:
        every item goes through the deterministic validator against ``text`` (the
        user's original words — semantic admission for sleep/wake included), then
        the Reconciler, exactly like the async persistent path.

        Recorded as its own event ``<event_id>#host`` (idempotent; the user's
        message event keeps its fast-rule/interaction observations). Like a late
        re-analysis it runs at the message's ORIGINAL semantic time with strict
        replay rules, so it can never revive or downgrade a state that a
        same-or-later observation owns. No interaction evidence is added: this is
        an analysis of an earlier message, not a new user interaction.
        """
        subject_id = request.subject_id
        host_event = f"{request.event_id}#host"
        existing = self.store.get_event(subject_id, host_event)
        if existing and existing["status"] == "complete":
            return {
                "status": "duplicate",
                "subject_id": subject_id,
                "event_id": host_event,
                "rejected_items": [],
                "receipt": {
                    "outcome": "duplicate",
                    "blocked": False,
                    "submitted": len(request.observations) if isinstance(request.observations, list) else 0,
                    "accepted": 0,
                    "rejected": 0,
                    "rejected_items": [],
                    "message": "",
                },
            }
        if existing is None:
            self.store.try_ingest_event(subject_id, host_event, request.observed_at)
        raw_payload = request.observations if isinstance(request.observations, list) else []
        indexed_payload = list(enumerate(raw_payload))
        has_screenshot = request.has_screenshot_evidence()
        screenshot_text = request.effective_screenshot_text()
        family_text = f"{request.text}\n{screenshot_text}" if screenshot_text else request.text

        # Retrospective sleep reports are their own record (core/sleep_episodes.py).
        sleep_items = [(idx, x) for idx, x in indexed_payload if isinstance(x, dict) and x.get("type") == "sleep_episode"]
        # Doses taken and workouts done are their own records too (core/reports.py).
        report_items = [(idx, x) for idx, x in indexed_payload if isinstance(x, dict) and x.get("type") in reports.KINDS]
        remaining_items = [
            (idx, x)
            for idx, x in indexed_payload
            if not (isinstance(x, dict) and x.get("type") in ("sleep_episode", *reports.KINDS))
        ]

        # A family member's symptom ("who") is kept on that member's subject, by the same rule as their doses:
        # the user's words must name them. Only symptoms; other states stay the user's own.
        family_payload: Dict[str, List[Any]] = {}
        family_rejected: List[str] = []
        own_items: List[Any] = []
        rejected_items: List[Dict[str, Any]] = []
        for orig_idx, x in remaining_items:
            who = x.get("who") if isinstance(x, dict) else None
            if str(who or "").strip() in family.SELF_WORDS:
                own_items.append((orig_idx, x))
                continue
            member, why = family.resolve(who, family_text, self.family, subject_id)
            if member is None:
                family_rejected.append(why)
                rejected_items.append(
                    self._make_rejection(
                        orig_idx,
                        "family_observation",
                        x,
                        self._family_error_code(why),
                        "who",
                        why,
                    )
                )
                continue
            if str(x.get("category", "")).strip() != "health":
                reason = "only a family member's symptom can name who"
                family_rejected.append(reason)
                rejected_items.append(
                    self._make_rejection(
                        orig_idx,
                        "family_observation",
                        x,
                        "family_non_health_state",
                        "category",
                        reason,
                    )
                )
                continue
            family_payload.setdefault(member, []).append((orig_idx, x))

        observations, own_rejected = validator.validate_observations_detailed(
            [x for _, x in own_items],
            subject_id,
            host_event,
            request.source,
            request.observed_at,
            start_index=0,
            source_text=request.text,
        )
        for pos, item, err in own_rejected:
            orig_idx = own_items[pos][0]
            rejected_items.append(
                self._make_rejection(
                    orig_idx,
                    "observation",
                    item,
                    err["code"],
                    err["field"],
                    err["reason"],
                )
            )

        family_obs: Dict[str, List[Observation]] = {}
        for m, items in family_payload.items():
            kept_m, rej_m = validator.validate_observations_detailed(
                [x for _, x in items],
                m,
                host_event,
                request.source,
                request.observed_at,
                start_index=0,
                source_text=request.text,
                is_self=False,
            )
            family_obs[m] = kept_m
            for pos, item, err in rej_m:
                orig_idx = items[pos][0]
                family_rejected.append(err["reason"])
                rejected_items.append(
                    self._make_rejection(
                        orig_idx,
                        "family_observation",
                        item,
                        err["code"],
                        err["field"],
                        err["reason"],
                    )
                )

        leftovers = self.store.get_unreconciled_observations(subject_id, host_event)
        replay_keys = {(o.event_id, o.observation_index) for o in leftovers}
        with self.store.transaction():
            self.store.insert_observations(observations)
            unreconciled = self.store.get_unreconciled_observations(subject_id, host_event)
            for o in unreconciled:
                o.is_replay = True
            applied = self._reconcile_all(subject_id, unreconciled, replay_keys)
            self.store.mark_observations_reconciled(subject_id, host_event, unreconciled)
            for member, obs_list in family_obs.items():
                if self.store.get_event(member, host_event) is None:
                    self.store.try_ingest_event(member, host_event, request.observed_at)
                self.store.insert_observations(obs_list)
                pending = self.store.get_unreconciled_observations(member, host_event)
                for o in pending:
                    o.is_replay = True
                applied += self._reconcile_all(member, pending)
                self.store.mark_observations_reconciled(member, host_event, pending)
                self.store.set_event_status(member, host_event, "complete")
            sleep_kept, sleep_rejected, sleep_rej_records = self._record_sleep(
                request,
                host_event,
                sleep_items,
                has_screenshot=has_screenshot,
                screenshot_text=screenshot_text,
            )
            reports_kept, reports_rejected, reports_rej_records = self._record_reports(
                request,
                host_event,
                report_items,
                has_screenshot=has_screenshot,
                screenshot_text=screenshot_text,
            )
            self.store.set_event_status(subject_id, host_event, "complete")

        rejected_items.extend(sleep_rej_records)
        rejected_items.extend(reports_rej_records)
        rejected_items.sort(key=lambda r: r["index"])

        flushed_immediate = False
        if any(self.health_sync.wants(k["subject_id"]) for k in sleep_kept):
            flushed_immediate = True
            with self._sync_lock:
                self._last_sync_flush_at = self._now_fn()
            try:
                self.health_sync.flush(self.store)
            except Exception:  # delivery is best-effort; rows stay queued
                logger.exception("health sync flush failed")
        if any(self.health_sync.wants(k["subject_id"]) for k in reports_kept) or self._take_symptoms_flag():
            flushed_immediate = True
            with self._sync_lock:
                self._last_sync_flush_at = self._now_fn()
            try:
                self.health_sync.flush_reports(self.store)
            except Exception:
                logger.exception("report sync flush failed")
        if not flushed_immediate:
            self._maybe_auto_flush_health_sync()

        total_accepted = (
            len(observations)
            + sum(len(obs_list) for obs_list in family_obs.values())
            + len(sleep_kept)
            + len(reports_kept)
        )
        receipt = self._build_receipt(len(raw_payload), total_accepted, rejected_items)
        if rejected_items:
            logger.info("host observe %s intercepted %d/%d items: %s", host_event, len(rejected_items), len(raw_payload), receipt["message"])

        return {
            "status": "accepted" if existing is None else "resumed",
            "subject_id": subject_id,
            "event_id": host_event,
            "host_observations": [o.to_dict() for o in observations],
            "host_rejected": len(rejected_items),
            "family_observations": [o.to_dict() for obs_list in family_obs.values() for o in obs_list],
            "family_rejected": family_rejected,
            "sleep_episodes": sleep_kept,
            "sleep_rejected": sleep_rejected,
            "reports": reports_kept,
            "reports_rejected": reports_rejected,
            "rejected_items": rejected_items,
            "receipt": receipt,
            "sync_states_changed": [self._state_out(s) for s in applied],
            "async_scheduled": False,
        }

    # -- retrospective sleep ----------------------------------------------------

    def _record_sleep(
        self,
        request: ObserveRequest,
        event_id: str,
        items: List[Any],
        *,
        has_screenshot: bool = False,
        screenshot_text: str = "",
    ):
        """Validate reported sleep episodes against the user's words, supersede overlapping
        older reports (stated beats inferred, then the later message), queue the daily
        totals for the health plugin. Runs inside the caller's transaction."""
        if not items:
            return [], [], []
        activity = self.store.get_activity_times(request.subject_id, request.observed_at - sleep_episodes.MAX_LOOKBACK)
        family_text = f"{request.text}\n{screenshot_text}" if screenshot_text else request.text
        kept, rejected, rej_records, touched = [], [], [], set()
        for i, entry in enumerate(items):
            orig_idx, raw = entry if isinstance(entry, tuple) else (i, entry)
            if i >= 5:
                reason = "at most 5 sleep_episode items per observe call"
                rejected.append(reason)
                rej_records.append(self._make_rejection(orig_idx, "sleep_episode", raw, "batch_limit_exceeded", "", reason))
                continue
            # Whose sleep: the user's own unless the item names a family member the user mentioned.
            subject_id, why = family.resolve(
                raw.get("who") if isinstance(raw, dict) else None,
                family_text,
                self.family,
                request.subject_id,
            )
            ep = None
            err: Optional[Dict[str, str]] = None
            if subject_id is None:
                err = {"code": self._family_error_code(why), "field": "who", "reason": why}
            else:
                own = subject_id == request.subject_id
                ep, err = sleep_episodes.validate_episode_detailed(
                    raw,
                    subject_id=subject_id,
                    event_id=event_id,
                    index=i,
                    text=request.text,
                    observed_at=request.observed_at,
                    message_id=request.source.message_id,
                    activity_times=activity if own else None,
                    infer=own,
                    has_screenshot=has_screenshot,
                    screenshot_text=screenshot_text,
                )
            if ep is None and err is not None:
                rejected.append(err["reason"])
                rej_records.append(
                    self._make_rejection(orig_idx, "sleep_episode", raw, err["code"], err["field"], err["reason"])
                )
                continue
            if not self.store.insert_sleep_episode(ep):
                continue  # same event replayed
            day = date.fromisoformat(ep.wake_date)
            near = self.store.get_sleep_episodes(subject_id, (day - timedelta(days=1)).isoformat(), status="active")
            for old in near:
                if old.episode_id == ep.episode_id or not ep.overlaps(old):
                    continue
                if sleep_episodes.replaces(ep, old):
                    self.store.supersede_sleep_episode(old.episode_id, ep.episode_id)
                    touched.add((subject_id, old.wake_date))
                else:
                    self.store.supersede_sleep_episode(ep.episode_id, old.episode_id)
                    ep.status, ep.superseded_by = sleep_episodes.SUPERSEDED, old.episode_id
                    break
            touched.add((subject_id, ep.wake_date))
            kept.append(ep.to_dict())
        for subject_id, wake_date in touched:
            if self.health_sync.wants(subject_id):
                body = sleep_episodes.daily_payload(
                    subject_id, wake_date, self.store.get_sleep_episodes(subject_id, wake_date, status="active"))
                if body is not None:
                    self.store.queue_sleep_sync(subject_id, wake_date, body)
        return kept, rejected, rej_records

    def _record_reports(
        self,
        request: ObserveRequest,
        event_id: str,
        items: List[Any],
        *,
        has_screenshot: bool = False,
        screenshot_text: str = "",
    ):
        """Doses and workouts: whose (family rules as for sleep), checked against the user's words, kept,
        and left pending for the health plugin. Runs inside the caller's transaction."""
        family_text = f"{request.text}\n{screenshot_text}" if screenshot_text else request.text
        kept, rejected, rej_records = [], [], []
        for i, entry in enumerate(items):
            orig_idx, raw = entry if isinstance(entry, tuple) else (i, entry)
            kind = str(raw.get("type") or "report") if isinstance(raw, dict) else "report"
            if i >= 5:
                reason = "at most 5 dose/workout report items per observe call"
                rejected.append(reason)
                rej_records.append(self._make_rejection(orig_idx, kind, raw, "batch_limit_exceeded", "", reason))
                continue
            subject_id, why = family.resolve(
                raw.get("who") if isinstance(raw, dict) else None,
                family_text,
                self.family,
                request.subject_id,
            )
            report = None
            err: Optional[Dict[str, str]] = None
            if subject_id is None:
                err = {"code": self._family_error_code(why), "field": "who", "reason": why}
            else:
                report, err = reports.validate_detailed(
                    raw,
                    subject_id=subject_id,
                    event_id=event_id,
                    index=100 + i,
                    text=request.text,
                    observed_at=request.observed_at,
                    message_id=request.source.message_id,
                    has_screenshot=has_screenshot,
                    screenshot_text=screenshot_text,
                )
            if report is None and err is not None:
                rejected.append(err["reason"])
                rej_records.append(
                    self._make_rejection(orig_idx, kind, raw, err["code"], err["field"], err["reason"])
                )
                continue
            if self.store.insert_report(report):
                kept.append(report.to_dict())
        return kept, rejected, rej_records

    def import_sleep_history(self, subject_id: str, import_id: str, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Import an already reviewed sleep history (each item names its source: 原话/台账/日记/推理).

        The review happened offline against the original records; statebar keeps each
        episode with its source reference and local clock, checks only shape and
        plausibility, never supersedes during an import, and then queues the days whose
        every sleep has a known length. Idempotent per (import_id, index); a later live
        report can supersede an imported episode by the usual rules."""
        if not import_id or not isinstance(items, list) or not items or len(items) > 2000:
            raise ValueError("import_id and 1..2000 items are required")
        inserted, rejected, days = 0, [], set()
        with self.store.transaction():
            for i, raw in enumerate(items):
                try:
                    ep = sleep_episodes.history_episode(raw, subject_id=subject_id, event_id=f"history:{import_id}", index=i)
                except ValueError as exc:
                    rejected.append({"index": i, "reason": str(exc)})
                    continue
                if self.store.insert_sleep_episode(ep):
                    inserted += 1
                    days.add(ep.wake_date)
            queued = 0
            if self.health_sync.wants(subject_id):
                for wake_date in sorted(days):
                    body = sleep_episodes.daily_payload(
                        subject_id, wake_date, self.store.get_sleep_episodes(subject_id, wake_date, status="active"))
                    if body is not None and self.store.queue_sleep_sync(subject_id, wake_date, body):
                        queued += 1
        sync = self.health_sync.flush(self.store, limit=1000) if queued else {"configured": self.health_sync.configured}
        return {"subject_id": subject_id, "import_id": import_id, "inserted": inserted, "rejected": rejected,
                "days": len(days), "days_queued_for_health": queued, "health_sync": sync}

    def get_sleep(self, subject_id: str, since: str = "") -> Dict[str, Any]:
        """Reported sleep episodes (active and superseded), daily totals and sync status."""
        episodes = self.store.get_sleep_episodes(subject_id, since)
        days = {}
        for ep in episodes:
            if ep.status == sleep_episodes.ACTIVE and ep.minutes:
                days[ep.wake_date] = days.get(ep.wake_date, 0) + ep.minutes
        return {
            "subject_id": subject_id,
            "episodes": [e.to_dict() for e in episodes],
            "daily_minutes": days,
            "health_sync": {"configured": self.health_sync.configured,
                            "subject_id": self.health_sync.subject_id,
                            "rows": [{k: r[k] for k in ("wake_date", "status", "attempts", "last_error", "payload")}
                                     for r in self.store.get_sleep_sync(subject_id)]},
        }

    # -- manual correction (audit console) ---------------------------------------

    def supersede_sleep(self, subject_id: str, episode_id: str, reason: str, actor: str = "") -> Dict[str, Any]:
        """Mark one episode as wrong (never deleted): superseded_by = ``manual:<reason>``."""
        reason = (reason or "").strip()
        if not reason:
            raise ValueError("reason is required to supersede a sleep episode")
        return self._correct_sleep(subject_id, episode_id, "supersede", reason[:300], actor)

    def restore_sleep(self, subject_id: str, episode_id: str, reason: str = "", actor: str = "") -> Dict[str, Any]:
        """Bring a superseded episode back to active (status active, superseded_by cleared)."""
        return self._correct_sleep(subject_id, episode_id, "restore", (reason or "").strip()[:300], actor)

    def _correct_sleep(self, subject_id: str, episode_id: str, action: str, reason: str, actor: str) -> Dict[str, Any]:
        ep = self.store.get_sleep_episode(episode_id)
        if ep is None or ep.subject_id != subject_id:
            raise ValueError(f"sleep episode not found for {subject_id}: {episode_id}")
        target = sleep_episodes.SUPERSEDED if action == "supersede" else sleep_episodes.ACTIVE
        if ep.status == target:  # idempotent: no second audit row, nothing re-queued
            return {"changed": False, "episode": ep.to_dict(), "audit_id": None,
                    **self._day_after_correction(subject_id, ep.wake_date, requeue=False)}
        before = (ep.status, ep.superseded_by)
        with self.store.transaction():
            if action == "supersede":
                self.store.supersede_sleep_episode(episode_id, f"manual:{reason}")
            else:
                self.store.restore_sleep_episode(episode_id)
            after = self.store.get_sleep_episode(episode_id)
            audit_id = self.store.insert_sleep_audit({
                "subject_id": subject_id, "episode_id": episode_id, "wake_date": ep.wake_date, "action": action,
                "actor": (actor or "rest").strip()[:100], "reason": reason,
                "before_status": before[0], "before_superseded_by": before[1],
                "after_status": after.status, "after_superseded_by": after.superseded_by})
            day = self._day_after_correction(subject_id, ep.wake_date, requeue=True)
        if day["health_queued"]:
            try:
                self.health_sync.flush(self.store)
            except Exception:  # delivery is best-effort; the row stays queued
                logger.exception("health sync flush failed")
        out = {"changed": True, "episode": after.to_dict(), "audit_id": audit_id, **day}
        if action == "restore":
            # Restoring can bring back a sleep that a later report replaced: both would count.
            out["overlaps_active"] = [o.episode_id for o in self.store.get_sleep_episodes(
                subject_id, (date.fromisoformat(ep.wake_date) - timedelta(days=1)).isoformat(), status="active")
                if o.episode_id != episode_id and after.overlaps(o)]
        return out

    def _day_after_correction(self, subject_id: str, wake_date: str, requeue: bool) -> Dict[str, Any]:
        """The corrected day's active total, re-queued for the health plugin. When the day is left
        with no complete total there is nothing to send (the plugin has no 'clear a day')."""
        active = self.store.get_sleep_episodes(subject_id, wake_date, status="active")
        minutes = sum(e.minutes or 0 for e in active if e.wake_date == wake_date)
        body = sleep_episodes.daily_payload(subject_id, wake_date, active)
        queued = False
        if requeue and body is not None and self.health_sync.wants(subject_id):
            queued = self.store.queue_sleep_sync(subject_id, wake_date, body)
        note = "" if body is not None else "no complete total for this day; the health plugin keeps its last value"
        return {"wake_date": wake_date, "daily_minutes": minutes, "health_payload": body,
                "health_queued": queued, "health_note": note}

    def get_sleep_audit(self, subject_id: str, since: str = "", episode_id: str = "") -> Dict[str, Any]:
        return {"subject_id": subject_id,
                "audit": self.store.get_sleep_audit(subject_id, since_date=since, episode_id=episode_id)}

    # -- worker (single thread, bounded lifecycle) -----------------------------

    def _interaction_observation(self, request: ObserveRequest, index: int) -> Observation:
        """V2 §4.1/§6: the user's real-time interaction is itself evidence —
        deterministic, no LLM, certainty=observed, confidence=1.0."""
        return Observation(
            subject_id=request.subject_id,
            event_id=request.event_id,
            observation_index=index,
            type=ObservationType.ACTIVITY,
            category="presence",
            key="interactive_activity",
            value="true",
            certainty=Certainty.OBSERVED,
            source=Source(
                type=SourceType.INTERACTION,
                platform=request.source.platform,
                session_id=request.source.session_id,
                message_id=request.source.message_id,
            ),
            observed_at=request.observed_at,
            confidence=1.0,
            raw_payload="",
        )

    def _mark_in_flight(self, subject_id: str, event_id: str) -> bool:
        key = (subject_id, event_id)
        with self._in_flight_lock:
            if key in self._in_flight:
                return False
            self._in_flight.add(key)
            return True

    def _unmark_in_flight(self, subject_id: str, event_id: str) -> None:
        with self._in_flight_lock:
            self._in_flight.discard((subject_id, event_id))

    def _ensure_worker(self) -> bool:
        with self._worker_lock:
            if self._closed.is_set():
                return False
            if self._worker is None:
                self._worker = threading.Thread(
                    target=self._worker_loop,
                    name="statebar-persistent-worker",
                    daemon=True,
                )
                self._worker.start()
            return True

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is _SENTINEL:
                return
            request, start_index = item
            if self._closed.is_set():
                # shutdown in progress: drop queued-but-unstarted work. Its
                # event stays sync_committed and will resume on a later
                # re-observe (in-flight set is cleared here).
                self._unmark_in_flight(request.subject_id, request.event_id)
                continue
            try:
                self._process_async(request, start_index)
            finally:
                self._unmark_in_flight(request.subject_id, request.event_id)

    def _process_async(self, request: ObserveRequest, start_index: int) -> None:
        subject_id, event_id = request.subject_id, request.event_id
        try:
            observations = self.persistent_extractor.extract(request)
            leftovers = self.store.get_unreconciled_observations(subject_id, event_id)
            replay_keys = {(o.event_id, o.observation_index) for o in leftovers}
            with self.store.transaction():
                if observations:
                    for obs in observations:
                        obs.observation_index = start_index + obs.observation_index
                        obs.subject_id = subject_id
                        obs.event_id = event_id
                    self.store.insert_observations(observations)
                # reconcile EVERY unreconciled observation of the event (new
                # ones plus leftovers from a previous crashed attempt), then
                # mark them reconciled — all in the SAME transaction as the
                # state/transition writes and the final event status.
                unreconciled = self.store.get_unreconciled_observations(subject_id, event_id)
                # The async worker re-extracts an already-sync-processed
                # event at its ORIGINAL semantic time. Its fresh rows are
                # late analyses, not crash leftovers: re-tag them with the
                # strict same-or-later ownership rules (the transient
                # is_replay flag does not survive the store reload) so a
                # re-analysis can NEVER downgrade or revive a state that a
                # DIFFERENT observation at the same-or-later semantic time
                # owns — D8 acceptance flake regression (the re-extracted
                # symptom used to re-affirm ACTIVE over e8's IMPROVING).
                for o in unreconciled:
                    if (o.event_id, o.observation_index) not in replay_keys:
                        o.is_replay = True
                self._reconcile_all(subject_id, unreconciled, replay_keys)
                self.store.mark_observations_reconciled(subject_id, event_id, unreconciled)
                self.store.set_event_status(subject_id, event_id, "complete")
            self._flush_symptoms()
        except Exception:  # D3: async failure never breaks the sync path
            logger.exception("persistent extraction failed for event %s", event_id)
            try:
                self.store.set_event_status(subject_id, event_id, "failed")
            except Exception:  # store may already be closed during shutdown
                logger.debug("could not persist final event status for %s", event_id)

    def _reconcile_all(
        self,
        subject_id: str,
        observations: List[Observation],
        replay_keys: set = frozenset(),
    ) -> List[State]:
        changed: List[State] = []
        # semantic ordering (D12): older observations first
        for obs in sorted(observations, key=lambda o: (o.observed_at, o.observation_index)):
            if (obs.event_id, obs.observation_index) in replay_keys:
                obs.is_replay = True  # strict conflict rules for leftovers
            applied = self.reconciler.apply(obs)
            for state in applied:
                self._queue_symptom(state, obs)
            changed.extend(applied)
        return changed

    # -- symptoms to the health plugin ------------------------------------------

    _SYMPTOM_SENT = (StateStatus.ACTIVE, StateStatus.IMPROVING, StateStatus.RESOLVED)

    def _queue_symptom(self, state: State, obs: Observation) -> None:
        """A symptom the user said appeared, eased or went away goes one way to the health plugin, which
        lays it beside the doses on a timeline. Only what the user said (active / improving / resolved);
        a symptom that merely timed out is not an event. Runs inside the caller's transaction; one row
        per (state, observation, status), so a replayed observation is not sent twice."""
        if state.category != "health" or state.status not in self._SYMPTOM_SENT:
            return
        if not self.health_sync.wants(state.subject_id):
            return
        if self.store.has_recent_symptom_report(state.subject_id, state.key, state.status, obs.observed_at):
            return
        parts = [p for p, k, _ in SYMPTOM_LEXICON if k == state.key]  # 喉咙 / 嗓子: the word the user used
        part = next((p for p in parts if p in (obs.raw_payload or "")), parts[0] if parts else "")
        label = (part + ("不舒服" if "discomfort" in state.key else "疼")) if part else "不舒服"
        index = int(hashlib.sha256(f"{obs.event_id}:{obs.observation_index}:{state.status}".encode()).hexdigest()[:12], 16)
        report = reports.Report(state.subject_id, "symptom", state.state_id, index, obs.observed_at,
                                {"symptom": label, "key": state.key, "status": state.status},
                                obs.raw_payload or "", obs.source.message_id)
        if self.store.insert_report(report):
            with self._sync_lock:
                self._symptoms_queued = True

    def _take_symptoms_flag(self) -> bool:
        with self._sync_lock:
            queued = self._symptoms_queued
            self._symptoms_queued = False
            return queued

    def _flush_symptoms(self) -> bool:
        if not self._take_symptoms_flag():
            return False
        with self._sync_lock:
            self._last_sync_flush_at = self._now_fn()
        try:
            self.health_sync.flush_reports(self.store)
        except Exception:  # best-effort; rows stay pending for the next flush
            logger.exception("symptom sync flush failed")
        return True

    def _maybe_auto_flush_health_sync(self, *, startup: bool = False) -> None:
        if not self.health_sync.configured:
            return
        targets = self.health_sync.targets()
        if not hasattr(self.store, "has_pending_health_sync") or not self.store.has_pending_health_sync(targets):
            return
        now = self._now_fn()
        with self._sync_lock:
            if (
                not startup
                and self._last_sync_flush_at is not None
                and (now - self._last_sync_flush_at) < timedelta(seconds=self._auto_flush_interval_s)
            ):
                return
            self._last_sync_flush_at = now
            self._symptoms_queued = False
        try:
            self.health_sync.flush(self.store)
            self.health_sync.flush_reports(self.store)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            logger.warning("throttled health sync auto-flush failed", exc_info=True)

    def flush_health_sync(
        self,
        *,
        sleep_limit: int = 50,
        report_limit: int = 100,
        retry_dead: bool = False,
        subject_id: str = "",
    ) -> dict[str, Any]:
        """Explicit dual-outbox flush for CLI and REST recovery."""
        targets = [subject_id] if subject_id else self.health_sync.targets()
        reset: dict[str, int] | None = None
        if retry_dead and hasattr(self.store, "reset_dead_sync"):
            reset = self.store.reset_dead_sync(targets)
        with self._sync_lock:
            self._last_sync_flush_at = self._now_fn()
            self._symptoms_queued = False
        sleep_res = self.health_sync.flush(self.store, limit=max(1, int(sleep_limit)))
        reports_res = self.health_sync.flush_reports(self.store, limit=max(1, int(report_limit)))
        out: dict[str, Any] = {
            "configured": self.health_sync.configured,
            "sleep": sleep_res,
            "reports": reports_res,
        }
        if reset is not None:
            out["reset_dead"] = reset
        return out

    def reconcile(self, observation: Observation) -> List[State]:
        """Exposed for transports that already carry validated Observations.

        Wraps the reconciler in ONE store transaction: state rows, transition
        rows and the applied-observation tombstone commit atomically. When any
        write fails (e.g. the transition insert), the whole observation is
        rolled back — a retry re-applies it cleanly instead of permanently
        losing the transition (S2: state and history can never diverge).
        """
        with self.store.transaction():
            return self.reconciler.apply(observation)

    # ----------------------------------------------------------------- snapshot

    def _maybe_auto_prune(self) -> None:
        """Throttled natural-decay physical cleanup (at most once per 6 hours)."""
        now = self._now_fn()
        if self._last_prune_at is not None and (now - self._last_prune_at) < timedelta(hours=6):
            return
        self._last_prune_at = now
        try:
            self.store.prune_expired(now)
        except Exception:
            logger.debug("auto-prune skipped", exc_info=True)

    def build_snapshot(self, subject_id: str, query: str = "") -> Snapshot:
        snap = self.snapshot_builder.build(subject_id, query=query)
        self._maybe_auto_prune()
        return snap

    def prune_expired(
        self,
        *,
        state_retention_days: int = 7,
        observation_retention_days: int = 30,
    ) -> Dict[str, int]:
        """Physically prune expired/terminal states and aged historical observations."""
        now = self._now_fn()
        self._last_prune_at = now
        return self.store.prune_expired(
            now,
            state_retention_days=state_retention_days,
            observation_retention_days=observation_retention_days,
        )

    def purge(
        self,
        *,
        subject_id: Optional[str] = None,
        before: Optional[datetime] = None,
        source_platform: Optional[str] = None,
        event_prefix: Optional[str] = None,
        include_sleep_and_reports: bool = False,
        reset_all: bool = False,
        dry_run: bool = True,
    ) -> Dict[str, Any]:
        """Targeted cleanup of dev/test dummy data or filtered records."""
        return self.store.purge(
            subject_id=subject_id,
            before=before,
            source_platform=source_platform,
            event_prefix=event_prefix,
            include_sleep_and_reports=include_sleep_and_reports,
            reset_all=reset_all,
            dry_run=dry_run,
        )

    # ------------------------------------------------------- structured signals

    def ingest_signals(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Minimal structured signal ingestion for trusted external probes / HomeHub bus.

        Bypasses natural-language lexical guards (signals are deterministic sensor/human
        telemetry, never LLM conversation guesses) while enforcing strict probe_kind
        allowlisting, category/key validation, hard TTL caps, event idempotency, and
        the Reconciler's timestamp ordering guards.
        """
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
        subject_id = str(payload.get("subject_id") or "").strip()
        event_id = str(payload.get("event_id") or "").strip()
        probe_id = str(payload.get("probe_id") or "").strip()[:80]
        probe_kind = str(payload.get("probe_kind") or "").strip().lower()
        if not subject_id:
            raise ValueError("subject_id is required")
        if not event_id:
            raise ValueError("event_id is required")
        if not probe_id:
            raise ValueError("probe_id is required")
        if probe_kind not in VALID_PROBE_KINDS:
            raise ValueError(
                f"probe_kind must be one of {sorted(VALID_PROBE_KINDS)} "
                f"(got {probe_kind!r}; headless/background agents must not emit human signals)"
            )
        raw_signals = payload.get("signals")
        if not isinstance(raw_signals, list) or not (1 <= len(raw_signals) <= 20):
            raise ValueError("signals must be a non-empty list of at most 20 items")

        obs_at_raw = payload.get("observed_at")
        observed_at = parse_dt(obs_at_raw) if obs_at_raw else self._now_fn()

        existing = self.store.get_event(subject_id, event_id)
        if existing is not None and existing["status"] == "complete":
            return {
                "status": "duplicate",
                "subject_id": subject_id,
                "event_id": event_id,
                "probe_id": probe_id,
                "probe_kind": probe_kind,
                "accepted": 0,
                "rejected": 0,
                "rejected_items": [],
                "changed_states": [],
            }

        source_type = (
            SourceType.HEALTH if probe_kind == "health_device" else SourceType.SYSTEM
        )
        source = Source(
            type=source_type,
            platform=f"probe:{probe_kind}",
            session_id=probe_id,
            message_id=event_id,
        )

        validated_obs: List[Observation] = []
        rejected_items: List[Dict[str, str]] = []
        for idx, item in enumerate(raw_signals):
            if not isinstance(item, dict):
                rejected_items.append({"index": str(idx), "code": "invalid_item", "reason": "signal must be an object"})
                continue
            category = str(item.get("category") or "").strip().lower()
            key = str(item.get("key") or "").strip().lower()
            status = str(item.get("status") or "active").strip().lower()
            value = str(item.get("value") or "").strip()[:120]
            certainty = str(item.get("certainty") or Certainty.CONFIRMED).strip().lower()
            if category not in _SIGNAL_CATEGORIES:
                rejected_items.append({"index": str(idx), "code": "invalid_category", "reason": f"unsupported category {category!r}"})
                continue
            if not _SIGNAL_KEY_RE.match(key):
                rejected_items.append({"index": str(idx), "code": "invalid_key", "reason": f"key must match [a-z][a-z0-9_]* (got {key!r})"})
                continue
            if category == "sleep" and key not in ("awake", "sleeping"):
                rejected_items.append({"index": str(idx), "code": "invalid_sleep_key", "reason": "sleep category only accepts key 'awake' or 'sleeping'"})
                continue
            if status not in _SIGNAL_STATUSES:
                rejected_items.append({"index": str(idx), "code": "invalid_status", "reason": f"unsupported status {status!r}"})
                continue
            if certainty not in Certainty.ALL:
                rejected_items.append({"index": str(idx), "code": "invalid_certainty", "reason": f"invalid certainty {certainty!r}"})
                continue

            try:
                confidence = max(0.0, min(1.0, float(item.get("confidence", 1.0))))
            except (TypeError, ValueError):
                confidence = 1.0

            details: Dict[str, Any] = {
                "probe_id": probe_id,
                "probe_kind": probe_kind,
            }
            raw_ttl = item.get("ttl_seconds")
            if raw_ttl is not None and raw_ttl != "":
                try:
                    ttl_sec = int(raw_ttl)
                except (TypeError, ValueError):
                    rejected_items.append({"index": str(idx), "code": "invalid_ttl", "reason": "ttl_seconds must be an integer"})
                    continue
                max_sec = int(max_ttl_hours(category, key) * 3600)
                if ttl_sec < 60:
                    rejected_items.append({"index": str(idx), "code": "invalid_ttl", "reason": "ttl_seconds must be >= 60"})
                    continue
                details["ttl_seconds"] = min(ttl_sec, max_sec)

            meta = item.get("meta")
            if isinstance(meta, dict):
                kept = 0
                for mk, mv in meta.items():
                    if kept >= 8:
                        break
                    sk = str(mk).strip()[:40]
                    if not sk or sk in ("probe_id", "probe_kind", "ttl_seconds"):
                        continue
                    if isinstance(mv, (str, int, float, bool)):
                        details[sk] = mv[:120] if isinstance(mv, str) else mv
                        kept += 1
                if "detail" not in details and isinstance(details.get("focus_title"), str) and details["focus_title"]:
                    details["detail"] = details["focus_title"][:80]

            # Map structured signal into canonical ObservationType
            if category == "sleep":
                obs_type = ObservationType.AWAKE if key == "awake" else ObservationType.SLEEP
                obs_val = value or key
            elif category == "activity":
                if status == "resolved":
                    obs_type = ObservationType.RESOLVE
                    obs_val = value or "completed"
                    details["phase"] = "completed"
                elif status == "completed":
                    obs_type = ObservationType.ACTIVITY
                    obs_val = "completed"
                    details["phase"] = "completed"
                else:
                    obs_type = ObservationType.ACTIVITY
                    obs_val = value or "in_progress"
                    details["phase"] = "in_progress"
            elif category == "health":
                obs_type = ObservationType.RESOLVE if status == "resolved" else ObservationType.SYMPTOM
                obs_val = value or ("resolved" if status == "resolved" else "active")
            elif category == "emotion":
                obs_type = ObservationType.RESOLVE if status == "resolved" else ObservationType.EMOTION
                obs_val = value or ("resolved" if status == "resolved" else "moderate")
            else:  # planning
                obs_type = ObservationType.CANCEL if status == "cancelled" else ObservationType.PLAN
                obs_val = value or key

            validated_obs.append(
                Observation(
                    subject_id=subject_id,
                    event_id=event_id,
                    observation_index=len(validated_obs),
                    type=obs_type,
                    category=category,
                    key=key,
                    value=obs_val,
                    certainty=certainty,
                    time_expression=TimeExpr.NOW,
                    source=source,
                    observed_at=observed_at,
                    confidence=confidence,
                    raw_payload=f"[signal:{probe_kind}/{probe_id}] {category}:{key}={obs_val}",
                    details=details,
                )
            )

        changed_states: List[Dict[str, Any]] = []
        with self.store.transaction():
            if existing is None:
                self.store.try_ingest_event(subject_id, event_id, observed_at, status="pending")
            if validated_obs:
                stored = self.store.insert_observations(validated_obs)
                for obs in stored:
                    mutated = self.reconciler.apply(obs)
                    for st in mutated:
                        changed_states.append(st.to_dict())
                self.store.mark_observations_reconciled(subject_id, event_id, stored)
            self.store.set_event_status(subject_id, event_id, "complete")

        return {
            "status": "accepted" if validated_obs else "rejected",
            "subject_id": subject_id,
            "event_id": event_id,
            "probe_id": probe_id,
            "probe_kind": probe_kind,
            "accepted": len(validated_obs),
            "rejected": len(rejected_items),
            "rejected_items": rejected_items,
            "changed_states": changed_states,
        }

    def get_snapshot(self, subject_id: str, query: str = "") -> Snapshot:
        return self.build_snapshot(subject_id, query=query)

    def get_current_state(self, subject_id: str) -> List[State]:
        """Current (non-terminal) states after lazy expiration."""
        states = self.store.get_states(subject_id)
        transitions, mutated = lazy_expire(states, self._now_fn())
        for tr in transitions:
            self.store.record_transition(tr)
        for st in mutated:
            self.store.insert_state(st)
        return [s for s in states if s.status not in StateStatus.TERMINAL]

    # -------------------------------------------------------------------- state

    def get_state(
        self, subject_id: str, category: str = "", key: str = ""
    ) -> List[Dict]:
        states = self.get_current_state(subject_id)
        if category:
            states = [s for s in states if s.category == category]
        if key:
            states = [s for s in states if s.key == key]
        return [s.to_dict() for s in states]

    def get_fine_observations(
        self,
        subject_id: str,
        *,
        since: str = "",
        category: str = "",
        key: str = "",
        limit: int = 200,
    ) -> Dict[str, Any]:
        """Persisted fine-grained state observations (activities, emotions, etc.),
        including completed/resolved/superseded/expired records with source text,
        transition history, structured details, and per-day summary."""
        now = self._now_fn()
        all_states = self.store.get_states(subject_id)
        transitions_exp, mutated = lazy_expire(all_states, now)
        for tr in transitions_exp:
            self.store.record_transition(tr)
        for st in mutated:
            self.store.insert_state(st)

        categories = [category] if category else ["activity", "emotion"]
        since_iso = ""
        if since:
            since = since.strip()
            if len(since) == 10 and since[4] == "-" and since[7] == "-":
                # Local YYYY-MM-DD day start in configured STATEBAR_TIMEZONE converted to UTC
                try:
                    local_start = datetime.fromisoformat(f"{since}T00:00:00").replace(
                        tzinfo=statebar_tz()
                    ).astimezone(timezone.utc)
                    since_iso = local_start.isoformat()
                except ValueError:
                    since_iso = since
            else:
                since_iso = since

        matched = self.store.get_states_filtered(
            subject_id,
            since=since_iso,
            categories=categories,
            key=key,
            limit=limit,
        )
        records: List[Dict[str, Any]] = []
        daily_summary: Dict[str, Dict[str, List[str]]] = {}
        for st in matched:
            out = self._state_out(st)
            trs = self.store.get_transitions(st.state_id)
            source_text = ""
            if st.last_observation_key and ":" in st.last_observation_key:
                ev_id, _, idx_str = st.last_observation_key.rpartition(":")
                try:
                    obs = self.store.get_observation_by_key(subject_id, ev_id, int(idx_str))
                    if obs is not None:
                        source_text = obs.raw_payload
                except ValueError:
                    pass
            if not source_text and trs:
                for tr in reversed(trs):
                    if tr.source_observation_id is not None:
                        obs = self.store.get_observation_by_id(tr.source_observation_id)
                        if obs is not None and obs.raw_payload:
                            source_text = obs.raw_payload
                            break
            out["source_text"] = source_text
            out["transitions"] = [t.to_dict() for t in trs]
            records.append(out)
            day = out.get("user_day") or st.valid_from.date().isoformat()
            bucket = daily_summary.setdefault(day, {}).setdefault(st.category, [])
            if st.key not in bucket:
                bucket.append(st.key)

        return {
            "subject_id": subject_id,
            "categories": categories,
            "records": records,
            "daily_summary": daily_summary,
        }

    # -------------------------------------------------------- context candidates

    def get_context_candidates(self, subject_id: str) -> Dict:
        """Buckets for proactive-conversation material (心潮 Phase 3 consumes
        this; the service only supplies the material, never the decision)."""
        now = self._now_fn()
        states = self.store.get_states(subject_id)
        transitions, mutated = lazy_expire(states, now)
        for tr in transitions:
            self.store.record_transition(tr)
        for st in mutated:
            self.store.insert_state(st)

        recent, unresolved, planned, followup = [], [], [], []
        for s in states:
            if s.status in StateStatus.TERMINAL:
                if (
                    s.status in (StateStatus.COMPLETED, StateStatus.CANCELLED, StateStatus.RESOLVED)
                    and s.relevant_until is not None
                    and s.relevant_until > now
                ):
                    recent.append(s.to_dict())
                continue
            d = s.to_dict()
            if s.category == "planning" and s.status in (
                StateStatus.TENTATIVE, StateStatus.PLANNED, StateStatus.PENDING,
            ):
                planned.append(d)
            if s.followup_relevant:
                unresolved.append(d)
                followup.append(d)
            if s.category in ("activity", "emotion") and s.snapshot_priority >= 2:
                recent.append(d)
        return {
            "subject_id": subject_id,
            "recent": recent,
            "unresolved": unresolved,
            "followup": followup,
            "planned": planned,
            "interesting": recent,
        }

    # ------------------------------------------------------------------- health

    def healthcheck(self) -> Dict:
        return {
            "status": "ok",
            "service": "statebar-mcp",
            "version": __version__,
            "counts": self.store.counts(),
            "fast_extractor": self.fast_extractor.name,
            "persistent_extractor": {
                "name": self.persistent_extractor.name,
                "available": self.persistent_extractor.available(),
            },
        }

    # ------------------------------------------------------------------ lifecycle

    def close(self) -> None:
        """Stop accepting work, skip queued-but-unstarted tasks, and make
        sure the worker has fully EXITED before the extractor/store are
        closed — an in-flight LLM request is bounded by the extractor's own
        timeout, so this join is bounded too and no background thread can
        ever write into a closed connection."""
        self._closed.set()
        try:
            self._queue.put_nowait(_SENTINEL)
        except queue.Full:  # pragma: no cover (unbounded queue)
            pass
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            grace = getattr(self.persistent_extractor, "timeout", _WORKER_JOIN_TIMEOUT_S) + 5.0
            worker.join(timeout=grace)
            if worker.is_alive():
                logger.warning(
                    "persistent worker still busy after %.1fs; waiting for the "
                    "in-flight extraction to finish (bounded by its own timeout)",
                    grace,
                )
                worker.join()
        self.persistent_extractor.close()
        self.store.close()
