"""PostgreSQL storage and the job queue. Every function takes an open connection."""

import uuid
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from app import config
from app.models import Signal


class LeaseLost(Exception):
    """Another worker has taken over this job, so this one must not write anything more."""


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
        """UPDATE runs SET status = 'expired', finished_at = now(),
                  error = 'GitHub did not start a worker in time'
           WHERE status = 'queued' AND requested_at < now() - interval '15 minutes'"""
    )
    conn.execute(
        """UPDATE runs SET status = 'expired', finished_at = now(), error = 'worker stopped responding'
           WHERE status = 'running' AND heartbeat_at < now() - make_interval(mins => %s)""",
        [config.LEASE_MINUTES],
    )


def active_run(conn):
    return conn.execute("SELECT * FROM runs WHERE status IN ('queued', 'running')").fetchone()


def request_run(conn, cooldown: bool = True) -> tuple[dict | None, str]:
    """Returns (run, 'created' | 'active' | 'cooldown')."""
    expire_stale_runs(conn)
    if run := active_run(conn):
        return run, "active"
    recent = conn.execute(
        """SELECT * FROM runs WHERE trigger = 'manual'
           AND requested_at > now() - make_interval(secs => %s) ORDER BY requested_at DESC LIMIT 1""",
        [config.RUN_COOLDOWN_SECONDS],
    ).fetchone()
    if recent and cooldown:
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


