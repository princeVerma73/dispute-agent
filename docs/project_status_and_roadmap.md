# DisputeAgent — Complete Engineering Status, Architecture & Production Roadmap

> **Last Updated:** 2026-12-11 | **Target Milestone:** Dec 19 FDE Interview & Cloud Deployment  
> **Current Test Baseline:** `106/106` pytest tests passing | `14/14` in-process single + multi-turn evals passing

---

## 1. High-Level System Architecture (What Is Built Today)

```mermaid
flowchart LR
    U1["Rider Portal (Light Chat UI)"] -->|"POST /api/chat/stream (SSE)"| API["FastAPI App (app/main.py)"]
    U2["Admin Case Manager (/ui)"] -->|"GET /api/ops/* & POST approve/reject"| API

    API -->|"Read Cache: 15s / 60s / 300s"| CACHE["TwoTierCache (app/cache.py)"]
    CACHE -->|"Primary (if REDIS_URL set)"| REDIS["Redis"]
    CACHE -->|"Fallback (max 512 keys)"| MEM["In-Memory TTLCache"]

    API -->|"Validate Rider & Run ReAct Loop"| AGENT["LangGraph ReAct (app/agent/core.py)"]
    AGENT -->|"Primary + Fallback Chain"| LLM["Groq (gpt-oss-120b/20b) -> Gemini 2.5 Flash"]
    AGENT -->|"RequestContext Tools (No amount param)"| TOOLS["Tools (app/agent/tools.py)"]

    TOOLS -->|"Deterministic Math & 7-Day IST Policy"| CALC["Calculator (app/agent/calculator.py)"]
    TOOLS -->|"pg_advisory_xact_lock + Cap <= Rs 200"| SETTLE["Settlement Engine (app/agent/settlement.py)"]

    SETTLE -->|"Idempotent Payout"| PS["PaySwift Sandbox (port 8081)"]
    SETTLE -->|"Exceeds Rs 200 or 2nd Payout/Day"| OPS["Ops Approval Queue (OpsDispute)"]
    API -->|"SQLAlchemy + Auto-Migration"| DB["PostgreSQL / Supabase"]
    OPS -->|"Approve / Reject + Chat Sync"| DB
```

---

## 2. Whatever Has Been Done (Completed & Verified)

