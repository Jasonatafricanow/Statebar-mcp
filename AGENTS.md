# Statebar-mcp Agent Instructions

Concise engineering contract for code-changing agents working in `Statebar-mcp`. See `ARCHITECTURE.md` for the module map.

## Core Invariants & SSOT
- **Zero-dependency core**: Keep `dependencies = []` in `pyproject.toml` (stdlib-only runtime; `mcp` extra is optional for SDK clients/tests).
- **Single transport contract**: `statebar_mcp/transports/contract.py` is the SSOT for tool schemas and dispatch shared by MCP stdio and REST; both route through `statebar_mcp/core/service.py`.
- **Deterministic reconciliation**: Models propose; only `statebar_mcp/core/reconciler.py` writes state. Validate against user `text` (never assistant text or model `raw_payload`); older observations must never overwrite newer state.

## Untrusted Boundaries
- Narrow and validate once at boundaries:
  - MCP stdio JSON-RPC (`statebar_mcp/transports/mcp_stdio.py`) and REST HTTP (`statebar_mcp/transports/rest.py`).
  - Outbound HTTP/proxy/redirect guards (`statebar_mcp/net.py`) and SQLite persistence (`statebar_mcp/core/store.py`).
- **Auth & loopback**: Always compare tokens as UTF-8 bytes via `hmac.compare_digest`. Without a token, REST stays loopback-only and rejects `Origin`, foreign `Host`, and non-`application/json` POST bodies.
- Keep core reconciliation/inference/lifecycle modules free of new bare `except Exception` swallows.

## Testing Law
- Verify observable state transitions, idempotency, replay, admission gates, and transport security using real temporary SQLite DBs and public interfaces.
- Do not patch private `_methods` on core reconciler/store/validator modules; never weaken existing assertions.

## Static Ratchets & Net LOC
- `scripts/check_ruff_baseline.py` enforces `E, F, I, UP, B, BLE001, C901` across `statebar_mcp/` and `tests/`, plus `SLF001` on `statebar_mcp/`, against `scripts/ruff-baseline.json`.
- Never add `BLE001`, `C901`, or `SLF001` to global Ruff `ignore`; existing debt may only shrink monotonically.
- Review Net LOC on bugfixes and refactors (prefer shrinking or neutral diffs); avoid speculative abstractions.
