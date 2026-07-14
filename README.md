# Market Research Agent

An automated agent that researches a company on the web, synthesizes a Markdown
report with an LLM, persists it, and delivers it by email (or to a local file
in dev). Built as a FastAPI service wrapping a LangGraph pipeline.

## Architecture at a glance

```
Client
  │  POST /api/research {company_name, recipient_email}
  ▼
FastAPI (main.py)
  │  validates request (Pydantic + EmailStr) → 202 Accepted immediately
  │  hands off to a BackgroundTask (process_research_job)
  ▼
LangGraph pipeline (agent.py)
  START → search_node → analysis_node → END
            │                │
      Serper API        Gemini API
      (web search)     (report synthesis)
  ▼
Postgres (research_reports table)
  status: running → completed | failed
  ▼
Delivery (main.py)
  SMTP_SERVER=console/empty → print + write latest_report.html
  SMTP_SERVER=<real host>   → send HTML email via smtplib
```

Request/response and the actual work are decoupled: the API returns 202
before the agent runs, so the client never blocks on search + LLM latency.

## Tech stack & why

| Concern | Choice | Notes |
|---|---|---|
| Orchestration | **LangGraph** (`StateGraph`) | Two-node graph, `TypedDict` state, compiled once at import time |
| LLM | **Gemini** (`google-genai` SDK) | `gemini-2.5-flash` in `.env` (`gemini-2.0-flash` hit a hard `limit: 0` free-tier quota on this key — 2.5 doesn't) |
| Web search | **Serper API** (`httpx`) | Google search results as grounding context for the LLM |
| API layer | **FastAPI** + `BackgroundTasks` | No task queue (Celery/RQ) needed at this scale; background tasks run in-process after the response is sent |
| Persistence | **Postgres** via `psycopg2` | Plain SQL, no ORM; one table |
| Email rendering | **Jinja2** + `markdown` | Markdown report → HTML → wrapped in a minimal email template |
| Config | `.env` via `python-dotenv` | Loaded once, at `agent.py` import time (imported before `main.py` reads its own env vars) |

## State machine (`agent.py`)

```python
class ResearchState(TypedDict):
    company_name: str
    raw_search_data: str
    final_report: str
    status: str   # "running" -> "searched"/"search_failed" -> "completed"/"failed"
```

- **`search_node`** — calls Serper, formats knowledge graph / organic / news
  results into Markdown context. Any `httpx` error or empty result set is
  caught and degrades to `status="search_failed"` instead of raising.
- **`analysis_node`** — feeds the search context to Gemini with a system
  prompt instructing a structured deep-dive report (overview, products,
  target market, competitive landscape, news, risks/opportunities). Any
  exception (including quota/`429` errors) is caught and produces a
  placeholder report with `status="failed"` rather than crashing the job.

Every failure mode returns a valid `ResearchState` — the graph never raises
out to the caller.

## Database

`research_reports` table (schema lives in `init.sql`, single source of truth):

| Column | Type | Notes |
|---|---|---|
| `id` | `SERIAL PK` | |
| `company_name` | `TEXT NOT NULL` | indexed |
| `report_markdown` | `TEXT NOT NULL` | raw Markdown from the LLM |
| `status` | `TEXT` | `CHECK IN ('running','completed','failed')` |
| `error_message` | `TEXT` | populated on failure |
| `created_at` / `completed_at` | `TIMESTAMPTZ` | `created_at` indexed `DESC` |

**Schema is auto-created on startup** — no manual `psql -f init.sql` step.
`main.py` uses FastAPI's `lifespan` context manager to read `init.sql` and
execute it (`CREATE TABLE IF NOT EXISTS` + indexes) against `DATABASE_URL`
every time the app boots. If Postgres isn't reachable at startup, it logs a
warning and the app **keeps running** (DB-dependent requests just fail until
Postgres comes back) rather than crashing.

Local dev DB runs in Docker:
```
docker run --name market-agent-db -e POSTGRES_PASSWORD=postgres \
  -e POSTGRES_DB=market_research -p 5433:5432 -d postgres
```
(Mapped to host port `5433`, not `5432`, to avoid clashing with other local
Postgres containers.)

## Email delivery / local dev fallback

`send_report_email()` checks `SMTP_SERVER`:
- **Empty or `"console"`** (the `.env.example` default) → skips `smtplib`
  entirely, prints `" [SMTP Fallback] Outputting report to local workspace..."`,
  and writes the rendered HTML to `latest_report.html` in the project root —
  open it straight in a browser, no inbox needed.
- **Real SMTP host** → sends via `smtplib` + STARTTLS with the configured
  credentials, same rendered HTML.

This means the whole pipeline is testable with zero email infrastructure.

## Request lifecycle (what actually happens on a call)

1. `POST /api/research` validates `company_name` + `recipient_email`
   (invalid email → `422` before any work starts).
2. Background task starts: insert a `research_reports` row with
   `status='running'`.
3. Run the compiled LangGraph agent (`search_node` → `analysis_node`).
4. Update the row to `completed` (with the report) or `failed` (with the
   error message) based on the agent's returned `status`.
5. Deliver the report via the email/console path above.
6. Every step from 2–5 is individually wrapped in `try/except` — a DB outage,
   a Gemini quota error, or an SMTP failure each degrade gracefully and get
   logged; none of them can crash the FastAPI worker or take down other
   in-flight requests.

## Environment variables (`.env`)

| Var | Purpose |
|---|---|
| `GEMINI_API_KEY`, `GEMINI_MODEL` | LLM auth + model selection |
| `SERPER_API_KEY` | Web search auth |
| `DATABASE_URL` | Postgres connection string |
| `SMTP_SERVER` | `"console"`/empty for local dev, real host for real email |
| `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM_EMAIL`, `SMTP_USE_TLS` | SMTP creds, only used when `SMTP_SERVER` is real |
| `LOG_LEVEL` | Python logging level |

## Running locally

```bash
docker run --name market-agent-db -e POSTGRES_PASSWORD=postgres \
  -e POSTGRES_DB=market_research -p 5433:5432 -d postgres

pip install -r requirements.txt
uvicorn main:app --reload

curl -X POST http://127.0.0.1:8000/api/research \
  -H "Content-Type: application/json" \
  -d '{"company_name":"Anthropic","recipient_email":"you@example.com"}'
```

## Things worth mentioning in an interview

- **202 + BackgroundTasks over sync response**: search + LLM latency (~15s+)
  shouldn't block the HTTP request; the client polls or checks the DB/email
  for the result instead.
- **Graceful degradation at every I/O boundary**: search, LLM, DB, and SMTP
  calls are each independently fault-isolated — a failure in one doesn't
  cascade or crash the process, it just marks that job `failed` with a
  reason.
- **Idempotent schema bootstrap**: `CREATE TABLE IF NOT EXISTS` run on every
  startup makes local dev (and redeploys) require zero manual DB setup steps.
- **Dev/prod parity without infra**: the console/file email fallback means
  the exact same code path (Jinja2 render → HTML) runs in dev and prod; only
  the delivery mechanism swaps.
