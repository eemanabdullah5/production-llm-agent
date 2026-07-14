# market-research-agent — workspace memory

FastAPI + LangGraph agent that researches a company (Serper search → Gemini
synthesis), persists reports to Postgres, and emails/saves the result. See
`README.md` for full architecture. This file is operational configuration
context for any AI agent working in this repo — read it before touching
`main.py`, `agent.py`, `.env`, or the database.

## Active configuration (do not silently change)

- **LLM model: `gemini-2.5-flash`** is the working production model, set via
  `GEMINI_MODEL` in `.env`. `gemini-2.0-flash` is **not usable on this
  project's API key** — it returns `429 RESOURCE_EXHAUSTED` with a hard
  `limit: 0` free-tier quota, not a transient rate limit. Do not "fix" a bug
  by downgrading the model back to `2.0-flash`.
- **Postgres runs in Docker on host port `5433`**, not the default `5432`.
  Container: `market-agent-db`. `DATABASE_URL` in `.env` must stay pointed at
  `localhost:5433` — port `5432` is occupied by an unrelated local container
  (`saas_postgres`) on this machine. Don't "correct" the port back to 5432.
- **`SMTP_SERVER` defaults to `"console"`** for local dev. In this mode
  `send_report_email()` (in `main.py`) skips `smtplib` entirely and instead
  prints `" [SMTP Fallback] Outputting report to local workspace..."` and
  writes the rendered HTML report to `latest_report.html` in the project
  root. This is intentional dev/prod parity behavior, not a stub to replace —
  only bypass it if the user explicitly wants to send real email and
  provides a real SMTP host.

## Guardrails — do not do these without explicit user instruction

- **Never remove or "simplify away" the FastAPI `lifespan` DB auto-init** in
  `main.py`. On every startup it reads `init.sql` and runs
  `CREATE TABLE IF NOT EXISTS research_reports` + indexes against
  `DATABASE_URL`, catching connection failures so the app stays up even if
  Postgres isn't reachable yet. This is what makes local dev require zero
  manual `psql` steps — reverting it to a plain `@app.on_event("startup")`-less
  setup or deleting the schema bootstrap breaks that.
- **Never overwrite `.env` with `.env.example` defaults or regenerate it from
  scratch.** `.env` holds real, working `GEMINI_API_KEY` and `SERPER_API_KEY`
  values plus the project's actual `DATABASE_URL`/`SMTP_SERVER` settings
  described above. If `.env` needs a new key, add it — don't replace the
  file wholesale.
- Both `search_node` and `analysis_node` in `agent.py`, and every DB/SMTP
  call in `main.py`'s background job, are deliberately wrapped in
  `try/except` so a failure in one stage degrades gracefully (marks the job
  `failed` with a reason) instead of crashing the process. Preserve that
  pattern when editing — don't let exceptions propagate uncaught out of the
  background task.
