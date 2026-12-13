# DisputeAgent — System Status, Architecture & Production Roadmap

> **Last Updated:** 2026-12-14  
> **Verified Baseline:** `111` pytest unit & integration tests passing (`1` PostgreSQL advisory-lock test in [test_concurrency_postgres.py](../tests/test_concurrency_postgres.py) skipped when `TEST_POSTGRES_URL` is unset) | `24`-scenario single-turn and multi-turn evaluation suite (`data/conversations.json`)  
> **Benchmark Dataset Scale:** `40` riders · `3,314` trips (`222` metre-to-km anomalies, `10` duplicate `trip_id` rows) · `3,222` payout ledger lines

---

## 1. High-Level System Architecture

```mermaid
flowchart LR
    U1["Rider Portal (Light Chat UI)"] -->|"POST /api/chat/stream (Bearer JWT / SSE)"| API["FastAPI Entrypoint (app/main.py) -> Routers (chat / ops / demo)"]
    U2["Admin Case Manager (/ui)"] -->|"GET /api/ops/*, PATCH /api/ops/policy, approve/reject"| API

    API -->|"Read Cache: 15s / 60s / 120s / 300s"| CACHE["TwoTierCache (app/cache.py)"]
    CACHE -->|"Distributed Mode (REDIS_URL + Pub/Sub)"| REDIS["Redis"]
    CACHE -->|"Single-Node Fallback (max 512 keys)"| MEM["In-Memory TTLCache"]

    API -->|"Dynamic Policy & JWT Auth"| POL["policy.py & auth.py"]
    API -->|"Validate Rider & Run ReAct Loop"| AGENT["LangGraph ReAct (app/agent/core.py)"]
    AGENT -->|"Primary + Fallback Chain"| LLM["Groq (gpt-oss-120b/20b) -> Gemini 2.5 Flash"]
    AGENT -->|"RequestContext Tools (No amount param)"| TOOLS["Tools (app/agent/tools.py)"]

    TOOLS -->|"Deterministic Math & Dynamic Window"| CALC["Calculator (app/agent/calculator.py)"]
    TOOLS -->|"pg_advisory_xact_lock + Dynamic Cap"| SETTLE["Settlement Engine (app/agent/settlement.py)"]

    SETTLE -->|"Idempotent Payout"| PS["PaySwift Service (port 8081)"]
    SETTLE -->|"Exceeds Cap or Daily Limit"| OPS["Ops Approval Queue (OpsDispute)"]
    API -->|"SQLAlchemy + Auto-Migration"| DB["PostgreSQL / Supabase"]
    OPS -->|"Approve / Reject + Chat Sync"| DB
```

---

## 2. Completed Production Capabilities

