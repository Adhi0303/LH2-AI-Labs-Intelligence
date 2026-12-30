"""PostgreSQL storage and the job queue. Every function takes an open connection."""

from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app import config
from app.models import Signal

ACTIVE = "('pending', 'running', 'retry')"


def connect(url: str | None = None) -> psycopg.Connection:
    # Prepared statements are off because Neon's pooler shares connections between clients.
    return psycopg.connect(
        url or config.required("DATABASE_URL"),
        autocommit=True,
        row_factory=dict_row,
        connect_timeout=30,
        prepare_threshold=None,
    )


def init(conn) -> None:
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(712026)")  # two processes may start together
        conn.execute(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))


# --- runs ---------------------------------------------------------------------------------------


def expire_stale_runs(conn) -> None:
    """A dispatch that never started, or a worker that died, must not block future runs."""
    conn.execute(
        """UPDATE runs SET status = 'expired', finished_at = now(), error = 'run did not start in time'
           WHERE status = 'queued' AND requested_at < now() - interval '15 minutes'"""
    )
    conn.execute(
        """UPDATE runs SET status = 'expired', finished_at = now(), error = 'worker stopped responding'
           WHERE status = 'running' AND heartbeat_at < now() - make_interval(mins => %s)""",
        [config.LEASE_MINUTES],
    )


def active_run(conn):
    return conn.execute("SELECT * FROM runs WHERE status IN ('queued', 'running')").fetchone()


def request_run(conn) -> tuple[dict | None, str]:
    """Returns (run, 'created' | 'active' | 'cooldown')."""
    expire_stale_runs(conn)
    if run := active_run(conn):
        return run, "active"
    recent = conn.execute(
        """SELECT * FROM runs WHERE trigger = 'manual'
           AND requested_at > now() - make_interval(secs => %s) ORDER BY requested_at DESC LIMIT 1""",
        [config.RUN_COOLDOWN_SECONDS],
    ).fetchone()
    if recent:
        return recent, "cooldown"
    run = conn.execute(
        "INSERT INTO runs (trigger, status) VALUES ('manual', 'queued') ON CONFLICT DO NOTHING RETURNING *"
    ).fetchone()
    return (run, "created") if run else (active_run(conn), "active")


def start_run(conn, run_id: str | None, trigger: str) -> dict | None:
    """Take the requested run, adopt any queued one, or create a new one. None if one is running."""
    expire_stale_runs(conn)
    begin = """UPDATE runs SET status = 'running', started_at = now(), heartbeat_at = now()
               WHERE status = 'queued' AND (%(id)s::uuid IS NULL OR id = %(id)s::uuid) RETURNING *"""
    for candidate in dict.fromkeys([run_id, None]):
        if run := conn.execute(begin, {"id": candidate}).fetchone():
            return run
    return conn.execute(
        """INSERT INTO runs (trigger, status, started_at, heartbeat_at)
           VALUES (%s, 'running', now(), now()) ON CONFLICT DO NOTHING RETURNING *""",
        [trigger],
    ).fetchone()


def heartbeat(conn, run_id) -> None:
    conn.execute("UPDATE runs SET heartbeat_at = now() WHERE id = %s", [run_id])


def finish_run(conn, run_id, status: str, counts: dict | None = None, error: str | None = None) -> None:
    conn.execute(
        "UPDATE runs SET status = %s, counts = %s, error = %s, finished_at = now() WHERE id = %s",
        [status, Jsonb(counts or {}), error, run_id],
    )


# --- companies and jobs -------------------------------------------------------------------------


def upsert_company(conn, key: str, name: str, website: str) -> None:
    """An edited name or website clears last_assessed_at, which causes a fresh assessment."""
    conn.execute(
        """INSERT INTO companies (company_key, name, website) VALUES (%s, %s, %s)
           ON CONFLICT (company_key) DO UPDATE
           SET name = EXCLUDED.name, website = EXCLUDED.website, last_assessed_at = NULL
           WHERE (companies.name, companies.website) IS DISTINCT FROM (EXCLUDED.name, EXCLUDED.website)""",
        [key, name, website],
    )


def queue_due_companies(conn, keys: list[str], run_id) -> int:
    """New, edited or stale companies. Weak results are retried after a day, others after a week."""
    return conn.execute(
        """INSERT INTO jobs (company_id, run_id)
           SELECT c.id, %(run)s FROM companies c
           LEFT JOIN LATERAL (SELECT verdict FROM assessments a WHERE a.company_id = c.id
                              ORDER BY created_at DESC LIMIT 1) a ON true
           WHERE c.company_key = ANY(%(keys)s)
             AND (c.last_assessed_at IS NULL OR c.last_assessed_at < now() -
                  CASE WHEN a.verdict = 'INSUFFICIENT EVIDENCE' THEN interval '1 day'
                       ELSE interval '7 days' END)
             AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.company_id = c.id AND j.status = 'failed'
                             AND j.finished_at > now() - interval '1 day')
           ON CONFLICT DO NOTHING""",
        {"run": run_id, "keys": keys},
    ).rowcount


