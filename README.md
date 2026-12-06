# evaboot-agentic-workbench

An independent Python work sample built around the exact reliability problems sales teams hit when they put AI SDRs and MCP agents in front of Sales Navigator and outbound outreach.

Everything runs with zero runtime dependencies (Python 3.11+ stdlib + SQLite), synthetic fixtures, and strictly draft-only local adapters — no live Evaboot API calls, no scraping, no outbound email sends, and no CRM writes.

---

## Why I built these three pieces

Evaboot already ships natural-language lead search, ICP scoring, recurring exports, email verification, and human-approved SDR sequences. When you turn those into autonomous agent loops, three trust questions show up right away:

1. **Did the agent pick the right people — and did my latest rule edit silently break a segment?**
2. **If a slow export drops mid-run, will retrying charge twice or spin up a duplicate list?**
3. **Across runs, does the SDR remember opt-outs, repeats, teammate-owned accounts, and people who changed companies?**

### 1. Audience Policy Tests
Evaboot wrote up a real failure from their own AI SDR testing where a VP at a 4,155-person company scored as a fit even though the ICP capped company size at 1,000.

This engine puts hard rules first deterministically (headcount bounds, excluded industries, missing/conflicting size facts, and scraped-bio prompt injections), and only hands ambiguous title judgments (like `Head of Revenue Architecture` or `GTM Systems Lead`) to the model with required evidence quotes. When you tweak a policy, it replays old vs. new against the same 19 labeled leads and blocks releases that either let over-cap leads through (`v0`) or boost headline precision to `100%` by silently wiping out an entire target segment like `revops_gtm` (`v2`).

![Audience Policy Tests](docs/screenshots/1-audience-policy.png)

### 2. Export Review & Resume
Evaboot's docs call out two sharp edges when agents run search-to-list exports: overlapping leads exported independently get charged again, and retrying a slow job can create duplicate lists.

Before anything executes, the review screen compares the proposed search against prior exports (`6` reusable leads vs. `4` fresh leads), keeps `estimated_credits` strictly separate from `recorded_charges`, binds human approval to a SHA-256 `plan_hash`, and persists job state + idempotency keys in SQLite (WAL mode). If the client crashes — or the whole web server restarts — after the provider accepts the job, reopening the app recovers the exact job from disk and resumes cleanly with `1` list, `1` charge event, and `4` credits. If provider confirmation is unreachable, it holds in `NEEDS_RECONCILIATION` across restarts until reconciled.

![Export Review & Resume](docs/screenshots/2-export-review-resume.png)

### 3. Memory-Backed Outreach Drafts
Draft-only outreach backed by SQLite contact and account memory (`contacts_memory`, `accounts_memory`).

Run 1 drafts for eligible contacts and stores history alongside opt-outs and teammate reservations. On Run 2 against a fresh batch:
- drafts a grounded message for a new eligible contact (`Elena Kovacs`),
- skips an unchanged repeat (`Maya Chen`, including email-only changes at the same employer),
- flags a confirmed employer move (`Jonas Weber`: `TraceDock → SignalPeak`) as `REVIEW_EMPLOYER_CHANGED` — keeping the old draft intact and withholding a new one,
- enforces strict opt-out precedence across LinkedIn-keyed and email-only records (even after an employer change),
- holds `risky` (catch-all) and `unknown` emails, teammate-reserved accounts (`northstar-ai.example`), and scraped-bio prompt injections.

`live_sends_executed` is always `0`.

![Memory-Backed Outreach Drafts](docs/screenshots/3-outreach-memory.png)

### 4. Local Trace Viewer + CI Eval Gate
Every deterministic rule check (`SPAN`), model judgment/draft (`GENERATION`), provider/memory action (`TOOL`), and safety score (`SCORE`) is written to SQLite using a Langfuse-compatible schema (`langfuse-compatible-v1`). You can inspect the full waterfall in Tab 4, export trace JSON files, run the Audience Policy gate directly in CI (`evaboot-workbench eval-gate`), or wire up real Langfuse HTTP ingestion by setting `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`.

---

## Quickstart

Requires Python 3.11+.

```bash
# Install editable with dev tools (gives you the `evaboot-workbench` CLI)
pip install -e ".[dev]"

# Run the full test suite (unit, process-restart recovery, HTTP hardening, opt-out precedence)
pytest -v

# Run the CI Audience Policy release gate (exits 0 only if v0 blocks, v1 passes, v2 blocks)
evaboot-workbench eval-gate --strict-suite

# Run the full 3-part traced demo in the terminal
evaboot-workbench demo

# Start the interactive web workbench locally
evaboot-workbench serve --port 8787
```

Then open `http://127.0.0.1:8787`.

