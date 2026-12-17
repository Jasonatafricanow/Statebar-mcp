# Statebar architecture (one-page map)

A short map for someone about to change the code: how `statebar_mcp` is layered, the tool and HTTP
contracts hosts rely on, and the mistakes already made once. The data-flow rationale (why models only
propose and a deterministic reconciler decides) is in the [README](README.md).

Checked against `master` on 2026-12-17 (`v0.2.1`).

## 1. Core module dependencies

One package, no runtime dependencies ([`pyproject.toml`](pyproject.toml); `[mcp]` is optional, for SDK
clients and tests). Arrows mean "imports".

```mermaid
flowchart TB
  CLI["cli.py<br/>statebar-mcp mcp | serve | health | prune | purge"] --> T & CFG["config.py"]
  subgraph T["transports/"]
    MCP["mcp_stdio.py"] --> CON["contract.py<br/>tool schemas"]
    REST["rest.py"] --> CON
  end
  T --> SVC["core/service.py<br/>observe · snapshot · state"]
  SVC --> EX["core/extractor/<br/>rules + optional LLM, validator"]
  SVC --> REC["core/reconciler.py"] --> INF["core/inference.py"]
  SVC --> SNAP["core/snapshot.py"] --> LC["core/lifecycle.py<br/>sleep-based day, windows"]
  REC --> ST[("core/store.py<br/>SQLite + transitions")]
  SNAP --> ST
  EX & INF & LC & ST --> M["core/models.py"]
```

| Module | Owns |
|---|---|
| [`core/service.py`](statebar_mcp/core/service.py) | The single entry point both transports call |
| [`core/extractor/`](statebar_mcp/core/extractor) | Fast rules, optional LLM extractor, and the deterministic validator every observation passes (including host-supplied ones) |
| [`core/inference.py`](statebar_mcp/core/inference.py), [`core/reconciler.py`](statebar_mcp/core/reconciler.py) | Propose, then apply, state changes; older observations never roll newer state back |
| [`core/lifecycle.py`](statebar_mcp/core/lifecycle.py) | The user's day ends at sleep, not midnight; plan windows and labels |
| [`core/store.py`](statebar_mcp/core/store.py) | SQLite state, transition history, provenance, replay markers |
| [`core/sleep_episodes.py`](statebar_mcp/core/sleep_episodes.py), [`core/reports.py`](statebar_mcp/core/reports.py), [`core/health_sync.py`](statebar_mcp/core/health_sync.py) | Sleep episodes, sleep audit, health-plugin sync |
| [`transports/contract.py`](statebar_mcp/transports/contract.py) | One tool contract shared by MCP and REST |

## 2. Interface contracts

**MCP tools** ([`contract.py`](statebar_mcp/transports/contract.py)): `user_state.observe`,
`user_state.snapshot`, `user_state.context_candidates`, `user_state.get_state`, `user_state.health`
(plus `user_state.sleep` and `user_state.observations` dispatch on `Contract.call`).

**REST** ([`rest.py`](statebar_mcp/transports/rest.py)): `GET /v1/health`, `/v1/snapshot`,
`/v1/context-candidates`, `/v1/state`, `/v1/observations`, `/v1/sleep`, `/v1/sleep/audit`; `POST /v1/observe`,
`/v1/sleep/import`, `/v1/sleep/supersede`, `/v1/sleep/restore`, `/v1/signals`.

| Rule | Behaviour |
|---|---|
| `observe` idempotency | Keyed by `event_id`; host-extracted observations are stored as a separate event `<event_id>#host` and reconciled at the message's original time. |
| Evidence | Validation runs against the caller's `text` (the user's own words), never against model-supplied `raw_payload`. Assistant-authored text never creates user state; `interaction` evidence is issued by the system, a caller cannot claim it. |
| Binding | REST defaults to loopback. Non-loopback needs a token. Without a token, requests with an `Origin` header or a non-loopback `Host` get `403`, and a POST body that is not `application/json` gets `415`. |

## 3. Pitfalls already hit

| What went wrong | Fix | Guard now |
|---|---|---|
| Talking *about* sleep produced a `sleeping` state; a missing `certainty` was silently promoted to `confirmed`; validation looked at the model's `raw_payload` instead of the user's text. | [#1](https://github.com/Jasonatafricanow/Statebar-mcp/pull/1): sleep/wake semantic admission gate against `request.text`, stricter fast patterns. | [`tests/test_evidence_admission.py`](tests/test_evidence_admission.py) |
| With no token on loopback, any web page could `POST text/plain` to `/v1/observe` (no CORS preflight) and write state that was then injected into the agent's context; DNS rebinding could read it back. | [#5](https://github.com/Jasonatafricanow/Statebar-mcp/pull/5): reject `Origin` / foreign `Host`, require JSON. | [`tests/test_security.py`](tests/test_security.py), 3 attack cases fail on the old code |
| In real use the host agent skipped the state layer and wrote its own (wrong) recollections into long-term memory; turning on Statebar's own LLM extractor would interpret every message twice. | Host-extracted `observations` on `observe`, still validated and reconciled by Statebar (README, "Host-extracted observations"). | [`tests/test_host_observations.py`](tests/test_host_observations.py) |
| Broad symptom/emotion/activity matching let unrelated keys slip in (e.g. leg pain admitting `headache`/`migraine`), and aged expired states accumulated without retention pruning. | Key-exact strict admission (`e1e64cf`), TTL hard caps, `prune`/`purge` CLI, and minimal `POST /v1/signals` (`fd75fc2`). | [`tests/test_strict_admission_and_signals.py`](tests/test_strict_admission_and_signals.py) |

## 4. Rules a change must keep

- Models propose; only the reconciler writes state.
- A mention, a question or a reconstruction is not an event.
- Older observations never overwrite newer state, including on replay.
- REST stays loopback-only without a token.