| Area | Implemented Components | Key Files | Status |
| :--- | :--- | :--- | :--- |
| **Deterministic Financial Core** | Base fare (`25 + max(0, km-2)*6 * surge`), symmetric `round_half_up`, metre-to-km normalization (`> 100`), canonical `RXXX` IDs, 7-day IST window, `>= 12` trips `₹150` incentive, duplicate `₹10` penalty detection | [calculator.py](file:///c:/INTERNSHIP/dispute-agent/app/agent/calculator.py) | Done (`100%` unit tested) |
| **Security & Agent Guardrails** | Request-scoped `RequestContext`, zero LLM-supplied `rider_id`/`amount`, pre-LLM rider validation, LangGraph fallback chain (`Groq` $\rightarrow$ `Gemini`), recursion limit & fallback escalation | [core.py](file:///c:/INTERNSHIP/dispute-agent/app/agent/core.py), [tools.py](file:///c:/INTERNSHIP/dispute-agent/app/agent/tools.py), [prompts.py](file:///c:/INTERNSHIP/dispute-agent/app/agent/prompts.py) | Done |
| **Concurrency & Idempotency** | Message claim lock (`message_id`), PostgreSQL `pg_advisory_xact_lock`, unique `Settlement.key` reservation, `<= ₹200` & 1-autopay/day rule, SHA1 PaySwift `Idempotency-Key`, Ops approve/reject chat sync | [settlement.py](file:///c:/INTERNSHIP/dispute-agent/app/agent/settlement.py), [ops_actions.py](file:///c:/INTERNSHIP/dispute-agent/app/agent/ops_actions.py) | Done |
| **Standalone PaySwift Service** | Standalone HTTP server (`POST /v1/payouts`, `GET /v1/payouts`, `GET /health`) + `start_payswift_background()` single-container daemon fallback inside FastAPI `lifespan` | [payswift/main.py](file:///c:/INTERNSHIP/dispute-agent/payswift/main.py), [payswift/Dockerfile](file:///c:/INTERNSHIP/dispute-agent/payswift/Dockerfile), [services.py](file:///c:/INTERNSHIP/dispute-agent/app/agent/services.py) | Done |
| **Database Models & Auto-Seed** | Added `Rider.email` & `ConversationMessage.thread_id` with non-destructive `ALTER TABLE` safeguards in `init_db()`, plus synthetic Sept 2026 & Dec 2026 datasets | [models.py](file:///c:/INTERNSHIP/dispute-agent/app/db/models.py), [seed.py](file:///c:/INTERNSHIP/dispute-agent/app/db/seed.py), [riders.csv](file:///c:/INTERNSHIP/dispute-agent/data/riders.csv), [trips.csv](file:///c:/INTERNSHIP/dispute-agent/data/trips.csv), [payout_lines.csv](file:///c:/INTERNSHIP/dispute-agent/data/payout_lines.csv) | Done |
| **Multi-Thread SSE Streaming** | `POST /api/chat/stream` with anti-buffering headers (`Cache-Control: no-cache`, `X-Accel-Buffering: no`), live `TraceStep` stage events, progressive token streaming, and `?thread_id=` isolation | [main.py](file:///c:/INTERNSHIP/dispute-agent/app/main.py) | Done |
| **Two-Tier Read Cache** | Optional `REDIS_URL` with automatic bounded `InMemoryTTLCache` (512 keys) fallback, `X-Cache: HIT/MISS`, write-through invalidation on chat/Ops/reset/seed, `/api/status` telemetry | [cache.py](file:///c:/INTERNSHIP/dispute-agent/app/cache.py) | Done |
| **Enterprise Light-Mode UI** | Clean `#F5F6F7` / `#FFFFFF` / `#0070F2` workspace: **Admin Case Manager** (3-column layout, Math Breakdown, Audit Trail, Clickable Data Sources) + **Rider Portal** (Demo login, `+ New Dispute Thread`, optimistic bubbles, live typing indicator, SSE streaming, XSS `escapeHtml`) | [ops-ui/index.html](file:///c:/INTERNSHIP/dispute-agent/ops-ui/index.html) | Done |
| **Security & Repo Config** | `load_dotenv(override=False)`, `GET /health` live `SELECT 1` check, optional `OPS_API_KEY` (`X-Ops-Key`) guard, `.dockerignore`, updated `.gitignore` & `.env.example`, `pytz` + `psycopg[binary]` + `redis` | [requirements.txt](file:///c:/INTERNSHIP/dispute-agent/requirements.txt), [.dockerignore](file:///c:/INTERNSHIP/dispute-agent/.dockerignore), [.env.example](file:///c:/INTERNSHIP/dispute-agent/.env.example) | Done |
| **Automated Tests & Evals** | `106/106` pytest passing + `14/14` in-process single-turn & multi-turn evals passing | [test_production_hardening.py](file:///c:/INTERNSHIP/dispute-agent/tests/test_production_hardening.py), [evals/run.py](file:///c:/INTERNSHIP/dispute-agent/evals/run.py), [multi_turn_cases.json](file:///c:/INTERNSHIP/dispute-agent/evals/multi_turn_cases.json) | Done |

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
    }
```

---

## 5. What Remains To Do (Pre-Interview & Production Checklist)

```mermaid
flowchart TD
    S1["1. Push Latest Local Changes to GitHub main"] --> S2["2. Update .env DATABASE_URL to Supabase IPv4 Session Pooler"]
    S2 --> S3["3. Verify Local / Docker Boot against Live Supabase"]
    S3 --> S4["4. Deploy Single-Service App to Render or Railway"]
    S4 --> S5["5. Set Production Flags: ALLOW_RESET=0 & OPS_API_KEY"]
    S5 --> S6["6. Post-MVP Enterprise Scale Roadmap"]

    S6 --> P1["Alembic Migrations (replace init_db ALTER hooks)"]
    S6 --> P2["Real WhatsApp Webhook Auth + Async Celery/Redis Queue"]
    S6 --> P3["Real Payout Rail (RazorpayX / Cashfree with mTLS)"]
    S6 --> P4["Admin SSO / JWT RBAC + OpenTelemetry Tracing"]
```

### Immediate Action Items (Before Dec 19 Interview)

1. **Git Sync (`origin/main`):**
   - Local workspace mein latest upgrades (`app/cache.py`, `ops-ui/index.html`, `payswift/`, `data/`, `.gitignore`, `requirements.txt`, `tests/test_production_hardening.py`) commit karke GitHub `main` par push karein (`git status` check karke ensure karein `.env` aur `.venv/` excluded hain).
2. **Fix Supabase PostgreSQL Connection URL (`.env` & Cloud Env):**
   - Direct Supabase host (`db.<ref>.supabase.co`) IPv4 networks par DNS resolve nahi hota (`could not translate host name`).
   - Supabase Dashboard $\rightarrow$ **Connect** $\rightarrow$ **Session Pooler (IPv4)** URI (`postgresql://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require`) use karein.
3. **Verify Live Stack & Run Evals Against Live DB:**
   - Single-process boot test karein: `uvicorn app.main:app --host 0.0.0.0 --port 8000` (embedded PaySwift `8081` auto-start ke saath) ya `docker compose up --build`.
   - Confirm `/api/status` returns `db: "ok"`, `payswift: "ok"`, `llm_configured: true`, and `counts.riders >= 10`.
   - Run `.\.venv\Scripts\python.exe evals/run.py http://localhost:8000` against live Postgres + PaySwift.
4. **Cloud Deployment Settings (Render / Railway):**
   - Start command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
   - Production Env Vars:
     - `DATABASE_URL` = Supabase Session Pooler URL
     - `PAYSWIFT_BASE_URL` = `http://127.0.0.1:8081` (auto-started in daemon thread)
     - `GROQ_API_KEY` & `GOOGLE_API_KEY`
     - `ALLOW_RESET=0` (disable `/reset` in production!)
     - `OPS_API_KEY=<strong-random-secret>` (protects `/ops/*`, `/api/ops/*`, `/trace/*`)
     - `REDIS_URL` (optional; falls back to in-memory `TTLCache` automatically if unset)

### Post-MVP Scale Enhancements (Interview Talking Points)
- **Alembic Migrations:** Replace startup `create_all` / `ALTER TABLE` hooks in [models.py](file:///c:/INTERNSHIP/dispute-agent/app/db/models.py) with versioned Alembic migrations.
- **Async Webhook Queue:** Replace synchronous `40s` `message_id` polling with an async Redis/Celery worker queue + WhatsApp Cloud API signature verification (`X-Hub-Signature-256`).
- **Real Banking Rail:** Swap `payswift/main.py` sandbox with RazorpayX / Cashfree Payouts + webhook reconciliation.
- **Observability & Auth:** Add Admin OAuth/JWT RBAC, rate limiting, structured JSON logs, and OpenTelemetry spans for LLM latency/token cost monitoring.
