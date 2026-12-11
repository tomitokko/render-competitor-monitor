"""Postgres access for the web service and the workflow.

Every function opens its own short-lived connection, so the same code works
from the web service and from workflow runs (each run is its own instance).
"""

import os

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

SCHEMA = """
CREATE TABLE IF NOT EXISTS competitors (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    url         TEXT NOT NULL UNIQUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per monitoring run ("check"). The report lives here too.
CREATE TABLE IF NOT EXISTS checks (
    id                 SERIAL PRIMARY KEY,
    status             TEXT NOT NULL DEFAULT 'queued',
    flow_run_id        TEXT,
    simulate_failure   BOOLEAN NOT NULL DEFAULT false,
    simulate_crash     BOOLEAN NOT NULL DEFAULT false,
    failure_triggered  BOOLEAN NOT NULL DEFAULT false,
    crash_triggered    BOOLEAN NOT NULL DEFAULT false,
    summary            TEXT,
    summary_source     TEXT,
    changes            JSONB,
    error              TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at        TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS snapshots (
    id             SERIAL PRIMARY KEY,
    check_id       INTEGER NOT NULL REFERENCES checks(id) ON DELETE CASCADE,
    competitor_id  INTEGER NOT NULL REFERENCES competitors(id) ON DELETE CASCADE,
    content        TEXT NOT NULL,
    content_hash   TEXT NOT NULL,
    fetched_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (check_id, competitor_id)
);

-- State for the built-in demo competitor page (/demo/acme-pricing).
CREATE TABLE IF NOT EXISTS demo_page (
    id       INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    version  INTEGER NOT NULL DEFAULT 1
);
INSERT INTO demo_page (id, version) VALUES (1, 1) ON CONFLICT (id) DO NOTHING;
"""

TERMINAL_STATUSES = {"succeeded", "failed", "canceled"}


def connect() -> psycopg.Connection:
    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True, row_factory=dict_row)


def init_schema() -> None:
    with connect() as conn:
        conn.execute(SCHEMA)


# --- competitors -------------------------------------------------------------

def list_competitors() -> list[dict]:
    with connect() as conn:
        return conn.execute("SELECT id, name, url FROM competitors ORDER BY id").fetchall()


def add_competitor(name: str, url: str) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO competitors (name, url) VALUES (%s, %s) "
            "ON CONFLICT (url) DO UPDATE SET name = EXCLUDED.name",
            (name, url),
        )


def delete_competitor(competitor_id: int) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM competitors WHERE id = %s", (competitor_id,))


def load_targets() -> list[dict]:
    """Workflow step: the competitors to check in this run."""
    return [dict(row) for row in list_competitors()]


# --- checks ------------------------------------------------------------------

def create_check(simulate_failure: bool, simulate_crash: bool) -> int:
    with connect() as conn:
        row = conn.execute(
            "INSERT INTO checks (simulate_failure, simulate_crash) VALUES (%s, %s) RETURNING id",
            (simulate_failure, simulate_crash),
        ).fetchone()
        return row["id"]


def set_check_started(check_id: int, flow_run_id: str) -> None:
    with connect() as conn:
        # Only move queued -> running: a fast run may already have finished.
        conn.execute(
            "UPDATE checks SET flow_run_id = %s, "
            "status = CASE WHEN status = 'queued' THEN 'running' ELSE status END WHERE id = %s",
            (flow_run_id, check_id),
        )


def get_check(check_id: int) -> dict | None:
    with connect() as conn:
        return conn.execute("SELECT * FROM checks WHERE id = %s", (check_id,)).fetchone()


def list_checks(limit: int = 12) -> list[dict]:
    with connect() as conn:
        return conn.execute(
            "SELECT id, status, created_at, finished_at, simulate_failure, simulate_crash, "
            "  (SELECT count(*) FROM jsonb_array_elements(COALESCE(changes, '[]'::jsonb)) e "
            "   WHERE e->>'status' = 'changed') AS changed_count, "
            "  (SELECT count(*) FROM jsonb_array_elements(COALESCE(changes, '[]'::jsonb)) e "
            "   WHERE e->>'status' = 'baseline') AS baseline_count "
            "FROM checks ORDER BY id DESC LIMIT %s",
            (limit,),
        ).fetchall()


