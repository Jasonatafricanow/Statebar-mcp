"""Plan state transitions from observations and current state.

Input : Observation + current Canonical State + Ontology + time
Output: TransitionIntent[] — never writes the database.

Phase 1 implements the interaction vertical slice (V2 §20):

    user interaction → strong evidence of awake
    awake INCOMPATIBLE sleeping
    → SUPERSEDE sleeping + ESTABLISH/UPDATE awake (confirmation only —
      NEVER claims a precise wake time, V2-T6).

Phase 2 (migration of the V1 business rules, V2 §22) adds the plan and
symptom slices:

    plan / cancel / activity(plan completion) → PLAN_LIFECYCLE intents
        ESTABLISH (tentative/planned), UPDATE (planned/cancelled/completed),
        SUPERSEDE+ESTABLISH (reschedule to a new window);
    symptom / resolve → SYMPTOM_LIFECYCLE intents
        ESTABLISH (active), UPDATE (re-affirmed active / improving /
        resolved).

Every other observation returns NO intents; the Reconciler then falls back
to the V1 rule handlers (remaining rules stay alive during migration,
V2 §14/§18).
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import List, Optional, Tuple

from . import lifecycle, state_rules
from .extractor.activity_emotion_guard import (
    ACTIVITY_PHASE_ACTIVE,
    ACTIVITY_PHASE_COMPLETED,
    FOLLOWUP_EMOTIONS,
    INTENSITY_MODERATE,
    emotion_valence,
    is_completed_activity_value,
)
from .models import (
    Certainty,
    IntentAction,
    Observation,
    ObservationType,
    SourceType,
    State,
    StateStatus,
    TimeExpr,
    TransitionIntent,
    dt_to_iso,
    utc_now,
)

logger = logging.getLogger(__name__)

# Value marker for awake states established by interaction evidence (no
# wake-time claim). Explicit user language upgrades it back to "awake".
AWAKE_CONFIRMED = "awake_confirmed"

_PLAN_STATUSES = (StateStatus.TENTATIVE, StateStatus.PLANNED, StateStatus.PENDING)


class TransitionPlanner:
    """Produces TransitionIntents from observations. Stateless and
    side-effect free (pure function over its inputs + injected clock)."""

    def __init__(self, now_fn=utc_now, day_fn=None):
        self._now_fn = now_fn
        # day_fn(subject_id, at) -> the user's subjective date (sleep-based), or None.
        self._day_fn = day_fn

    def _now(self):
        return self._now_fn()

    def _day_anchor(self, obs: Observation):
        return self._day_fn(obs.subject_id, obs.observed_at) if self._day_fn else None

    def infer(
        self, obs: Observation, states: List[State]
    ) -> Tuple[List[TransitionIntent], bool]:
        """Return (intents, handled). handled=True means this observation is
        owned by the inference path and the V1 rule handlers must be
        skipped even if the intents are empty or all blocked."""
        if obs.source.type == SourceType.ASSISTANT_QUESTION:
            # S1 (also enforced in Reconciler.apply before this gate):
            # assistant content never creates or changes user state.
            return [], False
        # R9 (evidence precedence, unified — V2 §22): explicit CONFIRMED
        # language upgrades inferred/estimated states of the same key. Runs
        # for EVERY observation type, owned by inference or not; the V1
        # generic handler was retired.
        r9 = self._infer_r9(obs, states)
        if state_rules.is_interaction_observation(obs):
            return self._infer_interaction(obs, states) + r9, True
        if obs.type in (ObservationType.PLAN, ObservationType.CANCEL):
            return self._infer_plan(obs, states) + r9, True
        if obs.type == ObservationType.EMOTION or (
            obs.type == ObservationType.RESOLVE and obs.category == "emotion"
        ):
            return self._infer_emotion(obs, states) + r9, True
        if obs.type == ObservationType.RESOLVE and obs.category == "activity":
            return self._infer_activity(obs, states) + r9, True
        if obs.type in (ObservationType.SYMPTOM, ObservationType.RESOLVE):
            return self._infer_symptom(obs, states) + r9, True
        if obs.type == ObservationType.ACTIVITY:
            return self._infer_activity(obs, states) + r9, True
        return r9, False

    def _infer_r9(
        self, obs: Observation, states: List[State]
    ) -> List[TransitionIntent]:
        """R9 evidence precedence (unified rule): explicit CONFIRMED user
        language supersedes any inferred/estimated state of the same key.

        Mirrors the retired V1 ``_apply_r9`` handler exactly (non-terminal
        targets, INFERRED/ESTIMATED certainty, same key, not stale) so the
        precedence rule is ontology+inference driven everywhere."""
        if obs.certainty != Certainty.CONFIRMED or not obs.key:
            return []
        intents: List[TransitionIntent] = []
        evidence = [f"{obs.event_id}:{obs.observation_index}"]
        for s in states:
            if s.status in StateStatus.TERMINAL:
                continue
            if s.certainty in (Certainty.INFERRED, Certainty.ESTIMATED) and s.key == obs.key:
                if obs.observed_at < s.last_observed_at:
                    continue
                intents.append(
                    TransitionIntent(
                        action=IntentAction.UPDATE,
                        reason="R9 explicit user description supersedes inference",
                        evidence=evidence,
                        target_state_id=s.state_id,
                        target_category=s.category,
                        target_key=s.key,
                        certainty=Certainty.CONFIRMED,
                        value=obs.value or s.value,
                    )
                )
        return intents

    # -- phase 1 slice: interaction → awake -----------------------------------

    def _infer_interaction(self, obs: Observation, states: List[State]) -> List[TransitionIntent]:
        intents: List[TransitionIntent] = []
        evidence = [f"{obs.event_id}:{obs.observation_index}"]

        sleeping_states = [
            s for s in states
            if s.category == "sleep" and s.key == "sleeping"
            and s.status not in StateStatus.TERMINAL
        ]

        # Evidence precedence (V2 §10.3): behavioral inference is the
        # WEAKEST evidence. An explicit sleep claim at the same-or-later
        # semantic time (e.g. "我睡了" in this very event) wins — no awake
        # inference may contradict it. This also blocks delayed interactions
        # from superseding newer sleep (V2-T5).
        if any(s.last_observed_at >= obs.observed_at for s in sleeping_states):
            logger.debug(
                "interaction inference blocked: explicit sleep claim at >= "
                "%s owns the state", obs.observed_at.isoformat(),
            )
            return intents

        # INCOMPATIBLE(awake, sleeping): any active sleep state must go.
        for state in sleeping_states:
            intents.append(
                TransitionIntent(
                    action=IntentAction.SUPERSEDE,
                    reason="interactive_activity implies current wakefulness (V2 ontology)",
                    evidence=evidence,
                    target_state_id=state.state_id,
                    target_category=state.category,
                    target_key=state.key,
                )
            )

        # Awake: confirm presence without claiming a wake time (V2-T6).
        awake = next(
            (
                s for s in states
                if s.category == "sleep" and s.key == "awake"
                and s.status not in StateStatus.TERMINAL
            ),
            None,
        )
        if awake is None:
            intents.append(
                TransitionIntent(
                    action=IntentAction.ESTABLISH,
                    reason="interactive_activity implies current wakefulness (V2 ontology)",
                    evidence=evidence,
                    category="sleep",
                    key="awake",
                    value=AWAKE_CONFIRMED,
                    status=StateStatus.ACTIVE,
                    certainty=Certainty.OBSERVED,
                    snapshot_priority=4,
                )
            )
        else:
            intents.append(
                TransitionIntent(
                    action=IntentAction.UPDATE,
                    reason="re-confirmed awake by new interactive activity (V2)",
                    evidence=evidence,
                    target_state_id=awake.state_id,
                    target_category=awake.category,
                    target_key=awake.key,
                    # no semantic change — pure confirmation refresh (touch)
                    value="",
                    status="",
                    certainty="",
                )
            )
        return intents

    # -- phase 2 slice: plans (PLAN_LIFECYCLE, V1 R3/R5/R6 → ontology) --------

    def _plan_target(self, obs: Observation, states: List[State]) -> Optional[State]:
        plans = [
            s for s in states
            if s.category == "planning" and s.status in _PLAN_STATUSES
        ]
        if obs.key:
            for s in plans:
                if s.key == obs.key:
                    return s
            return None
        return max(plans, key=lambda s: s.updated_at) if plans else None

    @staticmethod
    def _latest_plan_for_key(states: List[State], key: str) -> Optional[State]:
        matches = [s for s in states if s.category == "planning" and s.key == key]
        if not matches:
            return None
        return max(matches, key=lambda s: s.updated_at)

    def _plan_establish(self, obs: Observation, evidence: List[str],
                        valid_until, relevant_until, reason: str) -> TransitionIntent:
        return TransitionIntent(
            action=IntentAction.ESTABLISH,
            reason=reason,
            evidence=evidence,
            category="planning",
            key=obs.key,
            value=obs.value or obs.key,
            status=(
                StateStatus.TENTATIVE
                if obs.certainty == Certainty.TENTATIVE
                else StateStatus.PLANNED
            ),
            certainty=obs.certainty,
            valid_from=obs.observed_at,
            valid_until=valid_until,
            relevant_until=relevant_until,
            snapshot_priority=3,
        )

    def _infer_plan(self, obs: Observation, states: List[State]) -> List[TransitionIntent]:
        intents: List[TransitionIntent] = []
        evidence = [f"{obs.event_id}:{obs.observation_index}"]

        if obs.type == ObservationType.CANCEL:
            plan = self._plan_target(obs, states)
            if plan is None:
                logger.info("R3: cancel with no active plan target; observation-only")
                return intents
            intents.append(
                TransitionIntent(
                    action=IntentAction.UPDATE,
                    reason="R3 plan cancelled (PLAN_LIFECYCLE)",
                    evidence=evidence,
                    target_state_id=plan.state_id,
                    target_category=plan.category,
                    target_key=plan.key,
                    status=StateStatus.CANCELLED,
                    # Explicit user cancellation confirms the cancelled state;
                    # otherwise "" = no certainty change.
                    certainty=(
                        Certainty.CONFIRMED
                        if obs.certainty == Certainty.CONFIRMED
                        else ""
                    ),
                    relevant_until=self._now() + timedelta(
                        hours=lifecycle.CANCEL_RELEVANT_HOURS
                    ),
                    followup_relevant=False,
                )
            )
            return intents

        # plan create / confirm / reschedule (R5 / R6 semantics).
        existing = self._latest_plan_for_key(states, obs.key)
        if existing is not None and obs.observed_at < existing.last_observed_at:
            return intents  # stale: newer evidence already owns this key

        if existing is not None and existing.status in _PLAN_STATUSES:
            _, new_until, new_relevant = lifecycle.semantic_window(
                obs.time_expression, obs.observed_at, self._now(),
                day_anchor=self._day_anchor(obs),
            )
            if new_until != existing.valid_until:
                # R6 reschedule: a new window supersedes the old episode.
                # ESTABLISH must come FIRST so the reconciler's stale-
                # creation guard does not see the old row rewritten by this
                # same observation.
                intents.append(
                    self._plan_establish(
                        obs, evidence, new_until, new_relevant,
                        "R6 reschedule: new window (PLAN_LIFECYCLE)",
                    )
                )
                intents.append(
                    TransitionIntent(
                        action=IntentAction.SUPERSEDE,
                        reason="R6 reschedule: old window superseded (PLAN_LIFECYCLE)",
                        evidence=evidence,
                        target_state_id=existing.state_id,
                        target_category=existing.category,
                        target_key=existing.key,
                    )
                )
                return intents
            if (
                obs.certainty in (Certainty.PLANNED, Certainty.CONFIRMED)
                and existing.status == StateStatus.TENTATIVE
            ):
                # R5: tentative → planned (same window).
                intents.append(
                    TransitionIntent(
                        action=IntentAction.UPDATE,
                        reason="R5 tentative plan confirmed to planned (PLAN_LIFECYCLE)",
                        evidence=evidence,
                        target_state_id=existing.state_id,
                        target_category=existing.category,
                        target_key=existing.key,
                        status=StateStatus.PLANNED,
                        certainty=obs.certainty,
                    )
                )
                return intents
            # re-affirm without semantic change: no intents (pure touch)
        else:
            # NOTE: terminal (completed/cancelled) plans are invisible here
            # (states = non-terminal only); the equal-timestamp resurrection
            # guard lives in the Reconciler (_is_stale_creation consults the
            # store across ALL statuses).
            _, valid_until, relevant_until = lifecycle.semantic_window(
                obs.time_expression, obs.observed_at, self._now(),
                day_anchor=self._day_anchor(obs),
            )
            intents.append(
                self._plan_establish(
                    obs, evidence, valid_until, relevant_until,
                    "plan created (PLAN_LIFECYCLE)",
                )
            )
        return intents

    def _infer_plan_completion(
        self, obs: Observation, states: List[State]
    ) -> List[TransitionIntent]:
        """R4's plan half: an activity observation with an active plan
        target completes the plan (PLAN_LIFECYCLE → completed)."""
        plan = self._plan_target(obs, states)
        if plan is None:
            return []
        return [
            TransitionIntent(
                action=IntentAction.UPDATE,
                reason="R4 plan completed (PLAN_LIFECYCLE)",
                evidence=[f"{obs.event_id}:{obs.observation_index}"],
                target_state_id=plan.state_id,
                target_category=plan.category,
                target_key=plan.key,
                status=StateStatus.COMPLETED,
                certainty="",  # no certainty change (see CANCEL intent)
            )
        ]

    # -- fine-grained activity slice (ACTIVITY_LIFECYCLE) ---------------------

    @staticmethod
    def _active_activity_target(obs: Observation, states: List[State]) -> Optional[State]:
        acts = [
            s for s in states
            if s.category == "activity" and s.status == StateStatus.ACTIVE
        ]
        if obs.key:
            matches = [s for s in acts if s.key == obs.key]
            return max(matches, key=lambda s: s.updated_at) if matches else None
        return max(acts, key=lambda s: s.updated_at) if acts else None

    @staticmethod
    def _latest_for_key_any_category(states: List[State], key: str) -> Optional[State]:
        matches = [s for s in states if s.key == key]
        if not matches:
            return None
        return max(matches, key=lambda s: s.updated_at)

    def _infer_activity(self, obs: Observation, states: List[State]) -> List[TransitionIntent]:
        """Fine-grained activity lifecycle: supports both ongoing (ACTIVE)
        activities with details and completed (COMPLETED) activities, plus
        R4 plan completion when an active plan matches the key."""
        evidence = [f"{obs.event_id}:{obs.observation_index}"]
        intents: List[TransitionIntent] = []

        # Explicit resolution of an ongoing activity -> COMPLETED
        if obs.type == ObservationType.RESOLVE:
            target = self._active_activity_target(obs, states)
            if target is None:
                return intents
            merged = {
                **target.details,
                **(obs.details or {}),
                "phase": ACTIVITY_PHASE_COMPLETED,
                "ended_at": dt_to_iso(obs.observed_at),
            }
            intents.append(
                TransitionIntent(
                    action=IntentAction.UPDATE,
                    reason="activity completed via resolve (ACTIVITY_LIFECYCLE)",
                    evidence=evidence,
                    target_state_id=target.state_id,
                    target_category=target.category,
                    target_key=target.key,
                    value=ACTIVITY_PHASE_COMPLETED,
                    status=StateStatus.COMPLETED,
                    certainty="",
                    relevant_until=lifecycle.relevant_until_for_activity(obs.observed_at),
                    details=merged,
                )
            )
            plan = self._plan_target(obs.clone(key=target.key), states)
            if plan is not None:
                intents.append(
                    TransitionIntent(
                        action=IntentAction.UPDATE,
                        reason="R4 plan completed (PLAN_LIFECYCLE)",
                        evidence=evidence,
                        target_state_id=plan.state_id,
                        target_category=plan.category,
                        target_key=plan.key,
                        status=StateStatus.COMPLETED,
                        certainty="",
                    )
                )
            return intents

        completed = is_completed_activity_value(obs.value, obs.details)
        category = obs.category or "activity"

        if completed:
            plan_intents = self._infer_plan_completion(obs, states) if category == "activity" else []
            active_act = self._active_activity_target(obs, states) if category == "activity" else None
            if plan_intents:
                intents.extend(plan_intents)
                if active_act is not None and obs.observed_at >= active_act.last_observed_at:
                    merged = {
                        **active_act.details,
                        **(obs.details or {}),
                        "phase": ACTIVITY_PHASE_COMPLETED,
                        "ended_at": dt_to_iso(obs.observed_at),
                    }
                    intents.append(
                        TransitionIntent(
                            action=IntentAction.UPDATE,
                            reason="activity completed (ACTIVITY_LIFECYCLE)",
                            evidence=evidence,
                            target_state_id=active_act.state_id,
                            target_category=active_act.category,
                            target_key=active_act.key,
                            value=obs.value or ACTIVITY_PHASE_COMPLETED,
                            status=StateStatus.COMPLETED,
                            certainty="",
                            relevant_until=lifecycle.relevant_until_for_activity(obs.observed_at),
                            details=merged,
                        )
                    )
                return intents

            existing = (
                active_act
                if active_act is not None
                else self._latest_for_key_any_category(states, obs.key)
            )
            if existing is not None and existing.status not in StateStatus.TERMINAL:
                if obs.observed_at < existing.last_observed_at:
                    return intents
                merged = dict(existing.details)
                if obs.details:
                    merged.update(obs.details)
                if existing.category == "activity":
                    merged["phase"] = ACTIVITY_PHASE_COMPLETED
                    merged["ended_at"] = dt_to_iso(obs.observed_at)
                intents.append(
                    TransitionIntent(
                        action=IntentAction.UPDATE,
                        reason="R4 activity completed (ACTIVITY_LIFECYCLE)",
                        evidence=evidence,
                        target_state_id=existing.state_id,
                        target_category=existing.category,
                        target_key=existing.key,
                        value=obs.value or existing.value or ACTIVITY_PHASE_COMPLETED,
                        status=StateStatus.COMPLETED,
                        certainty="",
                        relevant_until=lifecycle.relevant_until_for_activity(obs.observed_at),
                        details=merged,
                    )
                )
                return intents

            relevant_until = lifecycle.relevant_until_for_activity(obs.observed_at)
            valid_until = obs.observed_at + timedelta(hours=lifecycle.TTL_DEFAULT_HOURS)
            details = dict(obs.details or {})
            if category == "activity" and "phase" not in details:
                details["phase"] = ACTIVITY_PHASE_COMPLETED
            intents.append(
                TransitionIntent(
                    action=IntentAction.ESTABLISH,
                    reason="R4 activity completed (recent)",
                    evidence=evidence,
                    category=category,
                    key=obs.key,
                    value=obs.value or ACTIVITY_PHASE_COMPLETED,
                    status=StateStatus.COMPLETED,
                    certainty=obs.certainty,
                    valid_from=obs.observed_at,
                    valid_until=valid_until,
                    relevant_until=relevant_until,
                    followup_relevant=False,
                    snapshot_priority=2,
                    details=details,
                )
            )
            return intents

        # Ongoing (in_progress / active) activity
        if obs.time_expression in (
            TimeExpr.MORNING, TimeExpr.AFTERNOON, TimeExpr.EVENING, TimeExpr.TONIGHT, TimeExpr.TODAY
        ):
            _, valid_until, _ = lifecycle.semantic_window(
                obs.time_expression,
                obs.observed_at,
                self._now(),
                hours_ttl=lifecycle.TTL_ACTIVITY_ACTIVE_HOURS,
                day_anchor=self._day_anchor(obs),
            )
        else:
            valid_until = obs.observed_at + timedelta(hours=lifecycle.TTL_ACTIVITY_ACTIVE_HOURS)

        existing_act = self._active_activity_target(obs, states)
        if existing_act is not None:
            if obs.observed_at < existing_act.last_observed_at:
                return intents
            upgrade = (
                obs.certainty == Certainty.CONFIRMED
                and existing_act.certainty in (Certainty.INFERRED, Certainty.ESTIMATED)
            )
            merged = {**existing_act.details, **(obs.details or {}), "phase": ACTIVITY_PHASE_ACTIVE}
            merged.setdefault("started_at", dt_to_iso(existing_act.valid_from))
            intents.append(
                TransitionIntent(
                    action=IntentAction.UPDATE,
                    reason="activity re-affirmed active (ACTIVITY_LIFECYCLE)",
                    evidence=evidence,
                    target_state_id=existing_act.state_id,
                    target_category=existing_act.category,
                    target_key=existing_act.key,
                    value=obs.value or ACTIVITY_PHASE_ACTIVE,
                    status=StateStatus.ACTIVE,
                    certainty=Certainty.CONFIRMED if upgrade else "",
                    valid_until=valid_until,
                    relevant_until=valid_until,
                    details=merged,
                )
            )
            return intents

        details = {
            **(obs.details or {}),
            "phase": ACTIVITY_PHASE_ACTIVE,
            "started_at": dt_to_iso(obs.observed_at),
        }
        intents.append(
            TransitionIntent(
                action=IntentAction.ESTABLISH,
                reason="activity active (ACTIVITY_LIFECYCLE)",
                evidence=evidence,
                category="activity",
                key=obs.key,
                value=obs.value or ACTIVITY_PHASE_ACTIVE,
                status=StateStatus.ACTIVE,
                certainty=obs.certainty,
                valid_from=obs.observed_at,
                valid_until=valid_until,
                relevant_until=valid_until,
                followup_relevant=False,
                snapshot_priority=2,
                details=details,
            )
        )
        return intents

    # -- fine-grained emotion slice (EMOTION_LIFECYCLE) -----------------------

    @staticmethod
    def _emotion_target(obs: Observation, states: List[State]) -> Optional[State]:
        emotions = [
            s for s in states
            if s.category == "emotion"
            and s.status in (StateStatus.ACTIVE, StateStatus.IMPROVING)
        ]
        if obs.key:
            matches = [s for s in emotions if s.key == obs.key]
            return max(matches, key=lambda s: s.updated_at) if matches else None
        # Generic resolve ("心情好多了"/"缓过来了") prefers active negative/followup emotions first.
        negative = [s for s in emotions if s.key in FOLLOWUP_EMOTIONS]
        pool = negative or emotions
        return max(pool, key=lambda s: s.updated_at) if pool else None

    @staticmethod
    def _latest_emotion_for_key(states: List[State], key: str) -> Optional[State]:
        matches = [s for s in states if s.category == "emotion" and s.key == key]
        if not matches:
            return None
        return max(matches, key=lambda s: s.updated_at)

    def _infer_emotion(self, obs: Observation, states: List[State]) -> List[TransitionIntent]:
        intents: List[TransitionIntent] = []
        evidence = [f"{obs.event_id}:{obs.observation_index}"]

        if obs.type == ObservationType.RESOLVE or obs.value in ("improving", "resolved"):
            target = self._emotion_target(obs, states)
            if target is None:
                logger.info("emotion resolve with no active target; observation-only")
                return intents
            if obs.value == "resolved":
                intents.append(
                    TransitionIntent(
                        action=IntentAction.UPDATE,
                        reason="emotion resolved (EMOTION_LIFECYCLE)",
                        evidence=evidence,
                        target_state_id=target.state_id,
                        target_category=target.category,
                        target_key=target.key,
                        status=StateStatus.RESOLVED,
                        certainty="",
                        relevant_until=obs.observed_at,
                        followup_relevant=False,
                    )
                )
            else:
                intents.append(
                    TransitionIntent(
                        action=IntentAction.UPDATE,
                        reason="emotion improving (EMOTION_LIFECYCLE)",
                        evidence=evidence,
                        target_state_id=target.state_id,
                        target_category=target.category,
                        target_key=target.key,
                        status=StateStatus.IMPROVING,
                        certainty="",
                    )
                )
            return intents

        details = dict(obs.details or {})
        details.setdefault("intensity", obs.value if obs.value in ("mild", "moderate", "high") else INTENSITY_MODERATE)
        details.setdefault("valence", emotion_valence(obs.key))
        until = obs.observed_at + timedelta(hours=lifecycle.TTL_EMOTION_DEFAULT_HOURS)
        followup = obs.certainty == Certainty.CONFIRMED and obs.key in FOLLOWUP_EMOTIONS

        existing = self._latest_emotion_for_key(states, obs.key)
        if existing is not None:
            if obs.observed_at < existing.last_observed_at:
                return intents
            if existing.status in (StateStatus.ACTIVE, StateStatus.IMPROVING):
                upgrade = (
                    obs.certainty == Certainty.CONFIRMED
                    and existing.certainty in (Certainty.INFERRED, Certainty.ESTIMATED)
                )
                merged = {**existing.details, **details}
                intents.append(
                    TransitionIntent(
                        action=IntentAction.UPDATE,
                        reason="emotion re-affirmed active (EMOTION_LIFECYCLE)",
                        evidence=evidence,
                        target_state_id=existing.state_id,
                        target_category=existing.category,
                        target_key=existing.key,
                        value=details["intensity"],
                        status=StateStatus.ACTIVE,
                        certainty=Certainty.CONFIRMED if upgrade else "",
                        valid_until=until if obs.certainty == Certainty.CONFIRMED else None,
                        relevant_until=until if obs.certainty == Certainty.CONFIRMED else None,
                        followup_relevant=followup if obs.certainty == Certainty.CONFIRMED else None,
                        details=merged,
                    )
                )
                return intents

        # Confirmed mood shift supersedes opposing-valence active emotions
        # (e.g. anxious/frustrated -> relieved/happy, keeping transition history).
        if obs.certainty == Certainty.CONFIRMED:
            for other in states:
                if (
                    other.category == "emotion"
                    and other.status in (StateStatus.ACTIVE, StateStatus.IMPROVING)
                    and state_rules.emotions_conflict(obs.key, other.key)
                    and obs.observed_at >= other.last_observed_at
                ):
                    intents.append(
                        TransitionIntent(
                            action=IntentAction.SUPERSEDE,
                            reason=f"emotion shifted to {obs.key} (EMOTION_LIFECYCLE)",
                            evidence=evidence,
                            target_state_id=other.state_id,
                            target_category=other.category,
                            target_key=other.key,
                        )
                    )

        intents.append(
            TransitionIntent(
                action=IntentAction.ESTABLISH,
                reason="emotion active (EMOTION_LIFECYCLE)",
                evidence=evidence,
                category="emotion",
                key=obs.key,
                value=details["intensity"],
                status=StateStatus.ACTIVE,
                certainty=obs.certainty,
                valid_from=obs.observed_at,
                valid_until=until,
                relevant_until=until,
                followup_relevant=followup,
                snapshot_priority=2,
                details=details,
            )
        )
        return intents

    # -- phase 2 slice: symptoms (SYMPTOM_LIFECYCLE, V1 R7/R8) ----------------

    def _symptom_target(self, obs: Observation, states: List[State]) -> Optional[State]:
        symptoms = [
            s for s in states
            if s.category == "health"
            and s.status in (StateStatus.ACTIVE, StateStatus.IMPROVING)
        ]
        if obs.key:
            for s in symptoms:
                if s.key == obs.key:
                    return s
            return None
        return max(symptoms, key=lambda s: s.updated_at) if symptoms else None

    def _infer_symptom(self, obs: Observation, states: List[State]) -> List[TransitionIntent]:
        intents: List[TransitionIntent] = []
        evidence = [f"{obs.event_id}:{obs.observation_index}"]

        if obs.type == ObservationType.RESOLVE or obs.value in ("improving", "resolved"):
            symptom = self._symptom_target(obs, states)
            if symptom is None:
                logger.info(
                    "resolve with no active symptom target; observation-only"
                )
                return intents
            if obs.value == "resolved":
                intents.append(
                    TransitionIntent(
                        action=IntentAction.UPDATE,
                        reason="R8 symptom resolved (SYMPTOM_LIFECYCLE)",
                        evidence=evidence,
                        target_state_id=symptom.state_id,
                        target_category=symptom.category,
                        target_key=symptom.key,
                        status=StateStatus.RESOLVED,
                        certainty="",  # no certainty change (see CANCEL intent)
                        relevant_until=obs.observed_at,
                        followup_relevant=False,
                    )
                )
            else:
                intents.append(
                    TransitionIntent(
                        action=IntentAction.UPDATE,
                        reason="R7 symptom improving (SYMPTOM_LIFECYCLE)",
                        evidence=evidence,
                        target_state_id=symptom.state_id,
                        target_category=symptom.category,
                        target_key=symptom.key,
                        status=StateStatus.IMPROVING,
                        certainty="",  # no certainty change (see CANCEL intent)
                    )
                )
            return intents

        # symptom create / re-affirm active. NOTE: terminal (resolved)
        # episodes are invisible here (states = non-terminal only); the
        # equal-timestamp resurrection guard lives in the Reconciler
        # (_is_stale_creation consults the store across ALL statuses).
        existing = self._latest_health_for_key(states, obs.key)
        if existing is not None:
            if obs.observed_at < existing.last_observed_at:
                return intents  # stale: newer evidence owns this key
            if existing.status in (StateStatus.ACTIVE, StateStatus.IMPROVING):
                # R9 merged into the re-affirm (V2 §22): an explicit
                # CONFIRMED claim also upgrades an inferred/estimated symptom
                # of the same key. A separate second UPDATE for the same
                # state would be dropped by the executor's same-observation
                # idempotency guard, so the upgrade rides this intent.
                # certainty="" = no change (the TransitionIntent default is
                # 'observed' and must never leak into canonical state).
                upgrade = (
                    obs.certainty == Certainty.CONFIRMED
                    and existing.certainty
                    in (Certainty.INFERRED, Certainty.ESTIMATED)
                )
                reaffirm_until = (
                    obs.observed_at + timedelta(hours=lifecycle.TTL_SYMPTOM_DEFAULT_HOURS)
                    if obs.certainty == Certainty.CONFIRMED
                    else None
                )
                intents.append(
                    TransitionIntent(
                        action=IntentAction.UPDATE,
                        reason="symptom re-affirmed active",
                        evidence=evidence,
                        target_state_id=existing.state_id,
                        target_category=existing.category,
                        target_key=existing.key,
                        status=StateStatus.ACTIVE,
                        certainty=Certainty.CONFIRMED if upgrade else "",
                        valid_until=reaffirm_until,
                        relevant_until=reaffirm_until,
                        followup_relevant=True if obs.certainty == Certainty.CONFIRMED else None,
                    )
                )
                return intents
        until = obs.observed_at + timedelta(hours=lifecycle.TTL_SYMPTOM_DEFAULT_HOURS)
        intents.append(
            TransitionIntent(
                action=IntentAction.ESTABLISH,
                reason="symptom active (SYMPTOM_LIFECYCLE)",
                evidence=evidence,
                category="health",
                key=obs.key,
                value="active",
                status=StateStatus.ACTIVE,
                certainty=obs.certainty,
                valid_from=obs.observed_at,
                valid_until=until,
                relevant_until=until,
                followup_relevant=(obs.certainty == Certainty.CONFIRMED),
                snapshot_priority=3,
            )
        )
        return intents

    @staticmethod
    def _latest_health_for_key(states: List[State], key: str) -> Optional[State]:
        matches = [s for s in states if s.category == "health" and s.key == key]
        if not matches:
            return None
        return max(matches, key=lambda s: s.updated_at)

# Backward compatibility for existing callers/tests.
InferenceEngine = TransitionPlanner
