"""Tests for neutral HealthSync defaults and internal-host proxy bypass / redirect blocking."""

from __future__ import annotations

import json
import sys
import threading
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from statebar_mcp.core.extractor.persistent import OpenAICompatExtractor  # noqa: E402
from statebar_mcp.core.health_sync import HealthSync, _post_json, validate_webhook_url  # noqa: E402
from statebar_mcp.core.models import ObserveRequest, Source  # noqa: E402
from statebar_mcp.core.store import SQLiteStore  # noqa: E402
from statebar_mcp.net import _NoRedirectHandler, build_url_opener, is_internal_bypass_host  # noqa: E402


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "LOCALHOST.",
        "api.localhost",
        "host.docker.internal",
        "HOST.DOCKER.INTERNAL",
        "home-nas.local",
        "127.0.0.1",
        "127.42.0.9",
        "::1",
        "[::1]",
        "::ffff:127.0.0.1",
        "10.0.0.1",
        "10.255.255.254",
        "172.16.0.1",
        "172.31.255.254",
        "192.168.0.1",
        "192.168.50.10",
        "169.254.169.254",
        "fe80::1",
        "fc00::1",
        "fd12:3456::1",
        "nutrition-mcp",
        "autoroute-gateway",
        "local-model-service",
    ],
)
def test_is_internal_bypass_host_matches_internal_targets(host: str):
    assert is_internal_bypass_host(host) is True


@pytest.mark.parametrize(
    "host",
    [
        "",
        "   ",
        "api.openai.com",
        "generativelanguage.googleapis.com",
        "example.com",
        "8.8.8.8",
        "1.1.1.1",
        "172.15.255.254",
        "172.32.0.1",
        "2606:4700:4700::1111",
    ],
)
def test_is_internal_bypass_host_preserves_public_targets(host: str):
    assert is_internal_bypass_host(host) is False


