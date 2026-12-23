# Statebar MCP — Technical Guide, Host-Extracted Protocol & Deployment

> Deep technical reference moved from [README.md](../README.md): host-extracted observation protocol, internal module layout, REST/CLI interface catalog, Docker & webhook forwarding configuration, and bounded-completeness architecture notes.

---

## 1. Data Flow & State Handling

```mermaid
flowchart TB
  U["user message / interaction event"] --> X["extract observations"]
  X --> V["validate source + semantic time<br/>a mention is not an event"]
  V --> P["propose state changes"]
  P --> R["deterministic reconciler"]
  R --> DB[("SQLite state +<br/>transition history")]
  DB --> S["snapshot / context candidates"]
```

Model/rule extraction does not write state directly. The current implementation tracks:

- current/temporary state, plans and cancellations, symptom/activity updates, and sleep/awake state;
- semantic validity/relevance windows, transition history, observation provenance, and replay/idempotency markers.

Older observations do not roll newer state backward. Assistant-authored text is never accepted as evidence that the user entered a state.

### Sleep-Aligned Biological Day

The user's day changes when they sleep, not at midnight. Still up at 1 a.m., it is the same day for them: `"tomorrow"` means the day after the coming sleep, and `"today"` / `"tonight"` mean the night still going on. The current day is the date on which the most recent rest ended (an explicit `sleep -> wake` record, or without one, a silence of at least 4 hours ending in the morning — a 00:30 return after an evening out is not a new day). Plan windows and snapshot labels (`"today"`, `"tomorrow"`, `"tomorrow afternoon"`) use this biological day.

### Evidence from Interaction

Real interaction can itself be evidence: a current user-authored interaction invalidates an older `sleeping` state without inventing a precise wake-up time. This rule lives in deterministic Python state-transition logic, never an LLM guess.

---

## 2. Host-Extracted Observations Protocol

### Why

In agent deployments Statebar sits behind a host agent that already reads every user message. Two problems appeared in practice:

1. **The agent skipped the state layer.** Hosts wrote "facts" straight into long-term memory from conversation text, shifting events to the wrong day or turning rough statements ("around 4 a.m.") into invented exact numbers ("fell asleep at 4:20").
2. **A dedicated extractor doubles inference.** Enabling Statebar's own LLM extractor interprets every message twice (once by the host to reply, once by Statebar to extract), causing extra cost and latency so deployments left it off and missed plans, symptoms, and activities.

### How It Works

`observe` accepts an optional `observations` array in the persistent extractor's JSON shape. The host proposes observations as a by-product of the turn it already runs, while **Statebar retains write authority**:

- every item still passes the deterministic validator against `text` (the user's original words), including sleep/wake semantic admission — mentions, questions, and reconstructions are rejected identically to the built-in extractor;
- observations are stored under an idempotent event `<event_id>#host` and reconciled at the message's original semantic time with strict late-analysis replay rules so they cannot revive or downgrade newer state;
- they add no interaction evidence; without the field, `observe` behaves identically to before.

```json
{
  "subject_id": "user-001",
  "event_id": "tg:msg-123",
  "text": "might go play tennis this afternoon",
  "observed_at": "…",
  "observations": [
    {
      "type": "plan",
      "category": "planning",
      "key": "tennis",
      "value": "go play tennis",
      "certainty": "tentative",
      "time_expression": "afternoon",
      "confidence": 0.9,
      "raw_payload": "might go play tennis this afternoon"
    }
  ]
}
```

*(Built-in fast extraction and semantic admission rules support both English and Chinese.)*

Intended host flow:

```text
observe(event_id, user text)               before the reply: fast rules + interaction evidence
host replies, emits observation JSON        same inference, no extra model call
observe(event_id, user text, observations)  after the reply: validated + reconciled as <event_id>#host
accepted state changes -> downstream        memory / logs receive authenticated state,
                                            not the agent's own recollection
```

---

## 3. Interfaces & CLI

Core operations:

- `observe` — ingest user text or interaction evidence, optionally with host-extracted observations (key-exact strict admission for symptoms, emotions, and activities; lenient decay on exit);
- `POST /v1/signals` (REST) — minimal kernel endpoint accepting idempotent structured probe/bus signals (`subject_id`, `event_id`, `probe_id`, `probe_kind`, `observed_at`, `signals`) so external aggregator buses can feed presence/activity while Statebar remains standalone;
- `snapshot` — return bounded current state;
- `context_candidates` — return recent/relevant items;
- `get_state` — inspect stored state;
- `statebar-mcp prune` / `statebar-mcp purge` (CLI) — prune expired/terminal states and aged observations, or remove dev/test dummy records (dry-run by default).

---

## 4. Main Modules

```text
statebar_mcp/core/
  extractor/        rule/model extraction + validation
  models.py         observations, state, transitions
  inference.py      proposes state changes
  reconciler.py     applies validated changes
  lifecycle.py      time/relevance windows
  ontology.py       state relations/rules
  snapshot.py       bounded current-state output
  store.py          SQLite persistence

statebar_mcp/transports/
  mcp_stdio.py
  rest.py
```

*(Some module names predate the current simplification; `ontology.py` holds state relations and lifecycle rules rather than a general ontology system.)*

---

## 5. Privacy, Docker & Health Webhook Forwarding

- **Local SQLite default**: `~/.statebar-mcp/user_state.db` (override with `DSH_USER_STATE_DB`).
- **Optional LLM extraction**: disabled by default; when enabled, raw user text is sent to the configured endpoint. Host-extracted observations need no extra endpoint.
- **Network auth**: REST binds to loopback by default; non-loopback binding requires `DSH_USER_STATE_SERVE_TOKEN`, protecting every endpoint including `/v1/health`.
- **Docker container**: runs as non-root user `statebar` (uid `10001`), stores SQLite at `/var/lib/statebar/user_state.db`, includes an auth-aware `HEALTHCHECK` bypassing proxy env vars against `http://127.0.0.1:${DSH_USER_STATE_SERVE_PORT:-8765}/v1/health`, and supports stdio MCP via `docker run -i --rm -v statebar-data:/var/lib/statebar statebar-mcp:<version> mcp`.
- **Optional health webhook forwarding**: set `STATEBAR_HEALTH_WEBHOOK_URL` and `STATEBAR_HEALTH_WEBHOOK_TOKEN` (`STATEBAR_HEALTH_SUBJECT` defaults to `default`) to forward sleep, dose, symptom, and workout records to a companion service (such as Nutrition Tracker MCP). Outbound requests to loopback, RFC1918, `.local`, `host.docker.internal`, and single-label container names bypass `HTTP_PROXY`/`HTTPS_PROXY` and refuse HTTP redirects so bearer tokens cannot leak.

---

## 6. Bounded Completeness & Regression Coverage

Statebar's complete contract is intentionally narrow:

```text
interaction evidence
-> observation candidate
-> semantic/source admission
-> deterministic reconciliation
-> current state + transition history
-> bounded snapshot
```

Long-term memory, planning, general cognition, tool execution, and agent orchestration stay outside the service. Regression coverage (`pytest -q`, 378 offline tests) verifies evidence priority, key-exact strict admission, TTL hard caps & retention pruning, `POST /v1/signals`, delayed observations, assistant-message exclusion, explicit sleep/wake statements, interaction-derived wakefulness, replay/idempotency, host-extracted observations, and MCP/REST transports.

Historical development log: [`docs/history/DEV_LOG.md`](history/DEV_LOG.md) (dated historical evidence, not current architecture authority).
