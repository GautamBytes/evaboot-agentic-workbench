# Evaboot Agentic Workbench

This is an independent Python prototype I built around the real failure modes that show up when you put AI SDRs and MCP agents in front of Sales Navigator and outbound outreach.

Everything runs locally with zero third-party runtime dependencies (just Python 3.11+ stdlib and SQLite). All lead data is synthetic, outreach is strictly draft-only, and nothing touches live Evaboot APIs, LinkedIn, email providers, or a CRM.

## Try it in 30 seconds

```bash
pip install -e ".[dev]"
evaboot-workbench serve --port 8787
```

Open `http://127.0.0.1:8787` to click through all three screens and the local trace viewer.

If you prefer the terminal:

```bash
# Run all 17 tests (policy gates, process-restart recovery, opt-out precedence, HTTP hardening)
pytest -v

# Run the Audience Policy CI gate (exits 0 only if v0 blocks, v1 passes, and v2 blocks)
evaboot-workbench eval-gate --strict-suite

# Run the complete 3-part traced demo and export a Langfuse-compatible JSON trace
evaboot-workbench demo
```

## Why these three workflows

Evaboot already ships natural-language lead search, ICP scoring, recurring exports, email verification, and human-approved SDR sequences. Once an agent starts driving those loops automatically, sales teams immediately run into three trust questions:

1. Did the agent pick the right people, and did my last prompt edit quietly break a segment?
2. If a slow export drops halfway through, will a retry charge twice or spin up a duplicate list?
3. Across runs, does the SDR actually remember opt-outs, prior drafts, teammate-owned accounts, and contacts who changed jobs?

Each tab in this workbench tackles one of those questions end to end.

### 1. Audience Policy Tests

Evaboot wrote about a real failure from their own AI SDR testing where a VP at a 4,155-person company scored as a fit even though the ICP capped company size at 1,000.

Instead of trusting a prompt to obey hard constraints, this engine runs deterministic checks first (company size bounds, excluded industries, missing or conflicting size data, and scraped-bio prompt injections). Only genuinely ambiguous titles, like `Head of Revenue Architecture` or `GTM Systems Lead`, go to the model, and the model has to cite profile evidence quotes. Anything missing verifiable facts goes to `NEEDS_REVIEW`.

When you edit rules, the engine replays old vs. new policies against the same 19 labeled leads. That catches both the 4,155-person failure (`v0`) and a sneaky regression (`v2`) where overall precision jumps to `100%` only because the policy quietly dropped 100% of the `revops_gtm` segment.

![Audience Policy Tests](docs/screenshots/1-audience-policy.png)

### 2. Export Review & Resume

Evaboot's docs note two sharp edges with exports: independent exports can charge again for overlapping leads, and retrying a slow search-to-list job can create duplicate lists.

This layer sits between an agent proposing an export and the provider executing it. Before anything runs, it diffs the proposed search against prior exports (`6` reusable leads vs. `4` new leads), keeps `estimated_credits` clearly separated from `recorded_charges`, binds human approval to a SHA-256 `plan_hash`, and persists job state plus an `idempotency_key` in SQLite (WAL mode).

If the client drops or the entire server/container restarts after the provider acknowledges the job, reopening the app recovers the exact job from SQLite and resumes cleanly with `1` list, `1` charge event, and `4` credits. If provider confirmation is still unreachable, the job stays in `NEEDS_RECONCILIATION` across restarts until reconciled.

![Export Review & Resume](docs/screenshots/2-export-review-resume.png)

### 3. Memory-Backed Outreach Drafts

Draft-only outreach backed by two SQLite tables (`contacts_memory` and `accounts_memory`) that carry decisions forward across runs.

Run 1 drafts for eligible contacts and stores their history alongside opt-outs and teammate account reservations. When Run 2 processes a new batch, SQLite memory drives every outcome:

- Drafts a short evidence-backed note for a new eligible contact (`Elena Kovacs`).
- Skips an unchanged repeat (`Maya Chen`, including email-only changes at the same company).
- Flags a confirmed job change (`Jonas Weber` moving from `TraceDock` to `SignalPeak`) as `REVIEW_EMPLOYER_CHANGED`, keeping the old draft intact and holding off on generating a new one.
- Enforces opt-out precedence across both LinkedIn-keyed and email-only records, even if the contact later moves to a new employer (`Diego Ruiz`, plus regression coverage for email-only unsubscribes).
- Holds `risky` (catch-all) and `unknown` emails, teammate-reserved accounts (`northstar-ai.example`), and scraped-bio prompt injections.

`live_sends_executed` is always `0`.

![Memory-Backed Outreach Drafts](docs/screenshots/3-outreach-memory.png)

### 4. Local Trace Viewer and CI Eval Gate