| Area | Implemented Components | Key Files | Status |
| :--- | :--- | :--- | :--- |
| **Deterministic Financial Core** | Base fare (`25 + max(0, km-2)*6 * surge`), symmetric `round_half_up`, metre-to-km normalization (`> 100`), canonical `RXXX` IDs, 7-day IST window, `>= 12` trips `₹150` incentive, duplicate `₹10` penalty detection | [calculator.py](../app/agent/calculator.py) | Verified |
| **Security & Agent Guardrails** | Request-scoped `RequestContext`, zero LLM-supplied `rider_id`/`amount`, pre-LLM rider validation, Ops-queue escalation guard in `escalate_to_ops`, strict English/Hinglish/Hindi script mirroring, verifiable ledger citations (`source_table`, `calculation`, `policy_ref`, `ledger_status`), LangGraph fallback chain (`Groq` $\rightarrow$ `Gemini`) + `_FailoverTracker` | [core.py](../app/agent/core.py), [tools.py](../app/agent/tools.py), [prompts.py](../app/agent/prompts.py) | Verified |
| **Concurrency & Idempotency** | Message claim lock (`message_id`), PostgreSQL `pg_advisory_xact_lock`, unique `Settlement.key` reservation, `<= ₹200` & 1-autopay/day rule, SHA-1 PaySwift `Idempotency-Key`, Ops `payout_ref` & `admin_note` chat sync | [settlement.py](../app/agent/settlement.py), [ops_actions.py](../app/agent/ops_actions.py) | Verified |
| **Standalone PaySwift Service** | Standalone HTTP server (`POST /v1/payouts`, `GET /v1/payouts`, `GET /health`) + `start_payswift_background()` single-container daemon fallback inside FastAPI `lifespan` | [payswift/main.py](../payswift/main.py), [payswift/Dockerfile](../payswift/Dockerfile), [services.py](../app/agent/services.py) | Verified |
| **Database Models & Policy Config** | `Rider.email`, `ConversationMessage.thread_id`, `OpsDispute.payout_ref`, `OpsDispute.admin_note`, and `PolicyConfig` (`policy_configs` table seeded with `200.0` cap / `1` day-limit / `7`d window / `12` orders), plus batched `1,000`-row `bulk_insert_mappings` seeding (`40` riders, `3,314` trips, `3,222` payout lines) | [models.py](../app/db/models.py), [seed.py](../app/db/seed.py), [policy.py](../app/services/policy.py), [riders.csv](../data/riders.csv), [trips.csv](../data/trips.csv), [payout_lines.csv](../data/payout_lines.csv) | Verified |
| **Modular Routers, SSE & Auth** | Cleanly split entrypoint ([main.py](../app/main.py)) + routers ([chat.py](../app/routers/chat.py), [ops.py](../app/routers/ops.py), [demo.py](../app/routers/demo.py)), SSE streaming & persistence ([streaming.py](../app/services/streaming.py)), HS256 JWT Bearer auth (`POST /api/auth/login`, `DEMO_AUTH_BYPASS`) in [auth.py](../app/auth.py), `GET/PATCH /api/ops/policy`, `GET /api/ops/metrics`, and `POST /api/demo/reset` | [main.py](../app/main.py), [chat.py](../app/routers/chat.py), [ops.py](../app/routers/ops.py), [demo.py](../app/routers/demo.py), [streaming.py](../app/services/streaming.py), [auth.py](../app/auth.py) | Verified |
| **Distributed Two-Tier Read Cache** | Optional `REDIS_URL` disables local per-worker `InMemoryTTLCache` writes and publishes invalidations via Redis Pub/Sub (`dispute_cache:invalidate`), falling back automatically to bounded `512`-key `InMemoryTTLCache`; write-through invalidation across chat, Ops, policy updates, reset, and seed | [cache.py](../app/cache.py) | Verified |
| **Dispute Resolution Agent UI** | `#F5F6F7` / `#FFFFFF` / `#0070F2` light-mode console: **Admin Case Manager** (Observability KPI Strip, 3-column worklist, searchable top-20 Data Sources modal with `total_count`/`matched_count`, `Reset Demo`, default Option A `try/finally` resolution) + **Rider Portal** (JWT Bearer header storage, auto-switching preset chips, `+ New Dispute Thread`, dismissible Resolution Updates banner, receipt citations, XSS `escapeHtml`) | [ops-ui/index.html](../ops-ui/index.html) | Verified |
| **Automated Tests & Evals** | `111` pytest unit & integration tests passing + `1` PostgreSQL `pg_advisory_xact_lock` concurrency test gated on `TEST_POSTGRES_URL` + `24`-scenario single-turn & multi-turn eval suite (`data/conversations.json`) | [test_production_hardening.py](../tests/test_production_hardening.py), [test_concurrency_postgres.py](../tests/test_concurrency_postgres.py), [evals/run.py](../evals/run.py), [conversations.json](../data/conversations.json) | Verified |

---

## 3. End-to-End Request & Streaming Workflow

```mermaid
sequenceDiagram
    autonumber
    participant R as Rider UI (/ui)
    participant API as FastAPI (/api/chat/stream)
    participant C as TwoTierCache
    participant AG as LangGraph Agent
    participant DB as PostgreSQL
    participant PS as PaySwift (8081)

    R->>R: Append optimistic green bubble + typing indicator
    R->>API: POST /api/chat/stream (rider_id, thread_id, message_id)
    API-->>R: SSE event: status ("Checking trip & payout records...")
    API->>DB: Claim message_id in conversation_messages
    API->>AG: Invoke process_dispute_message(thread_id)
    AG->>DB: inspect_trip / audit_day (TraceStep logged)
    API-->>R: SSE event: status ("Evaluating 7-day & Rs 200 policy rules...")
    AG->>DB: pg_advisory_xact_lock + reserve Settlement row
    alt Day Owed <= Rs 200 AND First Auto-Pay Today
        AG->>PS: POST /v1/payouts (Idempotency-Key)
        PS-->>AG: 200 OK (payout_id)
        API-->>R: SSE event: status ("Settling via PaySwift...")
    else Day Owed > Rs 200 OR 2nd Auto-Pay Today
        AG->>DB: Insert OpsDispute (PENDING)
    end
    API->>DB: Save reply_text + agent ConversationMessage
    API->>C: invalidate_rider_cache(rider_id)
    API-->>R: SSE event: token (streamed words) + event: done
    R->>R: Upgrade tick to double-check, sync sidebar tickets
```