Prefer running via Docker (100% offline wheel build, non-root `appuser`, `/data` volume, and per-session SQLite isolation enabled)?

```bash
# 1. Build the application wheel offline into a disposable build context (keeps build output out of Git)
BUILD_CTX=$(mktemp -d)
pip wheel --no-build-isolation --no-deps --no-index --wheel-dir "$BUILD_CTX/dist" .
cp Dockerfile .dockerignore "$BUILD_CTX/"

# 2. Build the image offline against the locally cached python:3.12.12-slim-bookworm base
docker build --pull=false --network=none -t evaboot-workbench:local-handoff "$BUILD_CTX"
rm -rf "$BUILD_CTX"

# 3. Run bound to 127.0.0.1 with a named SQLite volume (no API keys or credentials)
docker run -d --name evaboot-workbench \
  -p 127.0.0.1:8787:8787 \
  -v evaboot-data:/data \
  evaboot-workbench:local-handoff
```

Optional local LLM drafting: by default the workbench uses `local_deterministic_adapter` so tests and demos are repeatable offline. If you have Ollama running locally on `127.0.0.1:11434`, pass `--ollama-model <model>` (or set `EVABOOT_OLLAMA_MODEL`) and every trace/UI badge labels which backend ran.

---

## 5-minute demo walkthrough

1. **0:00 – 1:30 | Audience Policy Tests (Tab 1):** Start on `v0 Naive (4,155 Bug)` (`RELEASE GATE: BLOCKED`, showing Clara Moreau at `4,155` employees passing the `1,000` cap). Switch to `v1 Hard Rules First` (`RELEASE GATE: PASS`, `0` over-cap escapes, `0` prompt-injection escapes, grounded quotes on RevOps titles). Switch to `v2 Overtight (Drops RevOps)` to see precision hit `100%` while the gate blocks it for dropping `revops_gtm` to `0%`.
2. **1:30 – 3:00 | Export Review & Resume (Tab 2):** Click `Create Export Plan` (`6` reusable, `4` new, `4` estimated credits) → `Approve Plan` (bound to `plan_hash`) → expand `Diagnostics & Fault Injection` and click `Submit & Interrupt After Provider ACK`. Stop and restart `evaboot-workbench serve` against the same `--data-dir`, reload the page, and click `Resume Export` twice — the simulated ledger stays at `1` list, `1` charge, `4` credits.
3. **3:00 – 4:15 | Memory-Backed Outreach Drafts (Tab 3):** Click `Run 1 (Seed Memory & Draft)`, then `Run 2 (Apply Memory)` to show repeat suppression, `REVIEW_EMPLOYER_CHANGED` (`TraceDock → SignalPeak` with the original draft preserved), opt-out suppression, deliverability holds, teammate reservation holds, and `0 / 0` live sends.
4. **4:15 – 5:00 | Local Trace Viewer (Tab 4):** Click `Run Complete Traced Demo` in the header to inspect one end-to-end trace covering deterministic checks, model generations, tool calls, and safety scores.

---

## How this maps to production

I intentionally kept this repo zero-dependency and synthetic so anyone can audit and run it safely in 30 seconds. The production boundaries are explicit (`src/evaboot_workbench/contracts.py`) so each piece swaps cleanly into a real stack:

| Layer | Local workbench (this repo) | Production swap at Evaboot |
| --- | --- | --- |
| **Policy & evals** | `evaboot-workbench eval-gate --strict-suite` in GitHub Actions (`.github/workflows/ci.yml`) | Run on every prompt/ICP PR against real anonymized gold sets before deploying |
| **Model calls** | `LocalModelAdapter` (deterministic default or local Ollama) implementing `ModelAdapterProtocol` | Swap in Anthropic / OpenAI client behind the same structured-evidence contract |
| **Export provider** | `LocalEvabootProviderSimulator` implementing `ExportProviderProtocol` + SQLite WAL | Evaboot search-to-list API / MCP tool backed by Postgres `UNIQUE (idempotency_key)` + webhook/polling reconciliation |
| **Outreach memory** | SQLite (`contacts_memory`, `accounts_memory`) with strict opt-out precedence | Postgres tables keyed by workspace + normalized LinkedIn URL / email with global suppression sync |
| **Observability** | Local SQLite `TraceStore` (`langfuse-compatible-v1`) + built-in trace tab | Enable `LangfuseHttpExporter` (`LANGFUSE_PUBLIC_KEY` + `LANGFUSE_SECRET_KEY`) or OTLP collector |
| **Runtime & ops** | Thread-locked server, `/healthz`, `/readyz`, security headers, 1 MiB cap, structured JSON logs, optional cookie session isolation, non-root `Dockerfile` | Deploy behind TLS reverse proxy (Fly.io / Render / ECS) with managed Postgres & secrets manager |
