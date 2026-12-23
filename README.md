# Statebar MCP

[LLM Guide](llms.txt)

[![PyPI](https://img.shields.io/pypi/v/statebar-mcp?style=flat-square&color=3775A9&logo=pypi&logoColor=white)](https://pypi.org/project/statebar-mcp/)
[![Official MCP Registry](https://img.shields.io/badge/MCP%20Registry-Official-0A66C2?style=flat-square)](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fstatebar-mcp/versions/latest)
[![Glama](https://img.shields.io/badge/Glama-Claimed%20%C2%B7%20License%20A-2563EB?style=flat-square)](https://glama.ai/mcp/servers/@Jasonatafricanow/Statebar-mcp)
[![M8ven Score](https://m8ven.ai/badge/mcp/jasonatafricanow/statebar-mcp)](https://m8ven.ai/mcp/jasonatafricanow/statebar-mcp?s=readme)
[![CI](https://img.shields.io/github/actions/workflow/status/Jasonatafricanow/Statebar-mcp/ci.yml?branch=master&style=flat-square&label=CI)](https://github.com/Jasonatafricanow/Statebar-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-059669?style=flat-square)](LICENSE)

<!-- mcp-name: io.github.Jasonatafricanow/statebar-mcp -->

**Current-state memory for AI agents: what the user is doing right now — decided by deterministic Python code and aligned to when people actually sleep, not midnight.**

<p align="center">
  <img src="docs/images/biological-day-vs-midnight.svg" alt="Naive midnight clock and LLM overwrite vs Statebar MCP sleep-aligned biological day and deterministic reconciler" width="880">
</p>

<p align="center">
  <img src="docs/images/statebar-demo.gif" alt="Statebar MCP live walkthrough: sleep mention rejected, 01:16 AM biological day plan resolution, and wake rollover" width="820">
</p>
<p align="center"><sub>Deterministic state reconciliation walkthrough: a casual sleep mention is rejected, a 01:16 AM "tomorrow afternoon" plan resolves to the right biological day, and morning interaction cleanly rolls the day over.</sub></p>

---

## Why Statebar MCP

Agents that manage short-lived user state inside prompts or long-term vector memory fail in recurring, annoying ways:

| Pain Point in Prompt / Vector State | What Statebar MCP Enforces |
| :--- | :--- |
| **"Tomorrow" at 1:15 AM shifts a day too far** | **Sleep-aligned biological day.** Until you sleep, 1:15 AM is still tonight — `"tomorrow afternoon"` resolves to after the upcoming sleep, not two days away. |
| **Talking *about* sleep marks you `sleeping`** | **Source & semantic admission.** Every candidate is checked against the user's original words; assistant text is never accepted as user-state evidence. |
| **Late or out-of-order events corrupt live state** | **Deterministic reconciler + idempotency.** Older observations never roll newer state backward; live user interaction invalidates stale `sleeping` states without inventing wake times. |
| **Second LLM extraction doubles cost & latency** | **Host-extracted observations (`observe(..., observations=[...])`).** The host LLM emits structured proposals alongside its reply (zero extra inference), while Statebar retains full validation authority. |
| **Heavy dependency stack just for status tracking** | **Zero runtime dependencies (stdlib + SQLite)** with dual MCP stdio and REST (`POST /v1/signals`) transports and `379` offline tests. |

---

## 30-Second Quickstart

Run zero-install over MCP stdio or start the local REST server:

```bash
uvx statebar-mcp mcp                             # zero-install MCP stdio (stdlib-only, zero runtime deps)
# or: pip install statebar-mcp
statebar-mcp serve --host 127.0.0.1 --port 8765  # optional loopback REST server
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

<details>
<summary><strong>Docker Deployment (non-root container + auth-aware healthcheck)</strong></summary>

```bash
docker build -t statebar-mcp:0.2.1 .
docker run -d --name statebar-mcp \
  -p 127.0.0.1:8765:8765 \
  -v statebar-data:/var/lib/statebar \
  -e DSH_USER_STATE_SERVE_TOKEN="replace-with-a-random-secret" \
  statebar-mcp:0.2.1
```

Run MCP stdio from the same image: `docker run -i --rm -v statebar-data:/var/lib/statebar statebar-mcp:0.2.1 mcp`. Full REST/webhook/proxy-bypass details in [docs/TECHNICAL_GUIDE.md](docs/TECHNICAL_GUIDE.md).

</details>

---

## Why the extra reconciliation step exists

An earlier version matched sleep-related text too aggressively: discussing *about* sleep could produce a `sleeping` observation even when the user never said they were going to sleep.

The fix was not just another regex exception. Sleep/wake, symptom, emotion, and activity candidates are verified against the original user message and source type before they may touch stored SQLite state — and real user interaction itself invalidates stale `sleeping` state deterministically in Python rather than asking an LLM to guess.

---

## Core Surface & Verification

- **MCP / REST operations**: `observe` (text, interaction evidence, or host-extracted observations), `snapshot` (bounded current state), `context_candidates`, `get_state`, REST `POST /v1/signals` (idempotent external probe/bus ingestion), and `statebar-mcp prune` / `purge` CLI maintenance.
- **Bilingual fast rules**: Built-in fast extraction and semantic admission rules work out of the box in both English and Chinese.
- **Verified offline**:

```bash
pip install -e ".[dev,mcp]"
pytest -q  # 379 offline tests
```

---

## Security & Outbound Webhook Boundary

Static MCP analyzers (such as MCP Observatory) may flag the combination of `user_state.observe` (untrusted conversation input) and optional `STATEBAR_HEALTH_WEBHOOK_URL` forwarding as a potential outbound data flow. Statebar enforces strict fail-closed boundaries around this path:

- **Disabled by default**: Zero outbound HTTP traffic leaves the process unless the operator explicitly sets **both** `STATEBAR_HEALTH_WEBHOOK_URL` and `STATEBAR_HEALTH_WEBHOOK_TOKEN`.
- **Operator-configured target only**: No MCP tool parameter can supply, override, or influence the destination URL.
- **Local / LAN / container allowlist by default**: `validate_webhook_url()` accepts only `http(s)` targets on loopback (`127.0.0.1` / `localhost` / `::1`), RFC1918 LAN, `.local`, `host.docker.internal`, or single-label container service names (e.g. `http://nutrition-mcp:3456/api/health-webhook`). Public or remote hosts are refused unless the operator explicitly sets `STATEBAR_HEALTH_WEBHOOK_ALLOW_REMOTE=1` **and** uses `https://`.
- **No redirects & structured health totals only**: HTTP 3xx redirects are blocked (`allow_redirects=False`) so Bearer tokens cannot leak, and only deterministic validated sleep/dose/symptom/workout summaries are forwarded — never raw conversation transcripts or assistant text. See [SECURITY.md](SECURITY.md) for the full threat model.

---

## Honest Scope & Documentation

Statebar is intentionally narrow: it owns **short-lived current-state reconciliation only** — not long-term memory, planning, health advice, or full agent orchestration.

- [ARCHITECTURE.md](ARCHITECTURE.md) — One-page module map, contracts, and known pitfalls
- [docs/TECHNICAL_GUIDE.md](docs/TECHNICAL_GUIDE.md) — Host-extracted observations protocol, module layout, REST/CLI catalog, Docker & health webhook forwarding, and bounded-completeness notes
- [docs/history/DEV_LOG.md](docs/history/DEV_LOG.md) — Dated historical development log

---

## Local-First Personal Agent Stack

Statebar runs standalone or composes across a 5-server Official MCP Registry suite (full Docker Compose stack in [Agent-WorkBench](https://github.com/Jasonatafricanow/Agent-WorkBench)):

| Server | Role | Install / Registry |
| --- | --- | --- |
| **[Statebar-mcp](https://github.com/Jasonatafricanow/Statebar-mcp)** | Short-lived current state (deterministic reconciler + sleep-aligned biological day) | [PyPI](https://pypi.org/project/statebar-mcp/) · [MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fstatebar-mcp/versions/latest) |
| **[MR-Mem](https://github.com/Jasonatafricanow/MR-Mem)** | Long-term source-backed semantic memory (`TrueSpan`) | [PyPI](https://pypi.org/project/mr-mem/) · [MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fmr-mem/versions/latest) |
| **[miband11-personal-terminal](https://github.com/Jasonatafricanow/miband11-personal-terminal)** | Cloud-free wearable terminal & governed `miband-mcp` health agent server | [GitHub](https://github.com/Jasonatafricanow/miband11-personal-terminal) · [MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fmiband-mcp/versions/latest) |
| **[Nutrition-Tracker-MCP](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP)** | Agent-first household SQLite nutrition & health ledger | [GitHub](https://github.com/Jasonatafricanow/Nutrition-Tracker-MCP) · [MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Fnutrition-tracker-mcp/versions/latest) |
| **[facetide-mcp](https://github.com/Jasonatafricanow/facetide-mcp)** | Evidence-backed periodic reflection (3-tool loop + 4-view workbench) | [PyPI](https://pypi.org/project/facetide-mcp/) · [MCP Registry](https://registry.modelcontextprotocol.io/v0.1/servers/io.github.Jasonatafricanow%2Ffacetide-mcp/versions/latest) |

---

*If sleep-aligned biological days and deterministic state reconciliation saved your agent from hallucinated state, consider giving the repo a ⭐.*