Every deterministic rule check (`SPAN`), model judgment or draft (`GENERATION`), provider/memory lookup (`TOOL`), and safety check (`SCORE`) is logged to SQLite in a Langfuse-compatible format (`langfuse-compatible-v1`). You can inspect the full waterfall in Tab 4, run `evaboot-workbench eval-gate --strict-suite` inside GitHub Actions (`.github/workflows/ci.yml`), or turn on real Langfuse HTTP ingestion later by setting `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`.

By default everything runs on `local_deterministic_adapter` so tests and demos stay repeatable offline. If you have Ollama running locally on `127.0.0.1:11434`, pass `--ollama-model <model>` (or set `EVABOOT_OLLAMA_MODEL`) to draft with that model instead. The UI header and every trace label which backend actually ran.

## 5-minute walkthrough

If you want to click through the full story in the browser (`http://127.0.0.1:8787`):

1. **Audience Policy Tests (Tab 1):** Start on `v0 Naive (4,155 Bug)` to see Clara Moreau (`4,155` employees) slip past the `1,000` cap and get blocked by the release gate. Switch to `v1 Hard Rules First` (`PASS`, `0` hard escapes, grounded quotes on RevOps roles). Then switch to `v2 Overtight (Drops RevOps)` to see precision hit `100%` while the gate blocks it for wiping out `revops_gtm`.
2. **Export Review & Resume (Tab 2):** Click `Create Export Plan` (`6` reusable, `4` new, `4` estimated credits), then `Approve Plan`. Open `Diagnostics & Fault Injection` and click `Submit & Interrupt After Provider ACK`. Stop and restart `evaboot-workbench serve` against the same `--data-dir`, reload the page, and click `Resume Export` twice. The simulated ledger stays at `1` list, `1` charge, and `4` credits.
3. **Memory-Backed Outreach Drafts (Tab 3):** Click `Run 1 (Seed Memory & Draft)`, then `Run 2 (Apply Memory)` to see repeat skips, `REVIEW_EMPLOYER_CHANGED` (`TraceDock -> SignalPeak` with the old draft preserved), opt-out skips, deliverability holds, teammate reservation holds, and `0 / 0` live sends.
4. **Local Trace Viewer (Tab 4):** Click `Run Complete Traced Demo` in the top bar to walk through a single unified trace across all three parts.

## Running in Docker (offline build)

The checked-in `Dockerfile` runs as non-root `appuser`, persists SQLite under `/data`, enables per-browser-session isolation (`EVABOOT_SESSION_ISOLATED=1`), and exposes `/healthz` and `/readyz`. You can build it completely offline using a locally built wheel and a cached `python:3.12.12-slim-bookworm` base image:

```bash
# Build the wheel offline into a temporary build context so nothing lands in Git
BUILD_CTX=$(mktemp -d)
pip wheel --no-build-isolation --no-deps --no-index --wheel-dir "$BUILD_CTX/dist" .
cp Dockerfile .dockerignore "$BUILD_CTX/"

# Build with image pulls and build networking disabled
docker build --pull=false --network=none -t evaboot-workbench:local-handoff "$BUILD_CTX"
rm -rf "$BUILD_CTX"

# Run bound to localhost with a persistent SQLite volume
docker run -d --name evaboot-workbench \
  -p 127.0.0.1:8787:8787 \
  -v evaboot-data:/data \
  evaboot-workbench:local-handoff
```

## How this maps to production

I kept the runtime zero-dependency and synthetic so you can read and run it safely in under a minute, while defining explicit `Protocol` boundaries in `src/evaboot_workbench/contracts.py` for the real services:

| Piece | Here (local workbench) | Production swap |
| --- | --- | --- |
| **Policy & evals** | `evaboot-workbench eval-gate --strict-suite` in `.github/workflows/ci.yml` | Run on prompt and ICP rule PRs against anonymized labeled datasets |
| **Model calls** | `LocalModelAdapter` (deterministic or local Ollama) via `ModelAdapterProtocol` | Swap in an Anthropic or OpenAI client behind the same evidence contract |
| **Exports** | `LocalEvabootProviderSimulator` via `ExportProviderProtocol` + SQLite WAL | Evaboot search-to-list API / MCP tool with Postgres `UNIQUE (idempotency_key)` and webhook/poll reconciliation |
| **Outreach memory** | SQLite `contacts_memory` and `accounts_memory` with strict opt-out precedence | Postgres tables scoped by workspace + normalized LinkedIn URL / email synced with global suppressions |
| **Observability** | Local SQLite `TraceStore` (`langfuse-compatible-v1`) + Trace Viewer tab | Set `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` for `LangfuseHttpExporter` or forward via OTLP |
| **Server & ops** | Thread-locked HTTP server, `/healthz`, `/readyz`, security headers, 1 MiB body cap, JSON access logs, cookie session isolation, non-root `Dockerfile` | Run behind a TLS reverse proxy with managed Postgres and a secrets manager |
