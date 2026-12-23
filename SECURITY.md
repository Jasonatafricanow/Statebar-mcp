# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 0.2.x   | :white_check_mark: |
| 0.1.x   | :x:                |

statebar-mcp is a young project (currently `0.2.x`). Only the latest minor
release receives security fixes. No version before 0.1.0 exists.

## Reporting a Vulnerability

Please **do not open a public issue** for security problems.

- Open a private security advisory on GitHub:
  **Security → Report a vulnerability** on the repository, or
- Contact the maintainer directly via the repository owner's GitHub profile.

You can expect:

- an acknowledgement within 5 working days;
- a fix or a documented workaround for confirmed issues in the next release;
- credit in the release notes unless you ask to stay anonymous.

## Threat Model & Trust Boundaries

statebar-mcp stores **personal user state** (health symptoms, sleep, plans)
in a local SQLite database and exposes it over transports. The guarantees
below are the design contract; please report any violation.

1. **Local-first**: the service is designed for a single machine, default
   bind `127.0.0.1`. Exposing it beyond the machine is an operator decision.
2. **Fail-closed REST**: binding a non-loopback address WITHOUT an auth
   token is refused at startup. With a token configured, every endpoint
   (including `/v1/health` and `POST /v1/signals`) requires `Authorization: Bearer <token>`
   (constant-time compare). Request bodies are capped (default 64 KiB).
3. **No telemetry**: nothing is ever sent anywhere except the operator's
   explicitly configured LLM endpoint (opt-in via `DSH_USER_STATE_LLM_ENABLED`;
   only the extractor prompt + the single user message are sent — never
   assistant messages, identifiers, history, or database contents) or the
   optional local health webhook described in item 6.
4. **LLM cannot write state**: model output passes a deterministic validator
   before reconciliation; provenance is caller-owned; assistant-only content
   can never create canonical state (anti-self-pollution, S1).
5. **Idempotency & ordering**: event/observation-level uniqueness (including
   structured `POST /v1/signals` keyed by `event_id`); conflict
   ordering by semantic `observed_at` (delayed messages cannot roll back
   newer state); recoverable event status (pending → sync_committed →
   complete/failed, failed events resume on re-observe).
6. **Fail-closed outbound health webhook (`STATEBAR_HEALTH_WEBHOOK_URL`)**:
   disabled by default unless the operator configures **both**
   `STATEBAR_HEALTH_WEBHOOK_URL` and `STATEBAR_HEALTH_WEBHOOK_TOKEN`. No MCP
   tool argument can specify or override the destination URL. At the network
   boundary (`statebar_mcp/core/health_sync.py:validate_webhook_url`), only
   `http(s)` URLs pointing to loopback, RFC1918 LAN, `.local`,
   `host.docker.internal`, or single-label container service hosts are
   permitted by default; remote/public hosts are rejected unless the operator
   explicitly opts in via `STATEBAR_HEALTH_WEBHOOK_ALLOW_REMOTE=1` with
   `https://`. HTTP 3xx redirects are blocked (`allow_redirects=False`) so
   Bearer tokens cannot leak, and only deterministic validated sleep, dose,
   symptom, and workout summaries are forwarded — never raw chat history.

Out of scope (not guarantees): confidentiality against a malicious local
user with OS-level access to the database file (encrypt at rest yourself),
multi-tenant isolation, and network DoS protection beyond the body cap.
