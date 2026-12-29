"""One-way delivery of daily sleep totals to the health plugin (nutrition-tracker).

statebar owns the evidence; the health plugin only consumes. Each wake date's total
goes out once per distinct value through the plugin's health webhook, keyed by a
content-derived ``sourceEventId`` (so retries are idempotent and a corrected total
replaces the day's value). Unconfigured = nothing leaves the process; rows stay queued
and visible on /v1/sleep.

Env:
  STATEBAR_HEALTH_WEBHOOK_URL    e.g. http://127.0.0.1:3456/api/health-webhook
  STATEBAR_HEALTH_WEBHOOK_TOKEN  the plugin's HEALTH_WEBHOOK_TOKEN
  STATEBAR_HEALTH_SUBJECT        which statebar subject is the plugin's user (default "default")
  STATEBAR_HEALTH_MEMBER         household memberId, only if the plugin runs in household mode
  STATEBAR_HEALTH_MEMBERS        JSON {statebar subject: household memberId} for family members;
                                 a member not listed here stays in statebar only (household mode off)
"""

from __future__ import annotations

import json
import logging
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Optional

from ..net import build_url_opener, is_internal_bypass_host
from .store import MAX_SYNC_ATTEMPTS

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = MAX_SYNC_ATTEMPTS
_TRUE_VALUES = {"1", "true", "yes", "on"}


def _allow_remote_webhook() -> bool:
    return os.environ.get("STATEBAR_HEALTH_WEBHOOK_ALLOW_REMOTE", "").strip().lower() in _TRUE_VALUES


def validate_webhook_url(url: str, *, allow_remote: bool | None = None) -> str:
    """Validate outbound webhook URL at the network boundary (fail-closed against SSRF).

    Allows loopback, RFC1918 LAN, ``.local``, ``host.docker.internal``, and
    single-label container service hosts over ``http://`` or ``https://``.
    Non-internal/public targets are rejected unless ``STATEBAR_HEALTH_WEBHOOK_ALLOW_REMOTE=1``
    is explicitly set by the operator, in which case ``https://`` is mandatory.
    """
    cleaned = (url or "").strip()
    parsed = urllib.parse.urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"invalid health webhook URL (must be http(s) with host): {url!r}")
    if not is_internal_bypass_host(parsed.hostname):
        remote_ok = _allow_remote_webhook() if allow_remote is None else allow_remote
        if not remote_ok:
            raise ValueError(
                f"refusing outbound health webhook to non-local host {parsed.hostname!r}; "
                "set STATEBAR_HEALTH_WEBHOOK_ALLOW_REMOTE=1 with an https:// URL to opt in"
            )
        if scheme != "https":
            raise ValueError(
                f"remote health webhook host {parsed.hostname!r} requires https:// (got {scheme}://)"
            )
    return cleaned


def _post_json(url: str, token: str, body: Dict[str, Any], timeout: float = 3.0) -> Dict[str, Any]:
    validated_url = validate_webhook_url(url)
    req = urllib.request.Request(validated_url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    opener = build_url_opener(validated_url, allow_redirects=False)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:300].decode("utf-8", "replace") or str(exc.reason or "")
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from None


