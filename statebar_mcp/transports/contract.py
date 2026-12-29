"""The frozen application-layer Contract (派单总纲 §6).

Five application APIs; every transport maps to THE SAME semantics:

    observe(...)               user_state.observe            POST /v1/observe
    get_snapshot(...)          user_state.snapshot           GET  /v1/snapshot
    get_context_candidates()   user_state.context_candidates GET  /v1/context-candidates
    get_state(...)             user_state.get_state          GET  /v1/state
    healthcheck()              user_state.health             GET  /v1/health
"""

from __future__ import annotations

from typing import Any, Dict, List

from ..core.models import ObserveRequest
from ..core.service import UserStateService

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "user_state.observe",
        "description": (
            "Record a user message as an observation of the user's state. "
            "Synchronous fast rules apply immediately; persistent LLM "
            "extraction follows in the background. Idempotent per event_id."
        ),
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject_id": {"type": "string", "description": "Stable user id; state scope"},
                "event_id": {"type": "string", "description": "Unique event id for idempotency"},
                "text": {"type": "string", "description": "The user's message text"},
                "observed_at": {
                    "type": "string",
                    "description": "ISO8601 semantic time (caller-supplied), not server receipt time",
                },
                "observations": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "Optional host-extracted observations (persistent-extractor JSON shape: "
                        "type, category, key, value, certainty, time_expression, confidence, raw_payload). "
                        "Validated against text and reconciled as event '<event_id>#host'; "
                        "lets the host's own model replace the built-in LLM extractor."
                    ),
                },
                "source": {
                    "type": "object",
                    "description": "Provenance: type (conversation|diary|health|assistant_question|screenshot), platform, session_id, message_id",
                    "properties": {
                        "type": {"type": "string"},
                        "platform": {"type": "string"},
                        "session_id": {"type": "string"},
                        "message_id": {"type": "string"},
                        "has_screenshot": {"type": "boolean"},
                    },
                },
                "has_screenshot": {
                    "type": "boolean",
                    "description": "True when the caller's message includes a user-supplied screenshot/image",
                },
                "screenshot_text": {
                    "type": "string",
                    "description": "Optional caller-supplied OCR/extracted text from attached screenshots",
                },
                "attachments": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Optional caller-supplied attachments (e.g. [{type:'screenshot', ocr_text:'...'}])",
                },
            },
            "required": ["subject_id", "event_id", "text"],
        },
    },
    {
        "name": "user_state.snapshot",
        "description": (
            "Build the current user-state snapshot (BASE + query-aware "
            "increment, 100-300 tokens). Expired states are lazily dropped."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject_id": {"type": "string", "description": "Stable user identifier whose current state snapshot to build"},
                "query": {"type": "string", "description": "Optional current user message for query-aware incremental context"},
            },
            "required": ["subject_id"],
        },
    },
    {
        "name": "user_state.context_candidates",
        "description": (
            "Buckets of conversation material: recent / unresolved / followup / "
            "planned / interesting. The service only supplies material; whether "
            "to be proactive is decided elsewhere."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject_id": {
                    "type": "string",
                    "description": "Stable user identifier whose conversation material buckets to retrieve",
                }
            },
            "required": ["subject_id"],
        },
    },
    {
        "name": "user_state.get_state",
        "description": (
            "Inspect active (non-terminal) reconciled user states from SQLite with provenance "
            "and validity windows, optionally filtered by category and/or key."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject_id": {"type": "string", "description": "Stable user identifier whose active states to read"},
                "category": {"type": "string", "description": "Optional state category filter (e.g. sleep, planning, activity, symptom)"},
                "key": {"type": "string", "description": "Optional specific state key within the category"},
            },
            "required": ["subject_id"],
        },
    },
    {
        "name": "user_state.observations",
        "description": (
            "Query persisted fine-grained state observations (activities, emotions, symptoms, etc.) "
            "with source text, transition history, structured details, and per-day summary."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject_id": {
                    "type": "string",
                    "description": "Stable user identifier whose fine observations to query",
                },
                "since": {"type": "string", "description": "Optional YYYY-MM-DD or ISO8601 lower bound"},
                "category": {
                    "type": "string",
                    "description": "Optional category filter (defaults to activity + emotion)",
                },
                "key": {"type": "string", "description": "Optional state key filter"},
                "limit": {"type": "integer", "description": "Maximum records to return (1..500, default 200)"},
            },
            "required": ["subject_id"],
        },
    },
    {
        "name": "user_state.sleep",
        "description": (
            "Read reported sleep episodes (active and superseded), daily sleep minutes by wake date, "
            "and health-webhook outbox delivery status."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "subject_id": {"type": "string", "description": "Stable user identifier whose sleep ledger to read"},
                "since": {"type": "string", "description": "Optional YYYY-MM-DD wake_date lower bound"},
            },
            "required": ["subject_id"],
        },
    },
    {
        "name": "user_state.health",
        "description": (
            "Verify Statebar MCP liveness and SQLite store readiness, returning service status, "
            "database connectivity, and runtime version metadata."
        ),
        "annotations": {
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "properties": {}},
    },
]

TOOL_NAMES = [t["name"] for t in TOOLS]


class ContractError(Exception):
    pass


