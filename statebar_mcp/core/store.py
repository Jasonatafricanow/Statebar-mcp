"""SQLite persistence for the User State Layer.

Four core tables (派单总纲 §13, v1.1-FIX2):

    ingested_events    event-level idempotency  UNIQUE(subject_id, event_id)
    observations       evidence                 UNIQUE(subject_id, event_id, observation_index)
    states             canonical current/recent state rows
    state_transitions  change history (S2: never destructive overwrite)

All timestamps are stored as ISO8601 UTC strings; the *semantic* time of an
observation is ``observed_at`` (caller-supplied), never DB inserted_at.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from .sleep_episodes import SleepEpisode
from .models import (
    Observation,
    Source,
    State,
    StateStatus,
    StateTransition,
    dt_to_iso,
    parse_dt,
    utc_now,
)

logger = logging.getLogger(__name__)

MAX_SYNC_ATTEMPTS = 10

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS ingested_events (
    subject_id  TEXT NOT NULL,
    event_id    TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'ingested',
    created_at  TEXT NOT NULL,
    PRIMARY KEY (subject_id, event_id)
);

CREATE TABLE IF NOT EXISTS observations (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id         TEXT NOT NULL,
    event_id           TEXT NOT NULL,
    observation_index  INTEGER NOT NULL DEFAULT 0,
    type               TEXT NOT NULL,
    category           TEXT NOT NULL DEFAULT '',
    key                TEXT NOT NULL DEFAULT '',
    value              TEXT NOT NULL DEFAULT '',
    source_type        TEXT NOT NULL DEFAULT 'conversation',
    source_platform    TEXT NOT NULL DEFAULT 'cli',
    source_session_id  TEXT NOT NULL DEFAULT '',
    source_message_id  TEXT NOT NULL DEFAULT '',
    observed_at        TEXT NOT NULL,
    time_expression    TEXT NOT NULL DEFAULT '',
    certainty          TEXT NOT NULL DEFAULT 'confirmed',
    confidence         REAL NOT NULL DEFAULT 1.0,
    raw_payload        TEXT NOT NULL DEFAULT '',
    details_json       TEXT NOT NULL DEFAULT '{}',
    created_at         TEXT NOT NULL,
    reconciled         INTEGER NOT NULL DEFAULT 0,
    UNIQUE (subject_id, event_id, observation_index)
);

CREATE INDEX IF NOT EXISTS idx_obs_subject_time
    ON observations (subject_id, observed_at);

CREATE TABLE IF NOT EXISTS states (
    state_id              TEXT PRIMARY KEY,
    subject_id            TEXT NOT NULL,
    category              TEXT NOT NULL DEFAULT '',
    key                   TEXT NOT NULL DEFAULT '',
    value                 TEXT NOT NULL DEFAULT '',
    status                TEXT NOT NULL DEFAULT 'created',
    certainty             TEXT NOT NULL DEFAULT 'confirmed',
    valid_from            TEXT NOT NULL,
    valid_until           TEXT NOT NULL,
    relevant_until        TEXT NOT NULL,
    followup_relevant     INTEGER NOT NULL DEFAULT 0,
    snapshot_priority     INTEGER NOT NULL DEFAULT 0,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    last_observed_at      TEXT NOT NULL,
    last_observation_key  TEXT NOT NULL DEFAULT '',
    details_json          TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_states_subject
    ON states (subject_id, category, key);

CREATE TABLE IF NOT EXISTS state_transitions (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    state_id               TEXT NOT NULL,
    subject_id             TEXT NOT NULL,
    from_status            TEXT NOT NULL,
    to_status              TEXT NOT NULL,
    reason                 TEXT NOT NULL DEFAULT '',
    source_observation_id  INTEGER,
    created_at             TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_transitions_state
    ON state_transitions (state_id, id);

-- Persistent "this observation was already applied" records (tombstones).
-- Unlike the per-state last_observation_key (which later observations
-- overwrite), this set is append-only: replaying an applied observation is
-- blocked at the reconciler entry point, regardless of what happened to
-- the states afterwards.
CREATE TABLE IF NOT EXISTS observation_applications (
    subject_id         TEXT NOT NULL,
    event_id           TEXT NOT NULL,
    observation_index  INTEGER NOT NULL,
    PRIMARY KEY (subject_id, event_id, observation_index)
);

-- Retrospective sleep episodes the user reported (see core/sleep_episodes.py).
-- Never deleted: a corrected report marks the older one superseded.
CREATE TABLE IF NOT EXISTS sleep_episodes (
    episode_id         TEXT PRIMARY KEY,
    subject_id         TEXT NOT NULL,
    event_id           TEXT NOT NULL,
    idx                INTEGER NOT NULL,
    wake_date          TEXT NOT NULL,
    start_at           TEXT,
    end_at             TEXT,
    duration_min       INTEGER,
    start_basis        TEXT,
    end_basis          TEXT,
    duration_basis     TEXT,
    observed_at        TEXT NOT NULL,
    source_text        TEXT NOT NULL DEFAULT '',
    source_message_id  TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'active',
    superseded_by      TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    offset_min         INTEGER NOT NULL DEFAULT 480
);
CREATE INDEX IF NOT EXISTS idx_sleep_episodes_day ON sleep_episodes (subject_id, wake_date);

-- Doses taken and workouts done, as reported and checked (core/reports.py), with their one-way
-- delivery state to the health plugin. Never deleted.
CREATE TABLE IF NOT EXISTS life_reports (
    report_id          TEXT PRIMARY KEY,
    subject_id         TEXT NOT NULL,
    kind               TEXT NOT NULL,
    event_id           TEXT NOT NULL,
    idx                INTEGER NOT NULL,
    at                 TEXT NOT NULL,
    payload_json       TEXT NOT NULL,
    source_text        TEXT NOT NULL DEFAULT '',
    source_message_id  TEXT NOT NULL DEFAULT '',
    sync_status        TEXT NOT NULL DEFAULT 'pending',
    attempts           INTEGER NOT NULL DEFAULT 0,
    last_error         TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_life_reports_subject ON life_reports (subject_id, kind, at);

-- One-way outbox to the health plugin: the latest daily total per wake date.
CREATE TABLE IF NOT EXISTS sleep_sync (
    subject_id       TEXT NOT NULL,
    wake_date        TEXT NOT NULL,
    payload_json     TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'pending',
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT NOT NULL DEFAULT '',
    updated_at       TEXT NOT NULL,
    PRIMARY KEY (subject_id, wake_date)
);

-- Manual corrections of sleep episodes (supersede / restore), append-only: who, when,
-- why, and the status before and after. Rows are never updated or deleted.
CREATE TABLE IF NOT EXISTS sleep_audit (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id            TEXT NOT NULL,
    episode_id            TEXT NOT NULL,
    wake_date             TEXT NOT NULL,
    action                TEXT NOT NULL,
    actor                 TEXT NOT NULL DEFAULT '',
    reason                TEXT NOT NULL DEFAULT '',
    before_status         TEXT NOT NULL,
    before_superseded_by  TEXT NOT NULL DEFAULT '',
    after_status          TEXT NOT NULL,
    after_superseded_by   TEXT NOT NULL DEFAULT '',
    at                    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sleep_audit_subject ON sleep_audit (subject_id, wake_date);
CREATE TRIGGER IF NOT EXISTS sleep_audit_no_update BEFORE UPDATE ON sleep_audit
BEGIN SELECT RAISE(ABORT, 'sleep_audit is append-only'); END;
CREATE TRIGGER IF NOT EXISTS sleep_audit_no_delete BEFORE DELETE ON sleep_audit
BEGIN SELECT RAISE(ABORT, 'sleep_audit is append-only'); END;
"""


