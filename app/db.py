"""Postgres logging -- guard.pr_action (STOL/CAIA PR lifecycle guard).

Plain psycopg3, sync connections opened per-call (poll cadence is 5 min;
no pool needed at this volume). Schema created idempotently on startup.
"""
import logging
from datetime import datetime, timezone
from typing import Optional

import psycopg

from app import config

logger = logging.getLogger("caia-pr-lifecycle-guard.db")

SCHEMA_SQL = """
CREATE SCHEMA IF NOT EXISTS guard;

CREATE TABLE IF NOT EXISTS guard.pr_action (
    id BIGSERIAL PRIMARY KEY,
    repo TEXT NOT NULL,
    pr_number INT NOT NULL,
    branch TEXT,
    pr_created_at TIMESTAMPTZ,
    age_seconds INT,
    ci_status TEXT,
    decision TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS pr_action_repo_pr_idx ON guard.pr_action (repo, pr_number);
CREATE INDEX IF NOT EXISTS pr_action_created_idx ON guard.pr_action (created_at);

CREATE TABLE IF NOT EXISTS guard.circuit_breaker (
    id BIGSERIAL PRIMARY KEY,
    repo TEXT NOT NULL,
    pattern TEXT NOT NULL,
    pr_count INT NOT NULL,
    tripped_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    cleared_at TIMESTAMPTZ,
    UNIQUE (repo, pattern, tripped_at)
);
"""


def get_conn():
    return psycopg.connect(config.DATABASE_URL, autocommit=True)


def init_schema() -> None:
    if not config.DATABASE_URL:
        logger.warning("DATABASE_URL not set; skipping schema init (logging disabled)")
        return
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(SCHEMA_SQL)
    logger.info("guard schema ensured")


def log_action(
    repo: str,
    pr_number: int,
    branch: Optional[str],
    pr_created_at: Optional[datetime],
    age_seconds: Optional[int],
    ci_status: Optional[str],
    decision: str,
    action: str,
    detail: str = "",
) -> None:
    if not config.DATABASE_URL:
        logger.info("[no-db] %s #%s decision=%s action=%s detail=%s", repo, pr_number, decision, action, detail)
        return
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO guard.pr_action
                        (repo, pr_number, branch, pr_created_at, age_seconds, ci_status, decision, action, detail)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (repo, pr_number, branch, pr_created_at, age_seconds, ci_status, decision, action, detail),
                )
    except Exception:
        logger.exception("failed to log guard action repo=%s pr=%s", repo, pr_number)


def trip_circuit_breaker(repo: str, pattern: str, pr_count: int) -> None:
    if not config.DATABASE_URL:
        return
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO guard.circuit_breaker (repo, pattern, pr_count) VALUES (%s, %s, %s) "
                    "ON CONFLICT DO NOTHING",
                    (repo, pattern, pr_count),
                )
    except Exception:
        logger.exception("failed to record circuit breaker trip repo=%s pattern=%s", repo, pattern)


def hourly_summary() -> dict:
    """Median age of currently-open PRs is computed by the caller from the
    live GitHub poll (this table only has *actions*, not open-PR snapshots).
    This returns the last-hour action counts used by the hourly reporter."""
    empty = {"merged": 0, "escalated": 0, "branches_deleted": 0, "p1_alerts": 0}
    if not config.DATABASE_URL:
        return empty
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT action, count(*) FROM guard.pr_action
                    WHERE created_at > now() - interval '1 hour'
                    GROUP BY action
                    """
                )
                action_rows = dict(cur.fetchall())
                cur.execute(
                    """
                    SELECT decision, count(*) FROM guard.pr_action
                    WHERE created_at > now() - interval '1 hour'
                    GROUP BY decision
                    """
                )
                decision_rows = dict(cur.fetchall())
        return {
            "merged": action_rows.get("auto_merge", 0),
            "escalated": action_rows.get("escalate_discord", 0),
            "branches_deleted": action_rows.get("branch_delete", 0),
            "p1_alerts": decision_rows.get("escalate_p1", 0),
        }
    except Exception:
        logger.exception("hourly_summary query failed")
        return empty