---

## 4. Database Schema (ER Diagram)

```mermaid
erDiagram
    RIDERS ||--o{ TRIPS : "completes"
    RIDERS ||--o{ PAYOUT_LINES : "receives"
    RIDERS ||--o{ CONVERSATION_MESSAGES : "sends"
    RIDERS ||--o{ OPS_DISPUTES : "escalated_for"
    RIDERS ||--o{ SETTLEMENTS : "settled_via"
    RIDERS ||--o{ TRACE_STEPS : "audited_in"

    RIDERS {
        string rider_id PK
        string name
        string email
        string phone
        string city
    }
    CONVERSATION_MESSAGES {
        int id PK
        string message_id UK
        string thread_id
        string rider_id
        string sender
        text text
        string created_at
        text reply_text
    }
    TRIPS {
        string trip_id PK
        string rider_id
        string date
        float distance_km_raw
        string status
        float surge_multiplier
    }
    SETTLEMENTS {
        int id PK
        string key UK
        string rider_id
        string kind
        int amount
        string channel
        string status
        string ref
        string paid_on
    }
    OPS_DISPUTES {
        int id PK
        string dispute_id UK
        string rider_id
        string trip_id
        string type
        float amount
        text reason
        string status
        string payout_ref
        text admin_note
    }
    POLICY_CONFIGS {
        int id PK
        float auto_payout_cap_inr
        int max_auto_payouts_per_ist_day
        int dispute_window_days
        int daily_incentive_order_threshold
        string updated_at
    }
```

---

## 5. Deployment & Future Scale Roadmap

```mermaid
flowchart TD
    S1["1. Sync Latest Commits to GitHub main"] --> S2["2. Configure IPv4 PostgreSQL Pooler & Prod Env Vars"]
    S2 --> S3["3. Deploy Single-Service App or Docker Compose Stack"]
    S3 --> S4["4. Verify Live Health & Metrics (/api/status & /ui)"]
    S4 --> S5["5. Enterprise Scale Extensions"]

    S5 --> P1["Alembic Versioned Migrations"]
    S5 --> P2["Webhook Signature Auth & Async Celery/Redis Queue"]
    S5 --> P3["Production Banking Rail (RazorpayX / Cashfree mTLS)"]
    S5 --> P4["Admin OAuth/JWT RBAC & OpenTelemetry Tracing"]
```

### Deployment Checklist

1. **Database Connectivity:** Use an IPv4-accessible PostgreSQL URI (for Supabase, select the **Session Pooler** URI) or run PostgreSQL via `docker compose up --build`.
2. **Production Environment Variables:**
   - `ALLOW_RESET=0` (disable `/reset` in production; `POST /api/demo/reset` remains guarded by `X-Ops-Key`)
   - `OPS_API_KEY=<strong-random-secret>` (enforce `X-Ops-Key` on `/ops/*`, `/api/ops/*` including `PATCH /api/ops/policy`, `/api/demo/reset`, and `/trace/*`)
   - `DEMO_AUTH_BYPASS=0` & `JWT_SECRET=<strong-random-secret>` (enforce signed HS256 Bearer tokens via `POST /api/auth/login` on rider routes and disable `@rider.local` demo login)
   - `PAYSWIFT_BASE_URL=http://127.0.0.1:8081` for single-container deployment (or `http://payswift:8081` in Docker Compose)
   - `REDIS_URL=` (optional distributed cache with Pub/Sub invalidation; automatically disables local per-worker `TTLCache` writes when set, or falls back to bounded 512-key in-memory `TTLCache` when unset)
   - `TEST_POSTGRES_URL=` (optional PostgreSQL test URI to run the concurrent `pg_advisory_xact_lock` test in `tests/test_concurrency_postgres.py`)
3. **Health Verification:** Confirm `GET /api/status` reports `db: "ok"`, `payswift: "ok"`, `llm_configured: true`, and populated `counts`.

### Enterprise Scale Extensions
- **Alembic Migrations:** Replace startup `create_all` / `ALTER TABLE` checks in [models.py](../app/db/models.py) with versioned Alembic migrations.
- **Async Webhook Queue:** Replace synchronous `40s` `message_id` polling with an async Redis/Celery worker queue + messaging webhook signature verification (`X-Hub-Signature-256`).
- **Production Payment Rail:** Swap `payswift/main.py` with RazorpayX / Cashfree Payouts + webhook reconciliation.
- **Observability & Auth:** Add Admin OAuth/JWT RBAC, per-IP rate limiting, and OpenTelemetry spans for LLM latency and token telemetry.