def _iso(dt: datetime) -> str:
    return dt_to_iso(dt)


class SQLiteStore:
    """Thread-safe wrapper around the four-table SQLite schema."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._conn = sqlite3.connect(self.db_path, timeout=5.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """In-place upgrades for databases created by older versions."""
        obs_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(observations)")}
        if "reconciled" not in obs_cols:
            self._conn.execute(
                "ALTER TABLE observations ADD COLUMN reconciled INTEGER NOT NULL DEFAULT 0"
            )
            # Only rows written by the pre-migration code path exist here;
            # that path reconciled inline, so they are all done.
            self._conn.execute("UPDATE observations SET reconciled=1")
        if "time_expression" not in obs_cols:
            # v0.1 dropped time_expression on persist; historical rows keep ''
            # (treated as unspecified), new rows carry the real expression.
            self._conn.execute(
                "ALTER TABLE observations ADD COLUMN time_expression TEXT NOT NULL DEFAULT ''"
            )
        if "details_json" not in obs_cols:
            self._conn.execute(
                "ALTER TABLE observations ADD COLUMN details_json TEXT NOT NULL DEFAULT '{}'"
            )
        sleep_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(sleep_episodes)")}
        if "offset_min" not in sleep_cols:
            self._conn.execute("ALTER TABLE sleep_episodes ADD COLUMN offset_min INTEGER NOT NULL DEFAULT 480")
        state_cols = {row["name"] for row in self._conn.execute("PRAGMA table_info(states)")}
        if "last_observation_key" not in state_cols:
            self._conn.execute(
                "ALTER TABLE states ADD COLUMN last_observation_key TEXT NOT NULL DEFAULT ''"
            )
        if "details_json" not in state_cols:
            self._conn.execute(
                "ALTER TABLE states ADD COLUMN details_json TEXT NOT NULL DEFAULT '{}'"
            )
        # Backfill the applied-observation tombstone table from existing
        # evidence: observations already marked reconciled were applied by
        # definition; so were the observations recorded as the last writer
        # of any state row.
        self._conn.execute(
            "INSERT OR IGNORE INTO observation_applications "
            "(subject_id, event_id, observation_index) "
            "SELECT subject_id, event_id, observation_index "
            "FROM observations WHERE reconciled=1"
        )
        for row in self._conn.execute(
            "SELECT DISTINCT subject_id, last_observation_key FROM states "
            "WHERE last_observation_key != ''"
        ).fetchall():
            key = row["last_observation_key"]
            if "::" in key:
                event_id, _, index = key.rpartition("::")
            else:
                event_id, _, index = key.rpartition(":")
            try:
                self._conn.execute(
                    "INSERT OR IGNORE INTO observation_applications "
                    "(subject_id, event_id, observation_index) VALUES (?, ?, ?)",
                    (row["subject_id"], event_id, int(index)),
                )
            except (ValueError, sqlite3.Error):
                continue
        self._conn.execute(
            "UPDATE sleep_sync SET status='dead' WHERE status NOT IN ('sent', 'dead') AND attempts >= ?",
            (MAX_SYNC_ATTEMPTS,),
        )
        self._conn.execute(
            "UPDATE life_reports SET sync_status='dead' WHERE sync_status='pending' AND attempts >= ?",
            (MAX_SYNC_ATTEMPTS,),
        )

    # -- transactions -----------------------------------------------------------

    def _commit_if_needed(self) -> None:
        """Commit only when NOT inside an explicit transaction() block."""
        if self._tx_depth == 0:
            self._conn.commit()

    @contextmanager
    def transaction(self):
        """One SQLite transaction: BEGIN IMMEDIATE ... COMMIT/ROLLBACK.

        Nested calls are supported (depth counter). All mutating store
        methods defer their commit while inside this block, so a group of
        state writes + transitions + reconciled marks + event status becomes
        atomic: a crash leaves either everything or nothing, and recovery
        replay can never double-apply."""
        with self._lock:
            self._tx_depth += 1
            try:
                if self._tx_depth == 1:
                    self._conn.execute("BEGIN IMMEDIATE")
                yield
                if self._tx_depth == 1:
                    self._conn.commit()
            except Exception:
                if self._tx_depth == 1:
                    self._conn.rollback()
                raise
            finally:
                self._tx_depth -= 1

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.commit()
                self._conn.close()
            except Exception:  # pragma: no cover
                pass

    # -- events (event-level idempotency) -----------------------------------

    def try_ingest_event(self, subject_id: str, event_id: str, observed_at: datetime,
                         status: str = "pending") -> bool:
        """Insert the event (status 'pending' by default); returns False when
        it already exists. The event only moves to 'sync_committed' AFTER the
        synchronous path fully commits, so a crash leaves it retryable."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO ingested_events "
                "(subject_id, event_id, observed_at, status, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (subject_id, event_id, _iso(observed_at), status, _iso(utc_now())),
            )
            self._commit_if_needed()
            return cur.rowcount > 0

    def get_event(self, subject_id: str, event_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM ingested_events WHERE subject_id=? AND event_id=?",
                (subject_id, event_id),
            ).fetchone()
            return dict(row) if row else None

    def set_event_status(self, subject_id: str, event_id: str, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE ingested_events SET status=? WHERE subject_id=? AND event_id=?",
                (status, subject_id, event_id),
            )
            self._commit_if_needed()

    # -- observations (observation-level idempotency) ------------------------

    def insert_observations(self, observations: List[Observation]) -> List[Observation]:
        """Insert evidence rows; duplicates are ignored. Returns the list of
        observations that were actually NEWLY inserted (the caller reconciles
        exactly those, so a retried event never double-records transitions)."""
        inserted: List[Observation] = []
        with self._lock:
            for obs in observations:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO observations "
                    "(subject_id, event_id, observation_index, type, category, key, value, "
                    " source_type, source_platform, source_session_id, source_message_id, "
                    " observed_at, time_expression, certainty, confidence, raw_payload, details_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        obs.subject_id,
                        obs.event_id,
                        obs.observation_index,
                        obs.type,
                        obs.category,
                        obs.key,
                        obs.value,
                        obs.source.type,
                        obs.source.platform,
                        obs.source.session_id,
                        obs.source.message_id,
                        _iso(obs.observed_at),
                        obs.time_expression,
                        obs.certainty,
                        obs.confidence,
                        obs.raw_payload,
                        json.dumps(obs.details or {}, ensure_ascii=False, sort_keys=True),
                        _iso(utc_now()),
                    ),
                )
                # rowcount is the reliable signal for INSERT OR IGNORE:
                # 1 = inserted, 0 = duplicate ignored.
                if cur.rowcount > 0:
                    inserted.append(obs)
            self._commit_if_needed()
        return inserted

    def count_event_observations(self, subject_id: str, event_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM observations WHERE subject_id=? AND event_id=?",
                (subject_id, event_id),
            ).fetchone()
        return int(row[0])

    # -- reconcile tracking (crash recovery) -----------------------------------

    def is_observation_applied(self, subject_id: str, event_id: str,
                               observation_index: int) -> bool:
        """True when this observation was already reconciled (tombstone)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM observation_applications "
                "WHERE subject_id=? AND event_id=? AND observation_index=?",
                (subject_id, event_id, observation_index),
            ).fetchone()
        return row is not None

    def mark_observation_applied(self, subject_id: str, event_id: str,
                                 observation_index: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO observation_applications "
                "(subject_id, event_id, observation_index) VALUES (?, ?, ?)",
                (subject_id, event_id, observation_index),
            )
            self._commit_if_needed()

    def get_unreconciled_observations(
        self, subject_id: str, event_id: str
    ) -> List[Observation]:
        """Observations persisted but not yet reconciled — the crash window
        between insert and reconcile. Replayed on the next observe of the
        event, so no state is ever permanently lost."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM observations WHERE subject_id=? AND event_id=? "
                "AND reconciled=0 ORDER BY observed_at, observation_index",
                (subject_id, event_id),
            ).fetchall()
        return [self._obs_from_row(dict(r)) for r in rows]

    def mark_observations_reconciled(
        self, subject_id: str, event_id: str, observations: List[Observation]
    ) -> None:
        with self._lock:
            for obs in observations:
                self._conn.execute(
                    "UPDATE observations SET reconciled=1 "
                    "WHERE subject_id=? AND event_id=? AND observation_index=?",
                    (subject_id, event_id, obs.observation_index),
                )
            self._commit_if_needed()

    def get_observations(self, subject_id: str, limit: int = 200) -> List[Observation]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM observations WHERE subject_id=? ORDER BY observed_at DESC, id DESC LIMIT ?",
                (subject_id, limit),
            ).fetchall()
        return [self._obs_from_row(dict(r)) for r in rows]

    def get_observation_by_id(self, obs_id: int) -> Optional[Observation]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM observations WHERE id=?", (obs_id,)
            ).fetchone()
        return self._obs_from_row(dict(row)) if row else None

    def get_observation_by_key(
        self, subject_id: str, event_id: str, observation_index: int
    ) -> Optional[Observation]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM observations "
                "WHERE subject_id=? AND event_id=? AND observation_index=?",
                (subject_id, event_id, observation_index),
            ).fetchone()
        return self._obs_from_row(dict(row)) if row else None

    def get_observations_filtered(
        self,
        subject_id: str,
        *,
        since: str = "",
        categories: Optional[List[str]] = None,
        key: str = "",
        limit: int = 200,
    ) -> List[Observation]:
        sql = "SELECT * FROM observations WHERE subject_id=?"
        args: List[Any] = [subject_id]
        if since:
            sql += " AND observed_at >= ?"
            args.append(since)
        if categories:
            placeholders = ",".join("?" * len(categories))
            sql += f" AND category IN ({placeholders})"
            args.extend(categories)
        if key:
            sql += " AND key=?"
            args.append(key)
        sql += " ORDER BY observed_at DESC, id DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [self._obs_from_row(dict(r)) for r in rows]

    def get_observation_id(
        self, subject_id: str, event_id: str, observation_index: int
    ) -> Optional[int]:
        """Resolve the persisted observations.id for an evidence key
        (subject/event/index). Returns None when the row does not exist."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM observations "
                "WHERE subject_id=? AND event_id=? AND observation_index=?",
                (subject_id, event_id, observation_index),
            ).fetchone()
        return int(row["id"]) if row else None

    @staticmethod
    def _obs_from_row(row: Dict[str, Any]) -> Observation:
        details: Dict[str, Any] = {}
        raw_details = row.get("details_json")
        if isinstance(raw_details, str) and raw_details.strip():
            try:
                parsed = json.loads(raw_details)
                if isinstance(parsed, dict):
                    details = parsed
            except (ValueError, TypeError):
                pass
        return Observation(
            subject_id=row["subject_id"],
            event_id=row["event_id"],
            observation_index=row["observation_index"],
            type=row["type"],
            category=row["category"],
            key=row["key"],
            value=row["value"],
            certainty=row["certainty"],
            time_expression=row["time_expression"],
            source=Source(
                type=row["source_type"],
                platform=row["source_platform"],
                session_id=row["source_session_id"],
                message_id=row["source_message_id"],
            ),
            observed_at=parse_dt(row["observed_at"]),
            confidence=row["confidence"],
            raw_payload=row["raw_payload"],
            details=details,
        )

    def get_activity_times(self, subject_id: str, since: datetime) -> List[datetime]:
        """Semantic times of the subject's observations since ``since`` (any
        source except assistant questions), used to find rest gaps."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT observed_at FROM observations WHERE subject_id=? AND observed_at >= ? "
                "AND source_type != 'assistant_question' ORDER BY observed_at",
                (subject_id, _iso(since)),
            ).fetchall()
        return [parse_dt(r["observed_at"]) for r in rows]

    # -- states --------------------------------------------------------------

    def get_states(self, subject_id: str) -> List[State]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM states WHERE subject_id=? ORDER BY updated_at DESC",
                (subject_id,),
            ).fetchall()
        return [State.from_dict(dict(r)) for r in rows]

    def get_states_filtered(
        self,
        subject_id: str,
        *,
        since: str = "",
        categories: Optional[List[str]] = None,
        key: str = "",
        limit: int = 200,
    ) -> List[State]:
        sql = "SELECT * FROM states WHERE subject_id=?"
        args: List[Any] = [subject_id]
        if since:
            sql += " AND last_observed_at >= ?"
            args.append(since)
        if categories:
            placeholders = ",".join("?" * len(categories))
            sql += f" AND category IN ({placeholders})"
            args.extend(categories)
        if key:
            sql += " AND key=?"
            args.append(key)
        sql += " ORDER BY last_observed_at DESC, updated_at DESC LIMIT ?"
        args.append(max(1, min(int(limit), 500)))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [State.from_dict(dict(r)) for r in rows]

    def get_state(self, subject_id: str, category: str, key: str) -> Optional[State]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM states WHERE subject_id=? AND category=? AND key=? "
                "ORDER BY updated_at DESC LIMIT 1",
                (subject_id, category, key),
            ).fetchone()
        return State.from_dict(dict(row)) if row else None

    def get_latest_state_by_key(self, subject_id: str, key: str) -> Optional[State]:
        """Latest state with this key across ALL categories and statuses."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM states WHERE subject_id=? AND key=? "
                "ORDER BY updated_at DESC LIMIT 1",
                (subject_id, key),
            ).fetchone()
        return State.from_dict(dict(row)) if row else None

    def get_active_states(self, subject_id: str) -> List[State]:
        states = self.get_states(subject_id)
        return [s for s in states if s.status not in StateStatus.TERMINAL]

    def insert_state(self, state: State) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO states "
                "(state_id, subject_id, category, key, value, status, certainty, "
                " valid_from, valid_until, relevant_until, followup_relevant, "
                " snapshot_priority, created_at, updated_at, last_observed_at, "
                " last_observation_key, details_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    state.state_id,
                    state.subject_id,
                    state.category,
                    state.key,
                    state.value,
                    state.status,
                    state.certainty,
                    _iso(state.valid_from),
                    _iso(state.valid_until),
                    _iso(state.relevant_until),
                    int(state.followup_relevant),
                    state.snapshot_priority,
                    _iso(state.created_at),
                    _iso(state.updated_at),
                    _iso(state.last_observed_at),
                    state.last_observation_key,
                    json.dumps(state.details or {}, ensure_ascii=False, sort_keys=True),
                ),
            )
            self._commit_if_needed()

    def record_transition(self, transition: StateTransition) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO state_transitions "
                "(state_id, subject_id, from_status, to_status, reason, "
                " source_observation_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    transition.state_id,
                    transition.subject_id,
                    transition.from_status,
                    transition.to_status,
                    transition.reason,
                    transition.source_observation_id,
                    _iso(transition.created_at),
                ),
            )
            self._commit_if_needed()

    def get_transitions(self, state_id: str) -> List[StateTransition]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM state_transitions WHERE state_id=? ORDER BY id",
                (state_id,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            out.append(
                StateTransition(
                    state_id=d["state_id"],
                    subject_id=d["subject_id"],
                    from_status=d["from_status"],
                    to_status=d["to_status"],
                    reason=d["reason"],
                    source_observation_id=d["source_observation_id"],
                    created_at=parse_dt(d["created_at"]),
                )
            )
        return out

    def get_state_by_id(self, state_id: str) -> Optional[State]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM states WHERE state_id=?", (state_id,)
            ).fetchone()
        return State.from_dict(dict(row)) if row else None

    # -- diagnostics ----------------------------------------------------------

    def counts(self) -> Dict[str, int]:
        with self._lock:
            out = {}
            for table in ("ingested_events", "observations", "states", "state_transitions"):
                out[table] = self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        return out

    # -- sleep episodes ---------------------------------------------------------

    def insert_sleep_episode(self, ep: SleepEpisode) -> bool:
        """Insert once per (event, index); returns False when it already exists."""
        now = _iso(utc_now())
        opt = lambda dt: _iso(dt) if dt else None  # noqa: E731
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO sleep_episodes (episode_id, subject_id, event_id, idx, wake_date, "
                "start_at, end_at, duration_min, start_basis, end_basis, duration_basis, observed_at, "
                "source_text, source_message_id, status, superseded_by, created_at, updated_at, offset_min) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (ep.episode_id, ep.subject_id, ep.event_id, ep.index, ep.wake_date, opt(ep.start_at),
                 opt(ep.end_at), ep.duration_min, ep.start_basis, ep.end_basis, ep.duration_basis,
                 _iso(ep.observed_at), ep.source_text, ep.source_message_id, ep.status, ep.superseded_by,
                 now, now, ep.offset_min))
            self._commit_if_needed()
            return cur.rowcount == 1

    def get_sleep_episodes(self, subject_id: str, since_date: str = "", status: str = "") -> List[SleepEpisode]:
        sql = "SELECT * FROM sleep_episodes WHERE subject_id=? AND wake_date >= ?"
        args: List[Any] = [subject_id, since_date or ""]
        if status:
            sql += " AND status=?"
            args.append(status)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY wake_date, COALESCE(end_at, ''), observed_at", args).fetchall()
        return self._episodes_from_rows(rows)

    def get_sleep_episode(self, episode_id: str) -> Optional[SleepEpisode]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM sleep_episodes WHERE episode_id=?", (episode_id,)).fetchall()
        found = self._episodes_from_rows(rows)
        return found[0] if found else None

    @staticmethod
    def _episodes_from_rows(rows) -> List[SleepEpisode]:
        opt = lambda v: parse_dt(v) if v else None  # noqa: E731
        return [SleepEpisode(
            subject_id=r["subject_id"], event_id=r["event_id"], index=r["idx"], wake_date=r["wake_date"],
            start_at=opt(r["start_at"]), end_at=opt(r["end_at"]), duration_min=r["duration_min"],
            start_basis=r["start_basis"], end_basis=r["end_basis"], duration_basis=r["duration_basis"],
            observed_at=parse_dt(r["observed_at"]), source_text=r["source_text"],
            source_message_id=r["source_message_id"], status=r["status"], superseded_by=r["superseded_by"],
            offset_min=r["offset_min"],
        ) for r in rows]

    def supersede_sleep_episode(self, episode_id: str, by: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sleep_episodes SET status='superseded', superseded_by=?, updated_at=? WHERE episode_id=?",
                (by, _iso(utc_now()), episode_id))
            self._commit_if_needed()

    def restore_sleep_episode(self, episode_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE sleep_episodes SET status='active', superseded_by='', updated_at=? WHERE episode_id=?",
                (_iso(utc_now()), episode_id))
            self._commit_if_needed()

    def insert_sleep_audit(self, entry: Dict[str, Any]) -> int:
        cols = ("subject_id", "episode_id", "wake_date", "action", "actor", "reason", "before_status",
                "before_superseded_by", "after_status", "after_superseded_by")
        with self._lock:
            cur = self._conn.execute(
                f"INSERT INTO sleep_audit ({', '.join(cols)}, at) VALUES ({', '.join('?' * len(cols))}, ?)",
                [str(entry.get(c) or "") for c in cols] + [_iso(utc_now())])
            self._commit_if_needed()
            return int(cur.lastrowid)

    def get_sleep_audit(self, subject_id: str, since_date: str = "", episode_id: str = "",
                        limit: int = 200) -> List[Dict[str, Any]]:
        sql, args = "SELECT * FROM sleep_audit WHERE subject_id=? AND wake_date >= ?", [subject_id, since_date or ""]
        if episode_id:
            sql += " AND episode_id=?"
            args.append(episode_id)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY id DESC LIMIT ?", args + [limit]).fetchall()
        return [dict(r) for r in rows]

    def has_recent_symptom_report(
        self,
        subject_id: str,
        key: str,
        status: str,
        at: datetime,
        window_seconds: int = 300,
    ) -> bool:
        """Return True if an identical (subject, symptom key, status) report already
        exists within ±window_seconds of ``at`` without an intervening status change."""
        lo = _iso(at - timedelta(seconds=window_seconds))
        hi = _iso(at + timedelta(seconds=window_seconds))
        target_ts = parse_dt(_iso(at))
        with self._lock:
            rows = self._conn.execute(
                "SELECT at, payload_json FROM life_reports "
                "WHERE subject_id=? AND kind='symptom' AND at >= ? AND at <= ? ORDER BY at",
                (subject_id, lo, hi),
            ).fetchall()
        nearby = []
        for r in rows:
            try:
                p = json.loads(r["payload_json"])
            except Exception:
                continue
            if p.get("key") != key:
                continue
            nearby.append((parse_dt(r["at"]), p.get("status")))
        for r_at, r_status in nearby:
            if r_status != status:
                continue
            if r_at == target_ts:
                return True
            t_lo, t_hi = (r_at, target_ts) if r_at <= target_ts else (target_ts, r_at)
            if not any(o_status != status and t_lo <= o_at <= t_hi for o_at, o_status in nearby):
                return True
        return False

    def insert_report(self, report) -> bool:
        """Keep a checked dose/workout report; a replayed event is a no-op (False)."""
        now = _iso(utc_now())
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO life_reports (report_id, subject_id, kind, event_id, idx, at, payload_json, "
                "source_text, source_message_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (report.report_id, report.subject_id, report.kind, report.event_id, report.index, _iso(report.at),
                 json.dumps(report.payload, ensure_ascii=False, sort_keys=True), report.source_text[:2000],
                 report.source_message_id, now, now))
            self._commit_if_needed()
            return cur.rowcount == 1

    def get_reports(
        self,
        subject_id: str = "",
        kind: str = "",
        pending_only: bool = False,
        limit: int = 100,
        max_attempts: int = MAX_SYNC_ATTEMPTS,
    ) -> List[Dict[str, Any]]:
        sql, args = "SELECT * FROM life_reports WHERE 1=1", []
        if subject_id:
            sql += " AND subject_id=?"; args.append(subject_id)
        if kind:
            sql += " AND kind=?"; args.append(kind)
        if pending_only:
            sql += " AND sync_status='pending' AND attempts < ?"
            args.append(max_attempts)
            sql += " ORDER BY at ASC, created_at ASC LIMIT ?"
        else:
            sql += " ORDER BY at DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r, payload=json.loads(r["payload_json"])) for r in rows]

    def mark_report_sync(
        self,
        report_id: str,
        ok: bool,
        error: str = "",
        max_attempts: int = MAX_SYNC_ATTEMPTS,
    ) -> None:
        now = _iso(utc_now())
        with self._lock:
            if ok:
                self._conn.execute(
                    "UPDATE life_reports SET sync_status='sent', attempts=attempts+1, "
                    "last_error='', updated_at=? WHERE report_id=?",
                    (now, report_id),
                )
            else:
                self._conn.execute(
                    "UPDATE life_reports SET attempts=attempts+1, "
                    "sync_status=CASE WHEN attempts+1 >= ? THEN 'dead' ELSE 'pending' END, "
                    "last_error=?, updated_at=? WHERE report_id=?",
                    (max_attempts, error[:300], now, report_id),
                )
            self._commit_if_needed()

    def mark_report_dead(self, report_id: str, error: str = "") -> None:
        err = error[:300]
        with self._lock:
            self._conn.execute(
                "UPDATE life_reports SET sync_status='dead', "
                "last_error=CASE WHEN ? != '' THEN ? ELSE last_error END, "
                "updated_at=? WHERE report_id=?",
                (err, err, _iso(utc_now()), report_id),
            )
            self._commit_if_needed()

    def queue_sleep_sync(self, subject_id: str, wake_date: str, payload: Dict[str, Any]) -> bool:
        """Queue the day's total; a payload identical to what is already queued/sent is a no-op."""
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self._lock:
            row = self._conn.execute("SELECT payload_json FROM sleep_sync WHERE subject_id=? AND wake_date=?",
                                     (subject_id, wake_date)).fetchone()
            if row and row["payload_json"] == body:
                return False
            self._conn.execute(
                "INSERT INTO sleep_sync (subject_id, wake_date, payload_json, status, attempts, last_error, updated_at) "
                "VALUES (?,?,?,'pending',0,'',?) ON CONFLICT(subject_id, wake_date) DO UPDATE SET "
                "payload_json=excluded.payload_json, status='pending', attempts=0, last_error='', updated_at=excluded.updated_at",
                (subject_id, wake_date, body, _iso(utc_now())))
            self._commit_if_needed()
            return True

    def get_sleep_sync(
        self,
        subject_id: str = "",
        pending_only: bool = False,
        limit: int = 50,
        max_attempts: int = MAX_SYNC_ATTEMPTS,
    ) -> List[Dict[str, Any]]:
        sql, args = "SELECT * FROM sleep_sync WHERE 1=1", []
        if subject_id:
            sql += " AND subject_id=?"
            args.append(subject_id)
        if pending_only:
            sql += " AND status NOT IN ('sent', 'dead') AND attempts < ?"
            args.append(max_attempts)
        with self._lock:
            rows = self._conn.execute(sql + " ORDER BY wake_date ASC LIMIT ?", args + [limit]).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]

    def mark_sleep_sync(
        self,
        subject_id: str,
        wake_date: str,
        payload_json: str,
        ok: bool,
        error: str = "",
        max_attempts: int = MAX_SYNC_ATTEMPTS,
    ) -> None:
        now = _iso(utc_now())
        with self._lock:
            if ok:
                self._conn.execute(
                    "UPDATE sleep_sync SET status='sent', attempts=attempts+1, "
                    "last_error='', updated_at=? WHERE subject_id=? AND wake_date=? AND payload_json=?",
                    (now, subject_id, wake_date, payload_json),
                )
            else:
                self._conn.execute(
                    "UPDATE sleep_sync SET attempts=attempts+1, "
                    "status=CASE WHEN attempts+1 >= ? THEN 'dead' ELSE 'failed' END, "
                    "last_error=?, updated_at=? WHERE subject_id=? AND wake_date=? AND payload_json=?",
                    (max_attempts, error[:300], now, subject_id, wake_date, payload_json),
                )
            self._commit_if_needed()

    def mark_sleep_sync_dead(
        self,
        subject_id: str,
        wake_date: str,
        payload_json: str,
        error: str = "",
    ) -> None:
        err = error[:300]
        with self._lock:
            self._conn.execute(
                "UPDATE sleep_sync SET status='dead', "
                "last_error=CASE WHEN ? != '' THEN ? ELSE last_error END, "
                "updated_at=? WHERE subject_id=? AND wake_date=? AND payload_json=?",
                (err, err, _iso(utc_now()), subject_id, wake_date, payload_json),
            )
            self._commit_if_needed()

    def has_pending_health_sync(
        self,
        subjects: list[str] | tuple[str, ...],
        max_attempts: int = MAX_SYNC_ATTEMPTS,
    ) -> bool:
        clean = [s for s in subjects if s]
        if not clean:
            return False
        marks = ",".join("?" for _ in clean)
        with self._lock:
            s_hit = self._conn.execute(
                f"SELECT 1 FROM sleep_sync WHERE subject_id IN ({marks}) "
                "AND status NOT IN ('sent', 'dead') AND attempts < ? LIMIT 1",
                (*clean, max_attempts),
            ).fetchone()
            if s_hit is not None:
                return True
            r_hit = self._conn.execute(
                f"SELECT 1 FROM life_reports WHERE subject_id IN ({marks}) "
                "AND sync_status='pending' AND attempts < ? LIMIT 1",
                (*clean, max_attempts),
            ).fetchone()
            return r_hit is not None

    def reset_dead_sync(
        self,
        subjects: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, int]:
        clean = [s for s in (subjects or ()) if s]
        now = _iso(utc_now())
        with self._lock:
            if clean:
                marks = ",".join("?" for _ in clean)
                s_cur = self._conn.execute(
                    f"UPDATE sleep_sync SET status='pending', attempts=0, updated_at=? "
                    f"WHERE status='dead' AND subject_id IN ({marks})",
                    (now, *clean),
                )
                r_cur = self._conn.execute(
                    f"UPDATE life_reports SET sync_status='pending', attempts=0, updated_at=? "
                    f"WHERE sync_status='dead' AND subject_id IN ({marks})",
                    (now, *clean),
                )
            else:
                s_cur = self._conn.execute(
                    "UPDATE sleep_sync SET status='pending', attempts=0, updated_at=? WHERE status='dead'",
                    (now,),
                )
                r_cur = self._conn.execute(
                    "UPDATE life_reports SET sync_status='pending', attempts=0, updated_at=? "
                    "WHERE sync_status='dead'",
                    (now,),
                )
            self._commit_if_needed()
        return {"sleep_sync": int(s_cur.rowcount), "life_reports": int(r_cur.rowcount)}

    # -- retention pruning & purge (Phase 1) ------------------------------------

    def prune_expired(
        self,
        now: datetime,
        *,
        state_retention_days: int = 7,
        observation_retention_days: int = 30,
    ) -> Dict[str, int]:
        """Physically prune expired/terminal short-term states and aged observations.

        Never deletes ``sleep_episodes``, ``life_reports``, or ``sleep_audit``.
        """
        state_cutoff = _iso(now - timedelta(days=max(0, int(state_retention_days))))
        obs_cutoff = _iso(now - timedelta(days=max(0, int(observation_retention_days))))
        terminal = tuple(sorted(StateStatus.TERMINAL))
        placeholders = ",".join("?" for _ in terminal)
        with self._lock:
            old_state_ids = [
                r["state_id"]
                for r in self._conn.execute(
                    f"SELECT state_id FROM states WHERE status IN ({placeholders}) "
                    "AND relevant_until < ? AND updated_at < ?",
                    (*terminal, state_cutoff, state_cutoff),
                ).fetchall()
            ]
            pruned_transitions = 0
            pruned_states = 0
            if old_state_ids:
                id_marks = ",".join("?" for _ in old_state_ids)
                pruned_transitions = self._conn.execute(
                    f"DELETE FROM state_transitions WHERE state_id IN ({id_marks})",
                    tuple(old_state_ids),
                ).rowcount
                pruned_states = self._conn.execute(
                    f"DELETE FROM states WHERE state_id IN ({id_marks})",
                    tuple(old_state_ids),
                ).rowcount

            # Prune aged observations that are not backing any active state.
            old_obs = self._conn.execute(
                "SELECT id, subject_id, event_id, observation_index FROM observations "
                "WHERE observed_at < ?",
                (obs_cutoff,),
            ).fetchall()
            active_obs_keys = {
                (r["subject_id"], r["last_observation_key"])
                for r in self._conn.execute(
                    f"SELECT subject_id, last_observation_key FROM states "
                    f"WHERE status NOT IN ({placeholders}) AND last_observation_key != ''",
                    terminal,
                ).fetchall()
            }
            del_obs_ids: List[int] = []
            del_app_keys: List[tuple[str, str, int]] = []
            candidate_events: set[tuple[str, str]] = set()
            for r in old_obs:
                okey = f"{r['event_id']}:{r['observation_index']}"
                if (r["subject_id"], okey) in active_obs_keys:
                    continue
                del_obs_ids.append(r["id"])
                del_app_keys.append((r["subject_id"], r["event_id"], r["observation_index"]))
                candidate_events.add((r["subject_id"], r["event_id"]))

            pruned_observations = 0
            if del_obs_ids:
                obs_marks = ",".join("?" for _ in del_obs_ids)
                pruned_observations = self._conn.execute(
                    f"DELETE FROM observations WHERE id IN ({obs_marks})",
                    tuple(del_obs_ids),
                ).rowcount
                self._conn.executemany(
                    "DELETE FROM observation_applications "
                    "WHERE subject_id=? AND event_id=? AND observation_index=?",
                    del_app_keys,
                )

            # Remove aged ingested_events that have no remaining observations.
            pruned_events = self._conn.execute(
                "DELETE FROM ingested_events WHERE observed_at < ? "
                "AND NOT EXISTS (SELECT 1 FROM observations o "
                "WHERE o.subject_id = ingested_events.subject_id "
                "AND o.event_id = ingested_events.event_id)",
                (obs_cutoff,),
            ).rowcount
            self._commit_if_needed()

        return {
            "states": pruned_states,
            "state_transitions": pruned_transitions,
            "observations": pruned_observations,
            "ingested_events": pruned_events,
        }

    def _match_purge_sleep_sync(
        self,
        subject_id: str | None,
        before_iso: str | None,
        event_prefix: str | None,
        matched_ep_rows: list[sqlite3.Row],
    ) -> set[tuple[str, str]]:
        sync_pairs: set[tuple[str, str]] = set()
        matched_ep_set = {r["episode_id"] for r in matched_ep_rows}
        touched_days = {(r["subject_id"], r["wake_date"]) for r in matched_ep_rows}
        for subj, wdate in touched_days:
            has_row = self._conn.execute(
                "SELECT 1 FROM sleep_sync WHERE subject_id=? AND wake_date=?",
                (subj, wdate),
            ).fetchone()
            if has_row is None:
                continue
            all_eps = self._conn.execute(
                "SELECT episode_id FROM sleep_episodes WHERE subject_id=? AND wake_date=?",
                (subj, wdate),
            ).fetchall()
            if all(r["episode_id"] in matched_ep_set for r in all_eps):
                sync_pairs.add((subj, wdate))
        if not event_prefix:
            ss_w: list[str] = []
            ss_p: list[Any] = []
            if subject_id:
                ss_w.append("subject_id=?")
                ss_p.append(subject_id)
            if before_iso:
                ss_w.append("updated_at<?")
                ss_p.append(before_iso)
            if ss_w:
                for r in self._conn.execute(
                    "SELECT subject_id, wake_date FROM sleep_sync WHERE " + " AND ".join(ss_w),
                    tuple(ss_p),
                ).fetchall():
                    sync_pairs.add((r["subject_id"], r["wake_date"]))
        return sync_pairs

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
        """Targeted cleanup of dev/test dummy data or aged records.

        Defaults to ``dry_run=True`` so callers always inspect counts before deleting.
        Never touches append-only ``sleep_audit``.
        """
        has_filter = any([
            subject_id,
            before is not None,
            source_platform,
            event_prefix,
            reset_all,
        ])
        if not has_filter:
            raise ValueError(
                "purge requires at least one filter (subject_id, before, "
                "source_platform, event_prefix) or reset_all=True"
            )

        before_iso = _iso(before) if before is not None else None
        with self._lock:
            if reset_all:
                tables = [
                    "ingested_events",
                    "observations",
                    "observation_applications",
                    "states",
                    "state_transitions",
                ]
                if include_sleep_and_reports:
                    tables.extend(["sleep_episodes", "life_reports", "sleep_sync"])
                counts = {
                    t: self._conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in tables
                }
                if not dry_run:
                    for t in tables:
                        self._conn.execute(f"DELETE FROM {t}")
                    self._commit_if_needed()
                return {"dry_run": dry_run, "mode": "reset_all", "matched": counts}

            # Identify matching observations first.
            obs_where: List[str] = []
            obs_params: List[Any] = []
            if subject_id:
                obs_where.append("subject_id=?")
                obs_params.append(subject_id)
            if before_iso:
                obs_where.append("observed_at<?")
                obs_params.append(before_iso)
            if source_platform:
                obs_where.append("source_platform=?")
                obs_params.append(source_platform)
            if event_prefix:
                obs_where.append("event_id LIKE ?")
                obs_params.append(f"{event_prefix}%")

            obs_sql = "SELECT id, subject_id, event_id, observation_index FROM observations"
            if obs_where:
                obs_sql += " WHERE " + " AND ".join(obs_where)
            matched_obs = self._conn.execute(obs_sql, tuple(obs_params)).fetchall()
            matched_obs_ids = [r["id"] for r in matched_obs]
            matched_obs_keys = {
                (r["subject_id"], f"{r['event_id']}:{r['observation_index']}")
                for r in matched_obs
            }
            matched_event_pairs = {(r["subject_id"], r["event_id"]) for r in matched_obs}

            # Also match ingested_events directly when source_platform is not restricting to observations.
            ev_where: List[str] = []
            ev_params: List[Any] = []
            if not source_platform:
                if subject_id:
                    ev_where.append("subject_id=?")
                    ev_params.append(subject_id)
                if before_iso:
                    ev_where.append("observed_at<?")
                    ev_params.append(before_iso)
                if event_prefix:
                    ev_where.append("event_id LIKE ?")
                    ev_params.append(f"{event_prefix}%")
                if ev_where:
                    for r in self._conn.execute(
                        "SELECT subject_id, event_id FROM ingested_events WHERE "
                        + " AND ".join(ev_where),
                        tuple(ev_params),
                    ).fetchall():
                        matched_event_pairs.add((r["subject_id"], r["event_id"]))

            # Identify matching states (either directly matching subject/before/event_prefix,
            # or whose last_observation_key came from a matched observation).
            matched_state_ids: set[str] = set()
            if not source_platform and not event_prefix:
                st_where: List[str] = []
                st_params: List[Any] = []
                if subject_id:
                    st_where.append("subject_id=?")
                    st_params.append(subject_id)
                if before_iso:
                    st_where.append("last_observed_at<?")
                    st_params.append(before_iso)
                if st_where:
                    for r in self._conn.execute(
                        "SELECT state_id FROM states WHERE " + " AND ".join(st_where),
                        tuple(st_params),
                    ).fetchall():
                        matched_state_ids.add(r["state_id"])
            if event_prefix:
                st_w = ["last_observation_key LIKE ?"]
                st_p: List[Any] = [f"{event_prefix}%"]
                if subject_id:
                    st_w.append("subject_id=?")
                    st_p.append(subject_id)
                if before_iso:
                    st_w.append("last_observed_at<?")
                    st_p.append(before_iso)
                for r in self._conn.execute(
                    "SELECT state_id FROM states WHERE " + " AND ".join(st_w),
                    tuple(st_p),
                ).fetchall():
                    matched_state_ids.add(r["state_id"])
            if matched_obs_keys:
                for subj, okey in matched_obs_keys:
                    for r in self._conn.execute(
                        "SELECT state_id FROM states WHERE subject_id=? AND last_observation_key=?",
                        (subj, okey),
                    ).fetchall():
                        matched_state_ids.add(r["state_id"])

            # Optional sleep_episodes / life_reports / sleep_sync cleanup.
            matched_ep_ids: List[str] = []
            matched_rep_ids: List[str] = []
            matched_sync_pairs: set[tuple[str, str]] = set()
            if include_sleep_and_reports and not source_platform:
                ep_w: List[str] = []
                ep_p: List[Any] = []
                if subject_id:
                    ep_w.append("subject_id=?")
                    ep_p.append(subject_id)
                if before_iso:
                    ep_w.append("observed_at<?")
                    ep_p.append(before_iso)
                if event_prefix:
                    ep_w.append("event_id LIKE ?")
                    ep_p.append(f"{event_prefix}%")
                if ep_w:
                    matched_ep_rows = self._conn.execute(
                        "SELECT episode_id, subject_id, wake_date FROM sleep_episodes WHERE "
                        + " AND ".join(ep_w),
                        tuple(ep_p),
                    ).fetchall()
                    matched_ep_ids = [r["episode_id"] for r in matched_ep_rows]
                    rep_w = [w.replace("observed_at", "at") for w in ep_w]
                    matched_rep_ids = [
                        r["report_id"]
                        for r in self._conn.execute(
                            "SELECT report_id FROM life_reports WHERE " + " AND ".join(rep_w),
                            tuple(ep_p),
                        ).fetchall()
                    ]
                    matched_sync_pairs = self._match_purge_sleep_sync(
                        subject_id, before_iso, event_prefix, matched_ep_rows
                    )

            tr_count = 0
            if matched_state_ids:
                marks = ",".join("?" for _ in matched_state_ids)
                tr_count = self._conn.execute(
                    f"SELECT COUNT(*) FROM state_transitions WHERE state_id IN ({marks})",
                    tuple(matched_state_ids),
                ).fetchone()[0]

            counts: Dict[str, int] = {
                "observations": len(matched_obs_ids),
                "ingested_events": len(matched_event_pairs),
                "states": len(matched_state_ids),
                "state_transitions": tr_count,
            }
            if include_sleep_and_reports:
                counts["sleep_episodes"] = len(matched_ep_ids)
                counts["life_reports"] = len(matched_rep_ids)
                counts["sleep_sync"] = len(matched_sync_pairs)

            if not dry_run:
                if matched_state_ids:
                    marks = ",".join("?" for _ in matched_state_ids)
                    self._conn.execute(
                        f"DELETE FROM state_transitions WHERE state_id IN ({marks})",
                        tuple(matched_state_ids),
                    )
                    self._conn.execute(
                        f"DELETE FROM states WHERE state_id IN ({marks})",
                        tuple(matched_state_ids),
                    )
                if matched_obs_ids:
                    marks = ",".join("?" for _ in matched_obs_ids)
                    self._conn.execute(
                        f"DELETE FROM observations WHERE id IN ({marks})",
                        tuple(matched_obs_ids),
                    )
                    self._conn.executemany(
                        "DELETE FROM observation_applications "
                        "WHERE subject_id=? AND event_id=? AND observation_index=?",
                        [(r["subject_id"], r["event_id"], r["observation_index"]) for r in matched_obs],
                    )
                if matched_event_pairs:
                    self._conn.executemany(
                        "DELETE FROM ingested_events WHERE subject_id=? AND event_id=?",
                        list(matched_event_pairs),
                    )
                if matched_ep_ids:
                    marks = ",".join("?" for _ in matched_ep_ids)
                    self._conn.execute(
                        f"DELETE FROM sleep_episodes WHERE episode_id IN ({marks})",
                        tuple(matched_ep_ids),
                    )
                if matched_rep_ids:
                    marks = ",".join("?" for _ in matched_rep_ids)
                    self._conn.execute(
                        f"DELETE FROM life_reports WHERE report_id IN ({marks})",
                        tuple(matched_rep_ids),
                    )
                if matched_sync_pairs:
                    self._conn.executemany(
                        "DELETE FROM sleep_sync WHERE subject_id=? AND wake_date=?",
                        sorted(matched_sync_pairs),
                    )
                self._commit_if_needed()

        return {"dry_run": dry_run, "mode": "filtered", "matched": counts}

    def dump_json(self) -> str:
        with self._lock:
            payload = {}
            for table in ("ingested_events", "observations", "states", "state_transitions"):
                rows = self._conn.execute(f"SELECT * FROM {table}").fetchall()
                payload[table] = [dict(r) for r in rows]
        return json.dumps(payload, ensure_ascii=False, indent=2, default=str)
