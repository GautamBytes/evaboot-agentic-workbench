# Evaboot Agentic Workbench

Three independent Python experiments for reviewing sales automation. Each uses its own synthetic dataset. SQLite stores export attempts, contact memory and traces. Everything runs locally by default. No LinkedIn, CRM, Evaboot or email account is required, and there is no sending endpoint.

## Run

Use Python 3.11+ and a virtual environment. The application uses the standard library. The development extra installs pytest.

```sh
python -m pip install -e ".[dev]"
evaboot-workbench serve --port 8787
```

Open [the workbench](http://127.0.0.1:8787). Use the same `--data-dir` for restart tests. Add `--session-isolated` to separate browser sessions. The server is intended for local use. The [Manrope font and license](src/evaboot_workbench/static/Manrope-LICENSE.txt) are bundled.

## 1. Audience policy tests

[Evaboot described](https://evaboot.com/blog/what-is-an-ai-sdr) a VP at a 4,155-person company passing a 1,000-employee limit. V0 reproduces this failure. V1 checks hard constraints before scoring titles. On 19 labeled leads, it keeps all 10 qualified buyers with one false accept. V2 removes that error but misses every RevOps buyer, so the gate blocks it despite 100% precision.

Change **Max employees** and select **Replay** to compare against the previous visible policy. The labels remain fixed to the original 20–1,000 range. Expand a lead for its evidence and the release criteria for exact thresholds. Qualification always uses deterministic simulation.

![Audience coverage](docs/screenshots/1-audience-policy.png)

## 2. Export review and recovery

In **Exports**, create and approve a plan. Six of ten leads are reusable. The remaining four require four simulated credits. The server checks the reviewed job ID and plan hash on every approval and execution. An outdated tab receives HTTP 409.

Choose **Interrupt after acceptance**, reload, then **Resume export** and **Verify retry**. The provider ledger should still show one list and one charge. **New plan** preserves history and reuses all ten leads. For a separate recovery case, reset the completed export demo under **Plan history & provider ledger**, create and approve a fresh plan, then choose **Lose confirmation** and **Restore and reconcile**.

![Recovered export](docs/screenshots/2-export-review-resume.png)

## 3. Outreach memory

Run both batches. Jonas moved from TraceDock to SignalPeak, so his previous draft stays attached to his old employer. Diego remains opted out. Maya is a repeat. Elena gets an unsent draft with the supporting profile text highlighted. The queue also holds risky addresses, unknown addresses, teammate reservations and instruction overrides.

Local templates generate drafts by default. With Ollama running locally, pass `--ollama-model <model>` to try model-written drafts with a template fallback. The decision evidence records which backend produced each draft.

![Contact history](docs/screenshots/3-outreach-memory.png)

## Observability and verification

**Run all checks** runs the three fixture scenarios against separate demo state and opens that exact trace. Select a stage or search for a lead such as `4155`. Expand the event for its inputs and outputs. The simulation preserves parent IDs and timings measured during execution. Timings are local processing times, not remote inference latency.

![Execution timeline](docs/screenshots/4-timeline.png)

```sh
pytest -q
evaboot-workbench eval-gate --strict-suite
evaboot-workbench demo
```

The strict suite expects V0 and V2 to be blocked and V1 to pass. The CLI demo emits a local trace JSON file. No Langfuse upload runs by default.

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
| **Observability** | Local SQLite `TraceStore` (`langfuse-compatible-v1`) + Trace Viewer tab | Wire in `LangfuseHttpExporter` after configuring explicit credentials and a destination |
| **Server & ops** | Thread-locked HTTP server, `/healthz`, `/readyz`, security headers, 1 MiB body cap, JSON access logs, cookie session isolation, non-root `Dockerfile` | Run behind a TLS reverse proxy with managed Postgres and a secrets manager |