def claim_job(conn, run_id) -> dict | None:
    """Take one job. SKIP LOCKED means two workers never get the same one."""
    conn.execute(
        """UPDATE jobs SET status = 'failed', finished_at = now(), error = 'worker stopped repeatedly'
           WHERE status = 'running' AND lease_until < now() AND attempts >= %s""",
        [config.MAX_ATTEMPTS],
    )
    return conn.execute(
        """UPDATE jobs SET status = 'running', attempts = attempts + 1, run_id = %s, error = NULL,
                  lease_until = now() + make_interval(mins => %s)
           FROM companies c
           WHERE c.id = jobs.company_id AND jobs.id = (
               SELECT id FROM jobs
               WHERE (status IN ('pending', 'retry') AND next_attempt_at <= now())
                  OR (status = 'running' AND lease_until < now())
               ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
           RETURNING jobs.id, jobs.company_id, jobs.attempts, c.company_key, c.name, c.website""",
        [run_id, config.LEASE_MINUTES],
    ).fetchone()


def save_signals(conn, job_id, signals: list[Signal]) -> None:
    with conn.transaction():
        conn.execute("DELETE FROM signals WHERE job_id = %s", [job_id])  # a retry replaces its own evidence
        for s in signals:
            conn.execute(
                """INSERT INTO signals (job_id, ref, source_type, kind, status, url, text, published_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                [
                    job_id,
                    s.ref,
                    s.source_type,
                    s.kind,
                    s.status,
                    s.url,
                    s.text.replace("\x00", ""),
                    s.published_at,
                ],
            )


def save_assessment(conn, job: dict, row: dict) -> None:
    """Assessment, job and company change together or not at all."""
    with conn.transaction():
        conn.execute(
            """INSERT INTO assessments (job_id, company_id, verdict, score, confidence, domain,
                                        data_asset, ownership, details, model)
               VALUES (%(job_id)s, %(company_id)s, %(verdict)s, %(score)s, %(confidence)s, %(domain)s,
                       %(data_asset)s, %(ownership)s, %(details)s, %(model)s)
               ON CONFLICT (job_id) DO NOTHING""",
            {**row, "details": Jsonb(row["details"]), "job_id": job["id"], "company_id": job["company_id"]},
        )
        conn.execute("UPDATE jobs SET status = 'done', finished_at = now() WHERE id = %s", [job["id"]])
        conn.execute("UPDATE companies SET last_assessed_at = now() WHERE id = %s", [job["company_id"]])


def fail_job(conn, job: dict, error: str) -> str:
    """Retry with growing delays, then give up. Returns the new status."""
    final = job["attempts"] >= config.MAX_ATTEMPTS
    status = "failed" if final else "retry"
    conn.execute(
        """UPDATE jobs SET status = %s, error = %s, next_attempt_at = now() + make_interval(mins => %s),
                  finished_at = CASE WHEN %s THEN now() END WHERE id = %s""",
        [status, error[:300], 5 * 2 ** job["attempts"], final, job["id"]],
    )
    return status


def defer_job(conn, job: dict, reason: str) -> None:
    """A provider limit is not the company's fault, so it does not use up an attempt."""
    conn.execute(
        """UPDATE jobs SET status = 'retry', attempts = attempts - 1, error = %s,
                  next_attempt_at = now() + interval '10 minutes' WHERE id = %s""",
        [reason[:300], job["id"]],
    )


def llm_assessments_today(conn) -> int:
    return conn.execute(
        """SELECT count(*) AS n FROM assessments
           WHERE model IS NOT NULL AND created_at > now() - interval '1 day'"""
    ).fetchone()["n"]


# --- reading ------------------------------------------------------------------------------------

_COMPANIES = """
    SELECT c.id, c.company_key, c.name, c.website, j.status AS job_status, j.error AS job_error,
           a.verdict, a.score, a.confidence, a.domain, a.data_asset, a.ownership, a.details, a.model,
           a.job_id AS assessed_job_id, a.created_at AS assessed_at
    FROM companies c
    LEFT JOIN LATERAL (SELECT * FROM jobs WHERE company_id = c.id ORDER BY created_at DESC LIMIT 1) j ON true
    LEFT JOIN LATERAL (SELECT * FROM assessments WHERE company_id = c.id
                       ORDER BY created_at DESC LIMIT 1) a ON true
"""


def list_companies(conn, verdict: str | None = None, domain: str | None = None) -> list[dict]:
    return conn.execute(
        _COMPANIES
        + """WHERE (%(v)s::text IS NULL OR a.verdict = %(v)s) AND (%(d)s::text IS NULL OR a.domain = %(d)s)
             ORDER BY (a.verdict = 'STRONG') DESC NULLS LAST, (a.verdict = 'INSUFFICIENT EVIDENCE'),
                      a.score DESC NULLS LAST, a.confidence DESC NULLS LAST, c.name""",
        {"v": verdict, "d": domain},
    ).fetchall()


def get_company(conn, company_id: str) -> dict | None:
    company = conn.execute(_COMPANIES + "WHERE c.id = %s", [company_id]).fetchone()
    if company:
        company["signals"] = conn.execute(
            """SELECT ref, source_type, kind, status, url, published_at, fetched_at, text
               FROM signals WHERE job_id = %s ORDER BY id""",
            [company["assessed_job_id"]],
        ).fetchall()
    return company


def get_run(conn, run_id: str) -> dict | None:
    run = conn.execute("SELECT * FROM runs WHERE id = %s", [run_id]).fetchone()
    if run:
        run["jobs"] = conn.execute(
            """SELECT c.name, j.status, j.attempts, j.error FROM jobs j
               JOIN companies c ON c.id = j.company_id WHERE j.run_id = %s ORDER BY j.created_at""",
            [run_id],
        ).fetchall()
    return run


def latest_run(conn) -> dict | None:
    return conn.execute("SELECT * FROM runs ORDER BY requested_at DESC LIMIT 1").fetchone()
