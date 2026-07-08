-- Market Research Agent — database schema

CREATE TABLE IF NOT EXISTS research_reports (
    id              SERIAL PRIMARY KEY,
    company_name    TEXT NOT NULL,
    report_markdown TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'completed'
                        CHECK (status IN ('running', 'completed', 'failed')),
    error_message   TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at    TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_research_reports_company_name
    ON research_reports (company_name);

CREATE INDEX IF NOT EXISTS idx_research_reports_created_at
    ON research_reports (created_at DESC);