def latest_briefing() -> dict | None:
    with connect() as conn:
        return conn.execute(
            "SELECT id, summary, summary_source, created_at FROM checks "
            "WHERE status = 'succeeded' AND summary IS NOT NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()


def check_progress(check_id: int) -> dict:
    """How many pages this check has fetched so far, out of the watchlist."""
    with connect() as conn:
        fetched = conn.execute(
            "SELECT count(*) AS n FROM snapshots WHERE check_id = %s", (check_id,)
        ).fetchone()["n"]
        total = conn.execute("SELECT count(*) AS n FROM competitors").fetchone()["n"]
    return {"fetched": fetched, "total": total}


def finish_check(check_id: int, status: str, summary: str | None = None,
                 summary_source: str | None = None, changes: list | None = None,
                 error: str | None = None) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE checks SET status = %s, summary = %s, summary_source = %s, changes = %s, "
            "error = %s, finished_at = now() WHERE id = %s",
            (status, summary, summary_source, Jsonb(changes) if changes is not None else None,
             error, check_id),
        )


def claim_simulated_failure(check_id: int) -> bool:
    """True exactly once per check, if the user asked for a simulated failure.

    The flag lives in Postgres, so it works across the separate instances
    Render starts for each attempt.
    """
    with connect() as conn:
        row = conn.execute(
            "UPDATE checks SET failure_triggered = true "
            "WHERE id = %s AND simulate_failure AND NOT failure_triggered RETURNING id",
            (check_id,),
        ).fetchone()
        return row is not None


def claim_simulated_crash(check_id: int) -> bool:
    """True exactly once per check, if the user asked for a simulated crash."""
    with connect() as conn:
        row = conn.execute(
            "UPDATE checks SET crash_triggered = true "
            "WHERE id = %s AND simulate_crash AND NOT crash_triggered RETURNING id",
            (check_id,),
        ).fetchone()
        return row is not None


# --- snapshots ---------------------------------------------------------------

def save_snapshot(check_id: int, competitor_id: int, content: str, content_hash: str) -> None:
    # Upsert, so a retried task never stores the same page twice for one check.
    with connect() as conn:
        conn.execute(
            "INSERT INTO snapshots (check_id, competitor_id, content, content_hash) "
            "VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (check_id, competitor_id) DO UPDATE "
            "SET content = EXCLUDED.content, content_hash = EXCLUDED.content_hash, fetched_at = now()",
            (check_id, competitor_id, content, content_hash),
        )


def snapshot_pair(check_id: int, competitor_id: int) -> tuple[str | None, str | None]:
    """(previous content, current content) for one competitor in one check."""
    with connect() as conn:
        current = conn.execute(
            "SELECT content FROM snapshots WHERE check_id = %s AND competitor_id = %s",
            (check_id, competitor_id),
        ).fetchone()
        previous = conn.execute(
            "SELECT content FROM snapshots WHERE competitor_id = %s AND check_id < %s "
            "ORDER BY check_id DESC LIMIT 1",
            (competitor_id, check_id),
        ).fetchone()
    return (previous["content"] if previous else None, current["content"] if current else None)


# --- demo competitor page ----------------------------------------------------

def demo_version() -> int:
    with connect() as conn:
        return conn.execute("SELECT version FROM demo_page WHERE id = 1").fetchone()["version"]


def toggle_demo_version() -> int:
    with connect() as conn:
        row = conn.execute(
            "UPDATE demo_page SET version = CASE WHEN version = 1 THEN 2 ELSE 1 END "
            "WHERE id = 1 RETURNING version"
        ).fetchone()
        return row["version"]