class Contract:
    """JSON in / JSON out mapping shared by all transports."""

    def __init__(self, service: UserStateService):
        self.service = service

    # -- typed handlers --------------------------------------------------------

    def observe(self, args: Dict[str, Any]) -> Dict[str, Any]:
        attachments = args.get("attachments")
        if attachments is not None:
            if not isinstance(attachments, list) or len(attachments) > 10:
                raise ContractError("attachments must be a list of at most 10 items")
        observations = args.get("observations")
        request = ObserveRequest.from_dict(args)
        if observations is not None:
            if not isinstance(observations, list) or len(observations) > 20:
                raise ContractError("observations must be a list of at most 20 items")
            if not str(args.get("text") or "").strip() and not request.has_screenshot_evidence():
                raise ContractError("observations require text (the user's original words) or screenshot evidence")
        return self.service.observe(request)

    def ingest_signals(self, args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return self.service.ingest_signals(args)
        except ValueError as exc:
            raise ContractError(str(exc)) from exc

    def snapshot(self, args: Dict[str, Any]) -> Dict[str, Any]:
        subject_id = str(args.get("subject_id") or "")
        query = str(args.get("query") or "")
        if not subject_id:
            raise ContractError("subject_id is required")
        snap = self.service.get_snapshot(subject_id, query=query)
        return snap.to_dict()

    def context_candidates(self, args: Dict[str, Any]) -> Dict[str, Any]:
        subject_id = str(args.get("subject_id") or "")
        if not subject_id:
            raise ContractError("subject_id is required")
        return self.service.get_context_candidates(subject_id)

    def get_state(self, args: Dict[str, Any]) -> Dict[str, Any]:
        subject_id = str(args.get("subject_id") or "")
        if not subject_id:
            raise ContractError("subject_id is required")
        states = self.service.get_state(
            subject_id,
            category=str(args.get("category") or ""),
            key=str(args.get("key") or ""),
        )
        return {"subject_id": subject_id, "states": states}

    def observations(self, args: Dict[str, Any]) -> Dict[str, Any]:
        subject_id = str(args.get("subject_id") or "")
        if not subject_id:
            raise ContractError("subject_id is required")
        limit_raw = args.get("limit", 200)
        try:
            limit = int(limit_raw) if limit_raw not in (None, "") else 200
        except (TypeError, ValueError):
            raise ContractError("limit must be an integer")
        return self.service.get_fine_observations(
            subject_id,
            since=str(args.get("since") or ""),
            category=str(args.get("category") or ""),
            key=str(args.get("key") or ""),
            limit=limit,
        )

    def sleep(self, args: Dict[str, Any]) -> Dict[str, Any]:
        subject_id = str(args.get("subject_id") or "")
        if not subject_id:
            raise ContractError("subject_id is required")
        return self.service.get_sleep(subject_id, since=str(args.get("since") or ""))

    def sleep_import(self, args: Dict[str, Any]) -> Dict[str, Any]:
        subject_id = str(args.get("subject_id") or "")
        if not subject_id:
            raise ContractError("subject_id is required")
        try:
            return self.service.import_sleep_history(subject_id, str(args.get("import_id") or ""), args.get("episodes"))
        except ValueError as exc:
            raise ContractError(str(exc)) from exc

    def _sleep_correction(self, args: Dict[str, Any], fn) -> Dict[str, Any]:
        subject_id = str(args.get("subject_id") or "")
        episode_id = str(args.get("episode_id") or "")
        if not subject_id or not episode_id:
            raise ContractError("subject_id and episode_id are required")
        try:
            return fn(subject_id, episode_id, str(args.get("reason") or ""), actor=str(args.get("actor") or ""))
        except ValueError as exc:
            raise ContractError(str(exc)) from exc

    def sleep_supersede(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self._sleep_correction(args, self.service.supersede_sleep)

    def sleep_restore(self, args: Dict[str, Any]) -> Dict[str, Any]:
        return self._sleep_correction(args, self.service.restore_sleep)

    def sleep_audit(self, args: Dict[str, Any]) -> Dict[str, Any]:
        subject_id = str(args.get("subject_id") or "")
        if not subject_id:
            raise ContractError("subject_id is required")
        return self.service.get_sleep_audit(subject_id, since=str(args.get("since") or ""),
                                            episode_id=str(args.get("episode_id") or ""))

    def health(self, args: Dict[str, Any] = None) -> Dict[str, Any]:
        return self.service.healthcheck()

    def flush(self, args: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = args or {}
        if not isinstance(payload, dict):
            raise ContractError("flush body must be a JSON object")
        try:
            sleep_limit = int(payload.get("sleep_limit", 50))
            report_limit = int(payload.get("report_limit", 100))
        except (TypeError, ValueError) as exc:
            raise ContractError("sleep_limit and report_limit must be integers") from exc
        if sleep_limit < 1 or report_limit < 1:
            raise ContractError("sleep_limit and report_limit must be >= 1")
        retry_dead = bool(payload.get("retry_dead", False))
        subject_id = str(payload.get("subject_id") or "").strip()
        return self.service.flush_health_sync(
            sleep_limit=sleep_limit,
            report_limit=report_limit,
            retry_dead=retry_dead,
            subject_id=subject_id,
        )

    # -- generic dispatch --------------------------------------------------------

    def call(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        handler = {
            "user_state.observe": self.observe,
            "user_state.snapshot": self.snapshot,
            "user_state.context_candidates": self.context_candidates,
            "user_state.get_state": self.get_state,
            "user_state.observations": self.observations,
            "user_state.health": self.health,
            "user_state.sleep": self.sleep,
        }.get(tool_name)
        if handler is None:
            raise ContractError(f"unknown tool: {tool_name}")
        try:
            return handler(arguments or {})
        except ContractError:
            raise
        except Exception as exc:  # transport-safe error surface
            raise ContractError(f"{tool_name} failed: {exc}") from exc
