# Statebar MCP

[![PyPI](https://img.shields.io/pypi/v/statebar-mcp?style=flat-square&color=3775A9&logo=pypi&logoColor=white)](https://pypi.org/project/statebar-mcp/)
[![Official MCP Registry](https://img.shields.io/badge/MCP%20Registry-Official-0A66C2?style=flat-square)](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fstatebar-mcp/versions/latest)
[![Glama](https://img.shields.io/badge/Glama-Claimed%20%C2%B7%20License%20A-2563EB?style=flat-square)](https://glama.ai/mcp/servers/@Jasonatafricanow/Statebar-mcp)
[![M8ven Score](https://m8ven.ai/badge/mcp/jasonatafricanow/statebar-mcp)](https://m8ven.ai/mcp/jasonatafricanow/statebar-mcp?s=readme)
[![CI](https://img.shields.io/github/actions/workflow/status/Jasonatafricanow/Statebar-mcp/ci.yml?branch=master&style=flat-square&label=CI)](https://github.com/Jasonatafricanow/Statebar-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-059669?style=flat-square)](LICENSE)

<!-- mcp-name: io.github.Jasonatafricanow/statebar-mcp -->

**Current-state memory for agents: what the user is doing right now, decided by code, not by the model.**

<p align="center">
  <img src="docs/images/biological-day-vs-midnight.svg" alt="Naive midnight clock and LLM overwrite vs Statebar MCP sleep-aligned biological day and deterministic reconciler" width="880">
</p>

- **Models propose, a deterministic reconciler decides.** Extracted observations never write state directly, and assistant-authored text is never evidence of the user's state.
- **Time the way people live it.** At 1 a.m. "tomorrow" still means the day after the coming sleep; plan windows and snapshot labels follow the user's sleep, not midnight.
- **One store, two transports.** SQLite state with transition history and provenance, served over MCP stdio and REST.

```bash
uvx statebar-mcp mcp                             # zero-install MCP stdio (stdlib-only, zero runtime deps)
# or: pip install statebar-mcp
statebar-mcp serve --host 127.0.0.1 --port 8765  # optional REST interface
```

Wire directly into **Claude Desktop**, **Cursor**, **Claude Code**, or **Gemini CLI**:

```json
{
  "mcpServers": {
    "statebar": {
      "command": "uvx",
      "args": ["statebar-mcp", "mcp"]
    }
  }
}
```

---

Statebar is a small Python service for short-lived user state.

It accepts observations from conversation or interaction events, reconciles them against existing state, stores the result in SQLite, and exposes the current snapshot through MCP stdio or REST.

One-page architecture map (module dependencies, interface contracts, pitfalls already hit): [ARCHITECTURE.md](ARCHITECTURE.md).

## Data flow

```mermaid
flowchart TB
  U["user message / interaction event"] --> X["extract observations"]
  X --> V["validate source + semantic time<br/>a mention is not an event"]
  V --> P["propose state changes"]
  P --> R["deterministic reconciler"]
  R --> DB[("SQLite state +<br/>transition history")]
  DB --> S["snapshot / context candidates"]
```

Model/rule extraction does not write state directly.

## Why the extra reconciliation step exists

An earlier version matched sleep-related text too aggressively. Discussion *about* sleep could produce a `sleeping` observation even when the user never said they were going to sleep.

The fix was not only another regex exception. Sleep/wake candidates are now checked against the original user message and source type before they may update stored state.

This regression is covered by tests.

## State handling

The current implementation tracks:

- current/temporary state;
- plans and cancellations;
- symptom/activity updates;
- sleep/awake state;
- semantic validity/relevance windows;
- transition history;
- observation provenance;
- replay/idempotency markers.

Older observations do not roll newer state backward.

The user's day changes when they sleep, not at midnight. Still up at 1 a.m., it is the same day for them: "tomorrow" means the day after the coming sleep, and "today"/"tonight" mean the night that is still going on. The current day is the date on which the most recent rest ended. Rest is an explicit sleep→wake record, or, without one, a silence of at least 4 hours that ends in the morning (a 00:30 return after an evening out is not a new day). Plan windows and snapshot labels ("today", "tomorrow", "tomorrow afternoon") use this day.

Assistant-authored text is not accepted as evidence that the user entered a state.

## Evidence from interaction

Real interaction can itself be evidence.

For example, a current user-authored interaction can invalidate an older `sleeping` state without inventing a precise wake-up time.

The rule is implemented in normal Python state-transition logic, not by asking an LLM to decide final state.

## Host-extracted observations

### Why

In agent deployments Statebar is not used on its own: it sits behind a host agent that already reads every user message. Two problems showed up in practice.

1. **The agent skipped the state layer.** The host rarely called state tools by itself. Instead it wrote "facts" about the user straight into its long-term memory from conversation text, and when it reconstructed details later it moved events to the wrong day or turned guesses into precise numbers (a stated "around 4 a.m." became "fell asleep at 4:20"). The validation that would have caught this was bypassed, not broken. A wrong memory is worse than a missing one, because later reasoning builds on it.
2. **The obvious fix costs a second inference.** Enabling Statebar's own LLM extractor means interpreting the same message twice: once by the host to reply, and again by a dedicated extraction call. That is extra cost and latency for understanding the host already has, so in that deployment the extractor stayed off and only fast rules ran. Plans, symptoms and activities were never captured.

### What changed

`observe` accepts an optional `observations` array in the persistent extractor's JSON shape. The host proposes observations as a by-product of the turn it is already running. Statebar keeps the authority:

- every item still passes the deterministic validator against `text` (the user's original words), including sleep/wake semantic admission. A mention, a question or a reconstruction is rejected just as it would be from the built-in extractor;
- the observations are stored as their own idempotent event `<event_id>#host` and reconciled at the message's original semantic time with the strict replay rules used for late analyses, so they cannot revive or downgrade newer state;
- they add no interaction evidence;
- without the field, `observe` behaves exactly as before.

```json
{"subject_id": "user-001", "event_id": "tg:msg-123", "text": "might go play tennis this afternoon", "observed_at": "…",
 "observations": [{"type": "plan", "category": "planning", "key": "tennis", "value": "go play tennis",
                   "certainty": "tentative", "time_expression": "afternoon", "confidence": 0.9,
                   "raw_payload": "might go play tennis this afternoon"}]}
```

*(Built-in fast extraction and semantic admission rules support both English and Chinese.)*

Intended host flow:

```text
observe(event_id, user text)              before the reply: fast rules + interaction evidence
host replies, emits observation JSON       same inference, no extra model call
observe(event_id, user text, observations) after the reply: validated + reconciled as <event_id>#host
accepted state changes -> downstream       memory / logs receive authenticated state,
                                           not the agent's own recollection
```

This makes Statebar the gate in front of downstream tools: a current-state fact reaches them only after it has passed evidence rules.

## Main modules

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

Some module names predate the current simplification work; for example `ontology.py` is mostly a collection of state relations and lifecycle rules rather than a general ontology system.

## Interfaces

Core operations include:

- `observe` — ingest user text or interaction evidence, optionally with host-extracted observations (with key-exact strict admission for symptoms, emotions, and activities);
- `POST /v1/signals` (REST) — minimal kernel endpoint accepting idempotent structured probe/bus signals (`subject_id`, `event_id`, `probe_id`, `probe_kind`, `observed_at`, `signals`), so Statebar stays standalone and zero-config while external aggregator buses can feed presence/activity;
- `snapshot` — return bounded current state;
- `context_candidates` — return recent/relevant items;
- `get_state` — inspect stored state.
- `statebar-mcp prune` / `statebar-mcp purge` (CLI) — prune expired/terminal states and aged observations, or remove dev/test dummy records (dry-run by default).

Run as MCP:

```bash
uvx statebar-mcp mcp
# or: pip install statebar-mcp && statebar-mcp mcp
```

Run as REST:

```bash
statebar-mcp serve --host 127.0.0.1 --port 8765
```

Example MCP configuration:

```json
{
  "mcpServers": {
    "user-state": {
      "command": "statebar-mcp",
      "args": ["mcp"]
    }
  }
}
```

## Privacy / deployment

The default store is local SQLite (`~/.statebar-mcp/user_state.db`, override with `DSH_USER_STATE_DB`).

Optional LLM extraction is disabled unless configured. If enabled, raw user text is sent to the configured endpoint. Host-extracted observations need no extra endpoint: they come from the model the host already uses.

REST defaults to loopback. Non-loopback binding requires an authentication token (`DSH_USER_STATE_SERVE_TOKEN`), which protects every endpoint including `/v1/health`.

### Docker

```bash
docker build -t statebar-mcp:0.2.1 .
docker run -d --name statebar-mcp \
  -p 127.0.0.1:8765:8765 \
  -v statebar-data:/var/lib/statebar \
  -e DSH_USER_STATE_SERVE_TOKEN="replace-with-a-random-secret" \
  statebar-mcp:0.2.1
```

- Runs as non-root user `statebar` (uid `10001`) with SQLite stored at `/var/lib/statebar/user_state.db`.
- Includes an auth-aware `HEALTHCHECK` that reads `DSH_USER_STATE_SERVE_TOKEN` inside the container and bypasses proxy env vars when probing `http://127.0.0.1:${DSH_USER_STATE_SERVE_PORT:-8765}/v1/health`.
- Override the default command to run MCP over stdio: `docker run -i --rm -v statebar-data:/var/lib/statebar statebar-mcp:0.2.1 mcp`.

### Optional health webhook forwarding

Set `STATEBAR_HEALTH_WEBHOOK_URL` and `STATEBAR_HEALTH_WEBHOOK_TOKEN` to forward sleep, dose, symptom, and workout records to a companion service (such as Nutrition Tracker MCP). `STATEBAR_HEALTH_SUBJECT` defaults to `default`. Outbound requests to loopback, RFC1918, `.local`, `host.docker.internal`, and single-label container service names automatically bypass `HTTP_PROXY`/`HTTPS_PROXY` and refuse HTTP redirects so bearer tokens cannot leak.

## Bounded completeness

Statebar stays small because it owns only short-lived current-state reconciliation.

Its complete contract is narrower than a memory or agent runtime:

```text
interaction evidence
-> observation candidate
-> semantic/source admission
-> deterministic reconciliation
-> current state + transition history
-> bounded snapshot
```

Long-term memory, planning, general cognition, tool execution and agent orchestration are
explicitly outside the service. Adding those capabilities would not make this state layer
more complete; it would give it authority that belongs elsewhere.

The useful evidence is therefore the transition semantics—stale-event handling, provenance,
assistant-message exclusion, replay/idempotency, lifecycle rules and transport behavior—not
the amount of code wrapped around them.

## Verification

```bash
pip install -e ".[dev,mcp]"
pytest -q  # 375 offline tests
```

Regression coverage includes:

- evidence priority;
- key-exact strict admission for symptoms, emotions, and activities (lenient decay on exit);
- TTL hard caps, retention pruning, and structured `POST /v1/signals` ingestion;
- delayed observations;
- assistant-message exclusion;
- explicit sleep/wake statements;
- interaction-derived wakefulness;
- replay/idempotency;
- host-extracted observations (admission against the user's words, idempotency, late-analysis ordering);
- MCP and REST behavior.

## Development history

The original development log is retained under
[`docs/history/DEV_LOG.md`](docs/history/DEV_LOG.md) as dated historical evidence. It is
not current architecture authority; several V1/V2 names in that log predate the current
simplification.

## Scope

Statebar is intentionally narrow. It is not a long-term memory database, planner, health application, or full agent runtime.

Its job is to keep a small amount of current state consistent enough for another agent/host to consume.

## Local-First Personal Agent Stack

Statebar runs standalone or composes with three companion local-first MCP servers (full Docker Compose stack in [Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench)):

| Server | Role | Install / Registry |
| --- | --- | --- |
| **[Statebar-mcp](https://github.com/Jasonatafricanow/Statebar-mcp)** | Short-lived current state (deterministic reconciler + sleep-aligned biological day) | [PyPI](https://pypi.org/project/statebar-mcp/) · [MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fstatebar-mcp/versions/latest) |
| **[MR-Mem](https://github.com/Jasonatafricanow/MR-Mem)** | Long-term source-backed semantic memory | [PyPI](https://pypi.org/project/mr-mem/) · [MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fmr-mem/versions/latest) |
| **[Nutrition-Tracker-MCP](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP)** | Agent-first household SQLite nutrition & health ledger | [GitHub](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP) · [MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fnutrition-tracker-mcp/versions/latest) |
| **[facetide-mcp](https://github.com/Jasonatafricanow/facetide-mcp)** | Evidence-backed periodic reflection (3-tool loop + 4-view workbench) | [PyPI](https://pypi.org/project/facetide-mcp/) · [MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Ffacetide-mcp/versions/latest) |

---

*If sleep-aligned biological days and deterministic state reconciliation saved your agent from hallucinated state, consider giving the repo a ⭐.*