class HealthSync:
    def __init__(self, url: str = "", token: str = "", subject_id: str = "default", member_id: str = "",
                 post: Callable[..., Dict[str, Any]] = _post_json, members: Optional[Dict[str, str]] = None):
        self.url, self.token, self.subject_id, self.member_id, self._post = url, token, subject_id, member_id, post
        self.members = dict(members or {})

    @classmethod
    def from_env(cls) -> "HealthSync":
        return cls(url=os.environ.get("STATEBAR_HEALTH_WEBHOOK_URL", "").strip(),
                   token=os.environ.get("STATEBAR_HEALTH_WEBHOOK_TOKEN", "").strip(),
                   subject_id=os.environ.get("STATEBAR_HEALTH_SUBJECT", "default").strip() or "default",
                   member_id=os.environ.get("STATEBAR_HEALTH_MEMBER", "").strip(),
                   members=json.loads(os.environ.get("STATEBAR_HEALTH_MEMBERS", "").strip() or "{}"))

    @property
    def configured(self) -> bool:
        return bool(self.url and self.token)

    def targets(self) -> list[str]:
        return [s for s in dict.fromkeys([self.subject_id, *self.members]) if s]

    def wants(self, subject_id: str) -> bool:
        return subject_id == self.subject_id or subject_id in self.members

    def member_of(self, subject_id: str) -> str:
        if subject_id == self.subject_id and self.member_id:
            return self.member_id
        return self.members.get(subject_id, "")

    def report_url(self, kind: str) -> str:
        """Doses, workouts and symptoms go to the plugin's sibling endpoints of the health webhook."""
        base = self.url.rsplit("/", 1)[0]
        return f"{base}/{kind if kind in ('dose', 'symptom') else 'workout'}-webhook"

    def flush_reports(self, store, limit: int = 20) -> Dict[str, Any]:
        """Deliver pending dose/workout/symptom reports (best-effort; failures stay pending until dead)."""
        if not self.configured:
            return {"configured": False}
        sent = failed = 0
        rows = [r for s in self.targets() for r in store.get_reports(s, pending_only=True, limit=limit)]
        for row in rows:
            if row["attempts"] >= MAX_ATTEMPTS:
                if hasattr(store, "mark_report_dead"):
                    store.mark_report_dead(row["report_id"])
                continue
            p = row["payload"]
            body = {"sourceEventId": "statebar:" + row["report_id"], "source": "statebar"}
            if row["kind"] == "dose":
                body.update(medication=p["medication"], takenAt=row["at"], amount=p.get("amount"))
            elif row["kind"] == "symptom":
                body.update(symptom=p["symptom"], key=p["key"], status=p["status"], at=row["at"], episodeId=row["event_id"])
            else:
                body.update(activity=p["activity"], date=p["date"], durationMin=p.get("duration_min"))
            member = self.member_of(row["subject_id"])
            if member:
                body["memberId"] = member
            try:
                result = self._post(self.report_url(row["kind"]), self.token, body)
                if not result.get("ok", False):
                    raise RuntimeError(str(result.get("error") or result)[:300])
                store.mark_report_sync(row["report_id"], True)
                sent += 1
            except Exception as exc:
                store.mark_report_sync(row["report_id"], False, str(exc))
                logger.warning("report sync %s failed: %s", row["report_id"], exc)
                failed += 1
        return {"configured": True, "sent": sent, "failed": failed}

    def flush(self, store, limit: int = 10) -> Dict[str, Any]:
        """Deliver queued days (best-effort; failures stay queued until dead)."""
        if not self.configured:
            return {"configured": False}
        sent = failed = 0
        rows = [r for s in self.targets()
                for r in store.get_sleep_sync(s, pending_only=True, limit=limit)]
        for row in rows:
            if row["attempts"] >= MAX_ATTEMPTS:
                if hasattr(store, "mark_sleep_sync_dead"):
                    store.mark_sleep_sync_dead(row["subject_id"], row["wake_date"], row["payload_json"])
                continue
            body = dict(row["payload"], source="statebar")
            member = self.member_of(row["subject_id"])
            if member:
                body["memberId"] = member
            try:
                result = self._post(self.url, self.token, body)
                if not result.get("ok", False):
                    raise RuntimeError(str(result.get("error") or result)[:300])
                store.mark_sleep_sync(row["subject_id"], row["wake_date"], row["payload_json"], True)
                sent += 1
            except Exception as exc:  # network, auth, plugin refusal
                store.mark_sleep_sync(row["subject_id"], row["wake_date"], row["payload_json"], False, str(exc))
                logger.warning("health sync %s failed: %s", row["wake_date"], exc)
                failed += 1
        return {"configured": True, "sent": sent, "failed": failed}