def finish_run(conn, run_id, status: str, counts=None, error=None, sheet_error=None) -> None:
    """Research errors and Sheet errors are kept apart: a failed write does not mean failed research."""
    conn.execute(
        """UPDATE runs SET status = %s, counts = %s, error = %s, sheet_error = %s, finished_at = now()
           WHERE id = %s""",
        [status, Jsonb(counts or {}), error, sheet_error, run_id],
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


def submit_company(conn, key: str, name: str, website: str) -> tuple[dict, str]:
    """A company typed into the website. It joins the list and the Sheet only once saved.

    Returns (company, 'existing' | 'waiting' | 'queued' | 'limit').
    """
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(712027)")  # makes the daily limit exact
        company = conn.execute(_COMPANIES + "WHERE c.company_key = %s", [key]).fetchone()
        if company:
            if company["job_status"] in ("pending", "running", "retry"):
                return company, "waiting"
            if company["verdict"] and company["verdict"] != "INSUFFICIENT EVIDENCE":
                return company, "existing"
        used = conn.execute(
            "SELECT count(*) AS n FROM companies WHERE submitted_at > now() - interval '1 day'"
        ).fetchone()["n"]
        if used >= config.DAILY_SUBMISSION_LIMIT:
            return company or {}, "limit"
        conn.execute(
            """INSERT INTO companies (company_key, name, website, submitted_at, saved)
               VALUES (%s, %s, %s, now(), false)
               ON CONFLICT (company_key) DO UPDATE SET submitted_at = now()""",
            [key, name, website],
        )
        conn.execute(
            """INSERT INTO jobs (company_id) SELECT id FROM companies WHERE company_key = %s
               ON CONFLICT DO NOTHING""",
            [key],
        )
        return conn.execute(_COMPANIES + "WHERE c.company_key = %s", [key]).fetchone(), "queued"


def save_company(conn, company_id: str) -> bool:
    """Keep a searched company: show it in the list and add it to the Sheet. False if already saved."""
    return bool(
        conn.execute(
            "UPDATE companies SET saved = true, sheet_pending = true WHERE id = %s AND NOT saved",
            [company_id],
        ).rowcount
    )


def companies_missing_from_sheet(conn) -> list[dict]:
    return conn.execute(
        "SELECT company_key, name, website FROM companies WHERE sheet_pending ORDER BY submitted_at"
    ).fetchall()


def mark_in_sheet(conn, keys: list[str]) -> None:
    conn.execute(
        """UPDATE companies SET sheet_pending = false, saved = true
           WHERE (sheet_pending OR NOT saved) AND company_key = ANY(%s)""",
        [keys],
    )


def due_jobs(conn) -> int:
    return conn.execute(
        "SELECT count(*) AS n FROM jobs WHERE status IN ('pending', 'retry') AND next_attempt_at <= now()"
    ).fetchone()["n"]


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
                  claim_id = %s, started_at = now(),
                  lease_until = now() + make_interval(mins => %s)
           FROM companies c
           WHERE c.id = jobs.company_id AND jobs.id = (
               SELECT id FROM jobs
               WHERE (status IN ('pending', 'retry') AND next_attempt_at <= now())
                  OR (status = 'running' AND lease_until < now())
               ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
           RETURNING jobs.id, jobs.claim_id, jobs.company_id, jobs.attempts,
                     c.company_key, c.name, c.website""",
        [run_id, uuid.uuid4(), config.LEASE_MINUTES],
    ).fetchone()


def renew_lease(conn, job: dict) -> bool:
    return bool(
        conn.execute(
            """UPDATE jobs SET lease_until = now() + make_interval(mins => %s)
               WHERE id = %s AND claim_id = %s AND status = 'running'""",
            [config.LEASE_MINUTES, job["id"], job["claim_id"]],
        ).rowcount
    )


def _still_ours(conn, job: dict) -> None:
    """Locks the job until the transaction ends. Each claim has its own id, so a stale worker fails here."""
    row = conn.execute(
        "SELECT 1 FROM jobs WHERE id = %s AND claim_id = %s AND status = 'running' FOR UPDATE",
        [job["id"], job["claim_id"]],
    ).fetchone()
    if row is None:
        raise LeaseLost(job["id"])


def save_signals(conn, job: dict, signals: list[Signal]) -> None:
    job_id = job["id"]
    with conn.transaction():
        _still_ours(conn, job)
        conn.execute("DELETE FROM signals WHERE job_id = %s", [job_id])  # a retry replaces its own evidence
        for s in signals:
            conn.execute(
                """INSERT INTO signals
                       (job_id, ref, source_type, kind, status, url, text, published_at, publisher)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [
                    job_id,
                    s.ref,
                    s.source_type,
                    s.kind,
                    s.status,
                    s.url,
                    s.text.replace("\x00", ""),
                    s.published_at,
                    s.publisher,
                ],
            )


def save_assessment(conn, job: dict, row: dict) -> None:
    """Assessment, job and company change together or not at all."""
    with conn.transaction():
        _still_ours(conn, job)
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
                  finished_at = CASE WHEN %s THEN now() END
           WHERE id = %s AND claim_id = %s AND status = 'running'""",
        [status, error[:300], 5 * 2 ** job["attempts"], final, job["id"], job["claim_id"]],
    )
    return status


def defer_job(conn, job: dict, reason: str) -> None:
    """A provider limit is not the company's fault, so it does not use up an attempt."""
    conn.execute(
        """UPDATE jobs SET status = 'retry', attempts = attempts - 1, error = %s,
                  next_attempt_at = now() + interval '10 minutes'
           WHERE id = %s AND claim_id = %s AND status = 'running'""",
        [reason[:300], job["id"], job["claim_id"]],
    )


def llm_assessments_today(conn) -> int:
    return conn.execute(
        """SELECT count(*) AS n FROM assessments
           WHERE model IS NOT NULL AND created_at > now() - interval '1 day'"""
    ).fetchone()["n"]


# --- reading ------------------------------------------------------------------------------------

_COMPANIES = """
    SELECT c.id, c.company_key, c.name, c.website, c.saved, j.status AS job_status, j.error AS job_error,
           a.verdict, a.score, a.confidence, a.domain, a.data_asset, a.ownership, a.details, a.model,
           a.job_id AS assessed_job_id, a.created_at AS assessed_at
    FROM companies c
    LEFT JOIN LATERAL (SELECT * FROM jobs WHERE company_id = c.id ORDER BY created_at DESC LIMIT 1) j ON true
    LEFT JOIN LATERAL (SELECT * FROM assessments WHERE company_id = c.id
                       ORDER BY created_at DESC LIMIT 1) a ON true
"""


def list_companies(
    conn, verdict: str | None = None, domain: str | None = None, saved_only=False
) -> list[dict]:
    return conn.execute(
        _COMPANIES
        + """WHERE (%(v)s::text IS NULL OR a.verdict = %(v)s) AND (%(d)s::text IS NULL OR a.domain = %(d)s)
               AND (c.saved OR NOT %(s)s)
             ORDER BY (a.verdict = 'STRONG') DESC NULLS LAST, (a.verdict = 'INSUFFICIENT EVIDENCE'),
                      a.score DESC NULLS LAST, a.confidence DESC NULLS LAST, c.name""",
        {"v": verdict, "d": domain, "s": saved_only},
    ).fetchall()


def get_company(conn, company_id: str) -> dict | None:
    company = conn.execute(_COMPANIES + "WHERE c.id = %s", [company_id]).fetchone()
    if company:
        company["signals"] = conn.execute(
            """SELECT ref, source_type, kind, status, url, published_at, fetched_at, publisher, text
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


def stats(conn) -> dict:
    """Numbers for the status panel. Contains no settings, keys or addresses."""
    totals = conn.execute(
        """SELECT (SELECT count(*) FROM companies WHERE saved) AS companies,
                  count(*) FILTER (WHERE status = 'done') AS jobs_done,
                  count(*) FILTER (WHERE status = 'failed') AS jobs_failed,
                  count(*) FILTER (WHERE status = 'retry') AS jobs_deferred,
                  count(*) FILTER (WHERE status IN ('pending', 'running')) AS jobs_active,
                  round(avg(extract(epoch FROM finished_at - started_at)) FILTER (WHERE status = 'done'))::int
                      AS average_research_seconds,
                  (SELECT max(created_at) FROM assessments) AS last_assessment_at
           FROM jobs"""
    ).fetchone()
    models = conn.execute(
        "SELECT model, count(*) AS n FROM assessments WHERE model IS NOT NULL GROUP BY model ORDER BY n DESC"
    ).fetchall()
    sources = conn.execute(
        """SELECT source_type, count(*) FILTER (WHERE status = 'ok') AS read,
                  count(*) FILTER (WHERE status <> 'ok') AS not_read
           FROM signals GROUP BY source_type ORDER BY source_type"""
    ).fetchall()
    synced = conn.execute(
        """SELECT sheet_error, finished_at FROM runs WHERE status = 'done' OR sheet_error IS NOT NULL
           ORDER BY finished_at DESC LIMIT 1"""
    ).fetchone()
    sheet = {"status": "no runs yet"}
    if synced:
        sheet = {"status": "failed" if synced["sheet_error"] else "in sync", "at": synced["finished_at"]}
        if synced["sheet_error"]:
            sheet["error"] = synced["sheet_error"]
    return {**totals, "models": {m["model"]: m["n"] for m in models}, "sources": sources, "sheet": sheet}


def latest_run(conn) -> dict | None:
    return conn.execute("SELECT * FROM runs ORDER BY requested_at DESC LIMIT 1").fetchone()