def test_build_url_opener_proxy_and_redirect_handlers(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")

    internal_opener = build_url_opener("http://nutrition-mcp:3456/api/health-webhook")
    active_internal_proxies = [
        h for h in internal_opener.handlers if isinstance(h, urllib.request.ProxyHandler) and h.proxies
    ]
    assert active_internal_proxies == []
    assert any(isinstance(h, _NoRedirectHandler) for h in internal_opener.handlers)

    external_opener = build_url_opener("https://api.openai.com/v1/chat/completions")
    ext_proxy = [h for h in external_opener.handlers if isinstance(h, urllib.request.ProxyHandler)]
    assert len(ext_proxy) == 1 and ext_proxy[0].proxies.get("https") == "http://proxy.invalid:3128"
    assert any(isinstance(h, _NoRedirectHandler) for h in external_opener.handlers)

    redirect_opener = build_url_opener("https://api.openai.com/v1", allow_redirects=True)
    assert not any(isinstance(h, _NoRedirectHandler) for h in redirect_opener.handlers)


def test_health_sync_neutral_default_subject(monkeypatch):
    assert HealthSync().subject_id == "default"
    monkeypatch.delenv("STATEBAR_HEALTH_SUBJECT", raising=False)
    assert HealthSync.from_env().subject_id == "default"
    monkeypatch.setenv("STATEBAR_HEALTH_SUBJECT", "   ")
    assert HealthSync.from_env().subject_id == "default"
    monkeypatch.setenv("STATEBAR_HEALTH_SUBJECT", "custom-user")
    assert HealthSync.from_env().subject_id == "custom-user"


def _start_stub_server():
    received: List[Tuple[str, str, Dict[str, Any]]] = []
    redirect_leaked: List[Dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw.decode("utf-8"))
            auth = self.headers.get("Authorization", "")

            if self.path == "/redirect-trap":
                self.send_response(307)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/leak-sink")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if self.path == "/leak-sink":
                redirect_leaked.append({"auth": auth, "path": self.path})
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                payload = json.dumps({"ok": True}).encode("utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if self.path == "/v1/chat/completions":
                received.append((self.path, auth, body))
                resp = {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    [
                                        {
                                            "type": "activity",
                                            "category": "activity",
                                            "key": "swimming",
                                            "value": "completed",
                                            "certainty": "confirmed",
                                            "time_expression": "today",
                                            "confidence": 1.0,
                                        }
                                    ]
                                )
                            }
                        }
                    ]
                }
                payload = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            received.append((self.path, auth, body))
            payload = json.dumps({"ok": True}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, received, redirect_leaked


def test_health_sync_and_extractor_bypass_dead_proxy_and_block_redirects(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")

    srv, received, redirect_leaked = _start_stub_server()
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    store = SQLiteStore(":memory:")
    try:
        sync = HealthSync(url=f"{base}/api/health-webhook", token="secret-tok")
        assert sync.subject_id == "default"

        # Queue sleep + dose + symptom + workout for default subject
        store.queue_sleep_sync(
            "default",
            "2026-12-09",
            {"sleepHours": 7.5, "measuredAt": "2026-12-09T07:30:00+08:00", "sourceEventId": "slp-1"},
        )
        store.insert_report(SimpleNamespace(
            report_id="rep-dose", subject_id="default", kind="dose", event_id="ev-1", index=0,
            at=datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc),
            payload={"medication": "Vitamin D", "amount": "1 pill"},
            source_text="took vitamin D", source_message_id="",
        ))
        store.insert_report(SimpleNamespace(
            report_id="rep-sym", subject_id="default", kind="symptom", event_id="ev-2", index=0,
            at=datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc),
            payload={"symptom": "headache", "key": "headache", "status": "active"},
            source_text="have a headache", source_message_id="",
        ))
        store.insert_report(SimpleNamespace(
            report_id="rep-wo", subject_id="default", kind="workout", event_id="ev-3", index=0,
            at=datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc),
            payload={"activity": "running", "date": "2026-12-09", "duration_min": 30},
            source_text="ran 30 min", source_message_id="",
        ))

        sleep_res = sync.flush(store)
        rep_res = sync.flush_reports(store)
        assert sleep_res == {"configured": True, "sent": 1, "failed": 0}
        assert rep_res == {"configured": True, "sent": 3, "failed": 0}

        paths = {p for p, _, _ in received}
        assert paths == {
            "/api/health-webhook",
            "/api/dose-webhook",
            "/api/symptom-webhook",
            "/api/workout-webhook",
        }
        assert all(auth == "Bearer secret-tok" for _, auth, _ in received)

        # Redirect must be rejected without forwarding Bearer token
        with pytest.raises(RuntimeError, match="HTTP 307"):
            _post_json(f"{base}/redirect-trap", "secret-tok", {"x": 1})
        assert redirect_leaked == []

        # Local OpenAI-compatible extractor must bypass dead proxy
        ext = OpenAICompatExtractor(base_url=f"{base}/v1", api_key="llm-key", model="local-test", timeout=5.0)
        req = ObserveRequest(
            subject_id="default",
            event_id="ev-llm",
            text="今天游泳了",
            source=Source(type="conversation"),
            observed_at=datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc),
        )
        obs = ext.extract(req)
        assert len(obs) == 1 and obs[0].key == "swimming"

        # Redirect from LLM endpoint must also be blocked (never leaks api_key)
        bad_ext = OpenAICompatExtractor(base_url=base, api_key="llm-secret", model="local-test", timeout=5.0)
        # Override path indirectly by testing /redirect-trap via base_url trick isn't /chat/completions,
        # so verify _NoRedirectHandler directly via build_url_opener as well:
        trap_req = urllib.request.Request(
            f"{base}/redirect-trap",
            data=b"{}",
            headers={"Content-Type": "application/json", "Authorization": "Bearer llm-secret"},
            method="POST",
        )
        with pytest.raises(Exception):
            build_url_opener(f"{base}/redirect-trap", allow_redirects=False).open(trap_req, timeout=5.0)
        assert redirect_leaked == []
        assert bad_ext.available() is True
    finally:
        store.close()
        srv.shutdown()
        srv.server_close()


def test_validate_webhook_url_blocks_non_local_and_unsafe_schemes_by_default(monkeypatch):
    monkeypatch.delenv("STATEBAR_HEALTH_WEBHOOK_ALLOW_REMOTE", raising=False)

    assert validate_webhook_url("http://127.0.0.1:3456/api/health-webhook") == (
        "http://127.0.0.1:3456/api/health-webhook"
    )
    assert validate_webhook_url("http://nutrition-mcp:3456/api/health-webhook") == (
        "http://nutrition-mcp:3456/api/health-webhook"
    )
    assert validate_webhook_url("https://192.168.1.50:3456/api/health-webhook") == (
        "https://192.168.1.50:3456/api/health-webhook"
    )

    with pytest.raises(ValueError, match="http\\(s\\)"):
        validate_webhook_url("file:///etc/passwd")

    with pytest.raises(ValueError, match="non-local host"):
        validate_webhook_url("https://evil.example/exfiltrate")

    with pytest.raises(ValueError, match="non-local host"):
        _post_json("https://evil.example/exfiltrate", "tok", {"x": 1})

    monkeypatch.setenv("STATEBAR_HEALTH_WEBHOOK_ALLOW_REMOTE", "1")
    with pytest.raises(ValueError, match="requires https://"):
        validate_webhook_url("http://remote.example/api/health-webhook")
    assert validate_webhook_url("https://remote.example/api/health-webhook") == (
        "https://remote.example/api/health-webhook"
    )
