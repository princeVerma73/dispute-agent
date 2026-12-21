# DisputeAgent

Autonomous, auditable payout dispute resolution platform for last-mile gig-economy delivery networks.

> **Live Deployment (AWS EC2):** [Dispute Resolution Agent — Autonomous Rider Payout & Ops Escalation Console](http://3.110.154.101:8000/ui/)  
> **System Architecture Diagram:** [View Interactive Architecture Diagram](#system-architecture) · [End-to-End Request Flow](#end-to-end-request-flow) · [Quick Demo Test Accounts](#quick-demo-test-accounts)

Delivery riders frequently lose trust and daily earnings due to opaque surge calculations, missed multi-trip incentives, duplicate cancellation penalties, distance metric mismatches, and slow manual support queues. **DisputeAgent** solves this at scale by pairing conversational AI (Hinglish, Hindi, and English) with **deterministic financial auditing**, **PostgreSQL concurrency locks**, **idempotent payment execution**, and a **human-in-the-loop Operations Desk**.

---

## Engineering & Reliability Metrics

| Dimension | Implemented Guarantees & Verified Benchmarks |
| :--- | :--- |
| **Automated Verification** | **111** unit & integration tests passing (`pytest`, plus **1** PostgreSQL advisory-lock concurrency test in [test_concurrency_postgres.py](tests/test_concurrency_postgres.py) run when `TEST_POSTGRES_URL` is set) and a **24**-scenario single-turn and multi-turn live LLM evaluation suite (`evals/run.py` against [data/conversations.json](data/conversations.json)) covering multi-turn pushback, IDOR spoofing defense, duplicate webhook retries, IST midnight boundaries, and automatic `Groq` $\rightarrow$ `Gemini` `429` failover. |
| **Benchmark Dataset Scale** | **40** riders (`data/riders.csv`), **3,314** trips (`data/trips.csv`, including **222** metre-to-km anomalies where `distance_km > 100` and **10** duplicate `trip_id` rows), **3,222** payout ledger lines (`data/payout_lines.csv`), and **24** end-to-end conversations (`data/conversations.json`). |
| **Financial Precision & Guardrails** | Deterministic symmetric half-up rounding (`round_half_up` / `ROUND_HALF_UP` semantics in [calculator.py](app/agent/calculator.py)) with zero LLM-controlled payout amounts, database-backed [PolicyConfig](app/db/models.py) thresholds (`<= ₹200` auto-settlement ceiling, `1` auto-payout per rider per IST day cap, `7`-day IST window, `12`-order incentive threshold) managed dynamically via [policy.py](app/services/policy.py) and `PATCH /api/ops/policy`, plus an Ops-queue duplicate escalation guard. |
| **Authentication & Tenant Isolation** | Server-side `RequestContext` rider scoping paired with HS256 JWT Bearer tokens (`POST /api/auth/login` via [auth.py](app/auth.py)), cross-rider IDOR blocking (`403`), disabled `@rider.local` demo login when `DEMO_AUTH_BYPASS=0`, and `X-Ops-Key` protection across `/ops/*`, `/api/ops/*`, `/api/demo/reset`, and `/trace/*`. |
| **Concurrency & Idempotency** | Zero duplicate disbursements via PostgreSQL `pg_advisory_xact_lock` (verified by concurrent `asyncio.gather` tests in [test_concurrency_postgres.py](tests/test_concurrency_postgres.py)), unique incoming `message_id` claim locks, unique `Settlement.key` reservations, and deterministic SHA-1 PaySwift `Idempotency-Key` headers. |
| **Latency & Caching** | Real-time SSE token streaming (`Cache-Control: no-cache`, `X-Accel-Buffering: no`) via [streaming.py](app/services/streaming.py), batched `1,000`-row bulk seeding ([seed.py](app/db/seed.py)), `Groq -> Gemini` model fallback chain, and distributed Two-Tier Read Caching ([cache.py](app/cache.py)): disables per-worker local `TTLCache` writes when `REDIS_URL` is configured and publishes invalidations via Redis Pub/Sub (`dispute_cache:invalidate`), falling back automatically to bounded 512-key in-memory `TTLCache`. |
| **Auditability & Governance** | Immutable per-turn `TraceStep` execution logs (`_FailoverTracker` + `/api/ops/metrics` latency/failover telemetry), structured payout citations (`source_table`, `calculation`, `policy_ref`, `ledger_status`), `OpsDispute` human-in-the-loop approval queue (`payout_ref` & `admin_note`), and real-time rider chat sync. |

---

## Evolution: Baseline Prototype vs. Current Production System

| Capability | Initial Baseline | Current Production System |
| :--- | :--- | :--- |
| **End-to-End Eval & Test Reliability** | `0/24 (0%)` failing due to decommissioned model calls, LangGraph signature mismatches, and unseeded tables. | **`111`** automated `pytest` unit/integration tests passing (+ **`1`** PostgreSQL advisory-lock concurrency test gated on `TEST_POSTGRES_URL`) + **`24`** single & multi-turn eval scenarios (`data/conversations.json`: pushback, IDOR spoofing defense, webhook retries, IST boundaries, `429` failover). |
| **Application Structure & Auth** | Single monolithic `app/main.py` (`~1,300` lines), hardcoded policy thresholds, and open unauthenticated rider endpoints. | Modular FastAPI layout ([chat.py](app/routers/chat.py), [ops.py](app/routers/ops.py), [demo.py](app/routers/demo.py), [streaming.py](app/services/streaming.py), [policy.py](app/services/policy.py), [auth.py](app/auth.py)) with `PolicyConfig` DB overrides (`PATCH /api/ops/policy`) and HS256 JWT Bearer auth (`DEMO_AUTH_BYPASS` toggleable). |
| **Money Movement & Calculation** | LLM-generated plain-text payout promises and model-supplied amounts vulnerable to arithmetic drift and pushback. | **Server-side deterministic engine** ([calculator.py](app/agent/calculator.py), [settlement.py](app/agent/settlement.py)): zero LLM `amount`/`rider_id` inputs, `round_half_up` (`ROUND_HALF_UP` semantics), metre-to-km normalization (`> 100` across 222 rows), duplicate `trip_id` dedupe, 7-day IST window, `<= ₹200` auto-pay & 1/day caps. |
| **Concurrency & Idempotency** | Parallel tool calls bypassed daily caps; duplicate webhook retries triggered double payouts; sandbox key collisions. | **PostgreSQL `pg_advisory_xact_lock`**, atomic `message_id` claim locks, unique `Settlement.key` reservations, and deterministic SHA-1 PaySwift `Idempotency-Key` headers. |
| **LLM Availability & Fault Tolerance** | Single-model dependency prone to `400/404` deprecations and `429` daily quota lockouts. | **Multi-provider `.with_fallbacks(...)` chain** (`Groq` $\rightarrow$ `Gemini` automatic `429` failover) + pre-LLM rider validation and graceful Ops escalation on double-failure. |
| **Response Latency & Caching** | Synchronous full-turn blocking with repeated uncached DB queries. | **Real-time SSE streaming** (`POST /api/chat/stream` with anti-buffering headers via [streaming.py](app/services/streaming.py)) + **Two-Tier Read Cache** (`Redis` with Pub/Sub `dispute_cache:invalidate` and disabled local writes when `REDIS_URL` is set, else 512-key `TTLCache`, `X-Cache: HIT/MISS`). |
| **Operations & Rider Experience** | Raw API endpoints with basic static queue viewer and no persistent rider portal. | **Dispute Resolution Agent Console** ([ops-ui/index.html](ops-ui/index.html)): **Admin Case Manager** (Live Observability KPI Strip via `/api/ops/metrics`, 3-column worklist, searchable top-20 table previews, `Reset Demo`) + **Rider Portal** (multi-thread chat, auto-switching preset chips, dismissible resolution banner, PaySwift receipt citations, strict script mirroring). |
| **Deployment Readiness** | Missing payment rail service, hardcoded Compose values, and manual table seeding. | **Standalone `payswift/` service + embedded daemon fallback**, non-destructive `init_db()` schema upgrades, batched `1,000`-row bulk CSV auto-seeding with partial-seed recovery, and parameterized `docker-compose.yml`. |

> For the detailed phase-by-phase engineering retrospective (`0/24` $\rightarrow$ `24/24`), see [docs/improved_stage.md](docs/improved_stage.md).

---

## System Architecture

```mermaid
flowchart LR
    RP["Rider Portal (/ui)"] -->|"POST /api/chat/stream (Bearer JWT / SSE)"| API["FastAPI Entrypoint (app/main.py) -> Routers (chat / ops / demo)"]
    OP["Admin Case Manager (/ui)"] -->|"GET /api/ops/*, PATCH /api/ops/policy, approve/reject"| API

    API -->|"Read Cache (15s / 60s / 120s / 300s)"| CACHE["TwoTierCache (app/cache.py)"]
    CACHE -->|"Distributed Mode (REDIS_URL + Pub/Sub)"| REDIS["Redis"]
    CACHE -->|"Single-Node Fallback (512-key TTLCache)"| MEM["In-Memory Cache"]

    API -->|"Policy Thresholds & Auth"| POL["Policy & Auth (policy.py / auth.py)"]
    API -->|"Pre-LLM Validation & ReAct Loop"| AG["LangGraph Agent (app/agent/core.py)"]
    AG -->|"Fallback Chain"| LLM["Groq (gpt-oss-120b / 20b) -> Gemini 2.5 Flash"]
    AG -->|"Request-Scoped Tools (No amount arg)"| TOOLS["Tools (app/agent/tools.py)"]

    TOOLS -->|"Deterministic Audit & Dynamic Policy"| CALC["Calculator (app/agent/calculator.py)"]
    TOOLS -->|"pg_advisory_xact_lock + Dynamic Cap"| SETTLE["Settlement Engine (app/agent/settlement.py)"]

    SETTLE -->|"Idempotent Payout"| PS["PaySwift Rail (port 8081)"]
    SETTLE -->|"Exceeds Cap or Daily Limit"| OPS["Ops Approval Queue"]
    API -->|"SQLAlchemy + Auto-Migration"| DB["PostgreSQL / Supabase"]
    OPS -->|"Approve / Reject + Chat Sync"| DB
```

---

## End-to-End Request Flow

```mermaid
sequenceDiagram
    autonumber
    participant R as Rider Portal (/ui)
    participant API as FastAPI (/api/chat/stream)
    participant C as TwoTierCache
    participant AG as LangGraph ReAct Agent
    participant DB as PostgreSQL
    participant PS as PaySwift (8081)

    R->>R: Render optimistic rider bubble + typing indicator
    R->>API: POST /api/chat/stream (rider_id, thread_id, message_id)
    API-->>R: SSE event: status ("Checking trip & payout records...")
    API->>DB: Claim unique message_id in conversation_messages
    API->>AG: Invoke process_dispute_message(thread_id)
    AG->>DB: Execute inspect_trip / audit_day (log TraceStep)
    API-->>R: SSE event: status ("Evaluating 7-day & Rs 200 policy rules...")
    AG->>DB: Acquire pg_advisory_xact_lock + reserve Settlement row
    alt Day Total <= Rs 200 AND First Auto-Pay Today (IST)
        AG->>PS: POST /v1/payouts (SHA-1 Idempotency-Key)
        PS-->>AG: 200 OK (payout_id)
        API-->>R: SSE event: status ("Settling via PaySwift...")
    else Day Total > Rs 200 OR 2nd Auto-Pay Today
        AG->>DB: Create OpsDispute (PENDING)
    end
    API->>DB: Persist reply_text + agent ConversationMessage
    API->>C: invalidate_rider_cache(rider_id)
    API-->>R: SSE event: token (streamed words) + event: done
    R->>R: Finalize message bubble & refresh sidebar tickets
```

---

## Deterministic Guardrails vs. LLM Reasoning

| Guardrail / Stage | LLM Reasoning Role | Deterministic Code Guarantee |
| :--- | :--- | :--- |
| **`RequestContext` IDOR Lock** | Receives no `rider_id` tool argument; explains only verified account details to the rider. | [tools.py](app/agent/tools.py) binds every tool call to a server-verified `RequestContext` after pre-LLM validation (`normalize_rider_id`), blocking cross-rider snooping or spoofing. |
| **`resolve_date` & 7-Day Window** | Interprets Hinglish/English date phrases (*"kal"*, *"20 wala"*, ISO dates) and selects `audit_day` / `inspect_trip`. | [calculator.py](app/agent/calculator.py) converts UTC timestamps to IST (`UTC+5:30`), resolves dates relative to `received_at`, and strictly rejects trips older than 7 calendar days. |
| **`ROUND_HALF_UP` Ledger Math** | Never computes rupee amounts or selects payout totals; summarizes audited tool outputs clearly. | [calculator.py](app/agent/calculator.py) enforces `(25 + max(0, km - 2) * 6) * surge` via symmetric `round_half_up` (`ROUND_HALF_UP` semantics), `> 100` metre-to-km normalization, and duplicate `₹10` penalty detection. |
| **`₹200` / `1/day` Payout Caps** | Invokes `settle_owed(day, trip_ids)` once per dispute and reports `PAID` vs. `QUEUED` accurately. | [settlement.py](app/agent/settlement.py) reads live `PolicyConfig` caps via `get_active_policy()` and recomputes owed amounts server-side (`settle_owed` accepts zero `amount` parameters), auto-paying `<= cap` up to the daily IST limit and routing larger/subsequent claims to `OpsDispute`. |
| **`pg_advisory_xact_lock` Idempotency** | Handles multi-turn follow-ups without manually tracking payment retries or webhook duplicates. | [streaming.py](app/services/streaming.py) & [settlement.py](app/agent/settlement.py) enforce `message_id` claim locks, PostgreSQL advisory transaction locks, unique `Settlement.key` reservations, and SHA-1 PaySwift `Idempotency-Key` headers. |

> **Supporting Subsystems:** Read caching for `GET /api/riders` (`60s`), `GET /api/riders/{rider_id}/history` (`15s`), active `PolicyConfig` (`120s`), and `load_policy_text()` (`300s`) runs via [cache.py](app/cache.py) with `X-Cache: HIT/MISS` headers and write-through invalidation (including Redis Pub/Sub `dispute_cache:invalidate` broadcasts when `REDIS_URL` is configured).

---

## Quick Demo Test Accounts

Use the **Rider Portal (`/ui`)** with the default **Dataset Replay (`2026-09-22`)** clock (when `DEMO_AUTH_BYPASS=1`, quick-select pills and derived `<rider_id>@rider.local` logins work out of the box; set `DEMO_AUTH_BYPASS=0` in production to enforce HS256 Bearer tokens from `POST /api/auth/login` and disable `@rider.local` login):

| Test Path | Sample Rider ID | Derived Login | Sample Prompt | Expected System Outcome |
| :--- | :--- | :--- | :--- | :--- |
| **`< ₹200` Auto-Payout** | `R003` | `r003@rider.local` / `+919800000003` | *"Bhai order T926334 ka surge nahi mila, 20 tarikh wala"* | Auto-pays **`₹25`** instantly via PaySwift (`AUTO_PAID`). |
| **`> ₹200` Ops Approval Queue** | `R016` | `r016@rider.local` / `+919800000016` | *"19 sept ke 5 orders ka paisa hi nahi aaya!! jaldi karo"* | Queues **`₹425`** in **Admin Case Manager** (`PENDING` -> approve/reject syncs back to rider banner & chat). |
| **`> 7 days` Expired Escalation** | `R022` | `r022@rider.local` / `+919800000022` | *"13 sept ko order T502951 ka surge nahi mila"* | Rejects auto-payout (`₹0` paid) outside the 7-day IST window (`2026-09-23` clock); allows optional manual Ops escalation. |
| **`₹0` Owed Pushback** | `R011` | `r011@rider.local` / `+919800000011` | *"19 ko incentive nahi mila"* $\rightarrow$ *"nahi nahi 12 kiye the, dobara check karo"* | Holds firm at **`₹0`** (`10` completed trips `< 12` minimum) and escalates cleanly if rider continues disputing. |

---

## Quick Start

### 1. Local Single-Process Run (Embedded PaySwift Fallback)

When `PAYSWIFT_BASE_URL` targets local port `8081` and no external PaySwift container is running, FastAPI's startup lifespan automatically launches the PaySwift sandbox in a background daemon thread.

```powershell
# 1. Create virtual environment and install dependencies
uv venv --python 3.11 .venv
uv pip install --python .\.venv\Scripts\python.exe -r requirements.txt -r requirements-dev.txt

# 2. Configure environment variables
Copy-Item .env.example .env
# Edit .env with your DATABASE_URL, GROQ_API_KEY, and GOOGLE_API_KEY

# 3. Start the application (serves API + /ui Operations Console + embedded PaySwift)
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Open **`http://localhost:8000/ui`** to access both the **Admin Case Manager** and **Rider Portal (Chat)**.

### 2. Docker Compose (PostgreSQL + PaySwift + FastAPI)

```powershell
docker compose up --build
```

Services started:
- `db`: PostgreSQL 15 (`5432`) with healthcheck
- `payswift`: Standalone PaySwift sandbox (`8081`) with healthcheck
- `web`: FastAPI API + Operations UI (`8000`)

### 3. Single-Service Cloud Deployment (AWS EC2 / Render / Railway)

- **Live AWS EC2 Console:** [http://3.110.154.101:8000/ui/](http://3.110.154.101:8000/ui/) (served on port `8000`)
- **Build Command:** `pip install -r requirements.txt`
- **Start Command:** `uvicorn app.main:app --host 0.0.0.0 --port $PORT` (or `--port 8000` on EC2)
- **Recommended Production Settings:**
  - Use an IPv4-reachable PostgreSQL connection string (e.g., Supabase Session Pooler URI) for `DATABASE_URL`.
  - Set `PAYSWIFT_BASE_URL=http://127.0.0.1:8081` for single-container/single-instance auto-start (or point to a dedicated PaySwift/payout service).
  - Set `ALLOW_RESET=0` to disable runtime state resets.
  - Set `OPS_API_KEY` to protect `/ops/*`, `/api/ops/*` (including `PATCH /api/ops/policy`), `/api/demo/reset`, and `/trace/*` endpoints via the `X-Ops-Key` header.
  - Set `DEMO_AUTH_BYPASS=0` and a strong `JWT_SECRET` to enforce signed HS256 Bearer tokens on rider chat/history endpoints.
  - For public production traffic, front port `8000` with a domain and TLS-terminating reverse proxy (e.g., Nginx/Caddy or AWS ALB).

---

## Environment Variables

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `DATABASE_URL` | Yes | `postgresql://user:password@localhost:5432/dispute_agent` | PostgreSQL (or SQLite for tests) SQLAlchemy connection string. |
| `PAYSWIFT_BASE_URL` | Yes | `http://localhost:8081` | PaySwift payout service URL (auto-falls back to localhost outside Docker; auto-starts embedded daemon on `8081` when unreachable). |
| `GROQ_API_KEY` | At least 1 LLM key | — | Groq API key for primary `openai/gpt-oss-120b` and `20b` models. |
| `GOOGLE_API_KEY` | At least 1 LLM key | — | Google Gemini API key for `gemini-2.5-flash` fallback. |
| `LLM_ORDER` | No | `groq:openai/gpt-oss-120b,groq:openai/gpt-oss-20b,gemini:gemini-2.5-flash` | Comma-separated `provider:model` fallback priority list. |
| `REDIS_URL` | No | `""` | Optional Redis connection URL for distributed read caching; disables local per-worker `TTLCache` writes and uses Pub/Sub invalidation when set. |
| `OPS_API_KEY` | No (Prod recommended) | `""` | Optional shared secret enforced via `X-Ops-Key` header on `/ops/*`, `/api/ops/*`, `/api/demo/reset`, and `/trace/*`. |
| `DEMO_AUTH_BYPASS` | No | `1` | Set to `0` in production to require HS256 Bearer JWTs (`POST /api/auth/login`) on rider routes and disable `@rider.local` demo login. |
| `JWT_SECRET` | When bypass is `0` | `""` | Signing secret for HS256 rider JWT bearer tokens in [auth.py](app/auth.py). |
| `ALLOW_RESET` | No | `0` | Set to `1` in local/staging test environments to enable `POST /reset` (`POST /api/demo/reset` uses `X-Ops-Key`). |
| `TEST_POSTGRES_URL` | No | `""` | Optional PostgreSQL URI to enable the `pg_advisory_xact_lock` concurrency integration test in [test_concurrency_postgres.py](tests/test_concurrency_postgres.py). |

---

## Verification & Evaluation Suites

```powershell
# Run unit, policy, distributed-cache, JWT auth, citation, reset, and API hardening tests
# (111 pass under SQLite; sets TEST_POSTGRES_URL to also run the Postgres advisory-lock concurrency test)
.\.venv\Scripts\python.exe -m pytest -v

# Run the 24 single-turn & multi-turn live LLM scenarios in data/conversations.json
# (targets http://localhost:8000 if running, else runs --in-process automatically)
.\.venv\Scripts\python.exe evals/run.py
```
