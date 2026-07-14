"""FastAPI service for the market research agent.

Exposes POST /api/research, which kicks off a background job that runs the
LangGraph agent, persists the result to Postgres, and emails the report.
"""

import logging
import os
import smtplib
from contextlib import asynccontextmanager, contextmanager
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import markdown as markdown_lib
import psycopg2
from fastapi import BackgroundTasks, FastAPI, status
from jinja2 import Template
from pydantic import BaseModel, EmailStr

from agent import run_research

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
INIT_SQL_PATH = BASE_DIR / "init.sql"
LOCAL_REPORT_PATH = BASE_DIR / "latest_report.html"

DATABASE_URL = os.environ.get("DATABASE_URL", "")

EMAIL_TEMPLATE = Template(
    """\
<html>
  <body style="font-family: -apple-system, Arial, sans-serif; color: #1a1a1a;">
    <h2 style="margin-bottom: 0;">Market Research Report</h2>
    <p style="color: #666; margin-top: 4px;">{{ company_name }}</p>
    <hr style="border: none; border-top: 1px solid #ddd;" />
    {{ report_html }}
  </body>
</html>
"""
)

SMTP_SERVER = os.environ.get("SMTP_SERVER", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM_EMAIL = os.environ.get("SMTP_FROM_EMAIL", SMTP_USERNAME)
SMTP_USE_TLS = os.environ.get("SMTP_USE_TLS", "true").lower() == "true"


# --- Startup: auto-create schema so local dev never needs a manual psql step ---


def init_db_schema() -> None:
    if not DATABASE_URL:
        logger.warning("DATABASE_URL is not set; skipping automatic schema setup.")
        return

    try:
        schema_sql = INIT_SQL_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("Could not read %s for automatic schema setup: %s", INIT_SQL_PATH, exc)
        return

    try:
        with get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(schema_sql)
            conn.commit()
    except psycopg2.OperationalError as exc:
        logger.warning(
            "Could not connect to Postgres at startup (%s). The app will keep "
            "running, but DB-dependent requests will fail until Postgres is reachable.",
            exc,
        )
        return
    except psycopg2.Error as exc:
        logger.warning("Failed to auto-create database schema: %s", exc)
        return

    logger.info("Database schema is ready (research_reports table verified).")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db_schema()
    yield


app = FastAPI(title="Market Research Agent", lifespan=lifespan)


class ResearchRequest(BaseModel):
    company_name: str
    recipient_email: EmailStr


# --- Postgres helper -------------------------------------------------------


@contextmanager
def get_connection():
    conn = psycopg2.connect(DATABASE_URL)
    try:
        yield conn
    finally:
        conn.close()


def create_running_report(company_name: str) -> int:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO research_reports (company_name, report_markdown, status)
                VALUES (%s, %s, 'running')
                RETURNING id
                """,
                (company_name, ""),
            )
            report_id = cur.fetchone()[0]
        conn.commit()
    return report_id


def complete_report(report_id: int, report_markdown: str) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE research_reports
                SET report_markdown = %s, status = 'completed', completed_at = now()
                WHERE id = %s
                """,
                (report_markdown, report_id),
            )
        conn.commit()


def fail_report(report_id: int, error_message: str) -> None:
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE research_reports
                SET status = 'failed', error_message = %s, completed_at = now()
                WHERE id = %s
                """,
                (error_message, report_id),
            )
        conn.commit()


# --- Email helper ------------------------------------------------------------


def send_report_email(recipient_email: str, company_name: str, report_markdown: str) -> None:
    report_html = markdown_lib.markdown(report_markdown, extensions=["tables", "fenced_code"])
    email_html = EMAIL_TEMPLATE.render(company_name=company_name, report_html=report_html)

    if not SMTP_SERVER or SMTP_SERVER.strip().lower() == "console":
        print(" [SMTP Fallback] Outputting report to local workspace...")
        try:
            LOCAL_REPORT_PATH.write_text(email_html, encoding="utf-8")
            print(f" [SMTP Fallback] Report saved to {LOCAL_REPORT_PATH}")
        except OSError as exc:
            logger.error("Failed to write local report fallback file: %s", exc)
        return

    if not SMTP_USERNAME or not SMTP_PASSWORD:
        logger.error("SMTP is not configured; skipping email send.")
        return

    message = MIMEMultipart("alternative")
    message["Subject"] = f"Market Research Report: {company_name}"
    message["From"] = SMTP_FROM_EMAIL
    message["To"] = recipient_email
    message.attach(MIMEText(report_markdown, "plain"))
    message.attach(MIMEText(email_html, "html"))

    try:
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=30) as server:
            if SMTP_USE_TLS:
                server.starttls()
            server.login(SMTP_USERNAME, SMTP_PASSWORD)
            server.sendmail(SMTP_FROM_EMAIL, [recipient_email], message.as_string())
    except smtplib.SMTPException as exc:
        logger.error("Failed to send report email to %r: %s", recipient_email, exc)


# --- Background job ----------------------------------------------------------


def process_research_job(company_name: str, recipient_email: str) -> None:
    try:
        report_id = create_running_report(company_name)
    except Exception as exc:  # noqa: BLE001 - background job must not crash the worker
        logger.error("Failed to create report row for %r: %s", company_name, exc)
        return

    try:
        result_state = run_research(company_name)
    except Exception as exc:  # noqa: BLE001 - background job must not crash the worker
        logger.error("Agent run failed for %r: %s", company_name, exc)
        _try_fail_report(report_id, str(exc))
        return

    final_report = result_state.get("final_report", "")
    agent_status = result_state.get("status", "failed")

    try:
        if agent_status == "completed":
            complete_report(report_id, final_report)
        else:
            fail_report(report_id, final_report or "Agent run did not complete successfully.")
    except Exception as exc:  # noqa: BLE001 - background job must not crash the worker
        logger.error("Failed to persist report result for %r: %s", company_name, exc)

    send_report_email(recipient_email, company_name, final_report)


def _try_fail_report(report_id: int, error_message: str) -> None:
    try:
        fail_report(report_id, error_message)
    except Exception as exc:  # noqa: BLE001 - background job must not crash the worker
        logger.error("Failed to mark report %s as failed: %s", report_id, exc)


# --- API -----------------------------------------------------------------


@app.post("/api/research", status_code=status.HTTP_202_ACCEPTED)
def start_research(request: ResearchRequest, background_tasks: BackgroundTasks):
    background_tasks.add_task(
        process_research_job, request.company_name, request.recipient_email
    )
    return {
        "status": "accepted",
        "company_name": request.company_name,
        "recipient_email": request.recipient_email,
    }
