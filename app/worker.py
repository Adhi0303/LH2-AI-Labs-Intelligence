"""One pipeline run: read the Sheet, research due companies, judge them, write verdicts back.

Usage: python -m app.worker [--run-id UUID] [--trigger schedule]
"""

import argparse
import logging
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from app import config, db, judge, llm
from app.collectors import collect_all
from app.models import Signal
from app.sheets import AGENT_COLUMNS, Row, Sheet
from app.urls import InvalidURL, company_key, normalize_url

log = logging.getLogger("worker")

STATUS = {"pending": "QUEUED", "running": "RESEARCHING", "retry": "RETRYING", "done": "DONE"}


def identify(row: Row) -> tuple[str, str, str]:
    """(company key, name, clean URL) or InvalidURL."""
    url = normalize_url(row.website)
    key = company_key(url)
    return key, row.company or key, url


def _evidence_cell(details: dict) -> str:
    lines = []
    for own in filter(None, (details.get("licensing_claim"), details.get("ownership_claim"))):
        lines.append(f'{own["type"]}: {own["statement"]} - "{own["quote"]}" ({own["url"]})')
    for c in details.get("claims", []):
        lines.append(f'{c["type"]}: {c["statement"]} - "{c["quote"]}" ({c["url"]})')
    return "\n".join(list(dict.fromkeys(lines))[:5])


def expected_cells(rows: list[Row], companies: dict[str, dict]) -> list[dict]:
    """What the agent columns should say, given the database."""
    result, seen = [], set()
    for row in rows:
        cells: dict = dict.fromkeys(AGENT_COLUMNS, "")
        result.append(cells)
        if not (row.company or row.website):
            continue
        try:
            key, _, _ = identify(row)
        except InvalidURL as exc:
            cells["Status"] = f"FAILED: {exc}"
            continue
        company = companies.get(key)
        if company is None:
            cells["Status"] = "QUEUED"
            continue
        if company["job_status"] == "failed":
            cells["Status"] = f"FAILED: {company['job_error']}"
        else:
            cells["Status"] = STATUS.get(company["job_status"], "QUEUED")
        if company["verdict"]:
            details = company["details"]
            cells.update(
                {
                    "LH2 Domain": company["domain"],
                    "Data Asset": company["data_asset"],
                    "Ownership": company["ownership"],
                    "Verdict": company["verdict"],
                    "Score /12": company["score"],
                    "Confidence /100": company["confidence"],
                    "Evidence": _evidence_cell(details),
                    "Biggest Risk": details.get("biggest_risk", ""),
                    "Unknowns": "\n".join(details.get("unknowns", [])),
                    "Follow-up Question": details.get("follow_up_question", ""),
                    "Updated At": company["assessed_at"].strftime("%Y-%m-%d %H:%M UTC"),
                }
            )
        if key in seen:
            cells["Status"] = "DUPLICATE"
        seen.add(key)
    return result


def no_evidence_row(signals: list[Signal]) -> dict:
    """Nothing could be read, so there is nothing to ask the LLM about."""
    return {
        "verdict": judge.INSUFFICIENT, "score": 0, "confidence": 0, "domain": "None",
        "data_asset": "None identified", "ownership": "UNKNOWN", "model": None,
        "details": {
            "reasoning": "No public source could be read, so no judgment was made.",
            "biggest_risk": "The company could not be verified from public sources.",
            "unknowns": [f"{s.source_type}: {s.text}" for s in signals],
            "follow_up_question": "Is this the correct website for the company?",
            "dimensions": {}, "claims": [], "ownership_claim": None, "conflicts": [], "notes": [],
        },
    }  # fmt: skip


def research(name: str, website: str, key: str, collect=collect_all, assess=llm.assess):
    """Returns (signals, assessment row). The row is None-free and ready to store."""
    signals = collect(name, website, key)
    yield signals
    if not any(s.status == "ok" for s in signals):
        yield no_evidence_row(signals)
        return
    judgment, model = assess(name, website, signals)
    result = judge.evaluate(judgment, signals, company=name)
    yield {
        "verdict": result.verdict,
        "score": result.score,
        "confidence": result.confidence,
        "domain": judgment.domain,
        "data_asset": judgment.data_asset,
        "ownership": result.ownership,
        "model": model,
        "details": {
            "company_does": judgment.company_does,
            "reasoning": judgment.reasoning,
            "biggest_risk": judgment.biggest_risk,
            "unknowns": judgment.unknowns,
            "follow_up_question": judgment.follow_up_question,
            "conflicts": [c.model_dump() for c in judgment.conflicts],
            "dimensions": result.dimensions,
            "claims": result.claims,
            "ownership_claim": result.ownership_claim,
            "licensing_claim": result.licensing_claim,
            "ownership_reason": judgment.ownership.reason,
            "rejected_quotes": result.rejected_quotes,
            "notes": result.notes,
        },
    }


class Pipeline:
    lease_renewal_seconds = 60

    def __init__(self, sheet, connect=db.connect, collect=collect_all, assess=llm.assess):
        self.sheet, self.connect, self.collect, self.assess = sheet, connect, collect, assess
        self.lock = threading.Lock()
        self.counts = {"queued": 0, "done": 0, "retry": 0, "failed": 0}
        self.started = 0
        self.sheet_error: str | None = None  # writing verdicts
        self.ingest_error: str | None = None  # reading rows or adding companies

    @property
    def sheet_problem(self) -> str | None:
        return self.sheet_error or self.ingest_error

    def sync(self, conn) -> None:
        """Results are safe in the database, so a Sheet problem is recorded and never stops research."""
        try:
            with self.lock:
                companies = {c["company_key"]: c for c in db.list_companies(conn)}
                changed = self.sheet.reconcile(lambda rows: expected_cells(rows, companies))
            self.sheet_error = None
            log.info("sheet synced, %d cells changed", changed)
        except db.psycopg.Error:
            raise
        except Exception as exc:
            self.sheet_error = f"{type(exc).__name__}: {exc}"[:300]
            log.warning("sheet sync failed: %s", self.sheet_error)

    def ingest(self, conn, run_id) -> None:
        self.ingest_error = None
        try:
            rows = self.sheet.read_rows()
        except Exception as exc:  # jobs already in the database can still be processed
            self.ingest_error = f"{type(exc).__name__}: {exc}"[:300]
            log.warning("sheet could not be read: %s", self.ingest_error)
            return
        keys = []
        for row in rows:
            try:
                key, name, url = identify(row)
            except InvalidURL:
                continue  # expected_cells explains the problem in the Sheet
            if key not in keys:  # the first row wins, so duplicates cannot fight over the name
                keys.append(key)
                db.upsert_company(conn, key, name, url)
        missing = [c for c in db.companies_missing_from_sheet(conn) if c["company_key"] not in keys]
        try:
            if missing:
                self.sheet.append([(c["name"], c["website"]) for c in missing])
            db.mark_in_sheet(conn, keys + [c["company_key"] for c in missing])
        except db.psycopg.Error:
            raise
        except Exception as exc:  # still marked as pending, so it is tried again
            self.ingest_error = f"{type(exc).__name__}: {exc}"[:300]
        queued = db.queue_due_companies(conn, keys, run_id)
        self.counts["queued"] += queued
        log.info(
            "%d companies in sheet, %d added from the website, %d queued", len(keys), len(missing), queued
        )

    @contextmanager
    def keep_alive(self, run_id, job: dict):
        """Renews the lease while a slow job is still being worked on, for at most 20 minutes."""
        stop = threading.Event()

        def renew():
            for _ in range(20):
                if stop.wait(self.lease_renewal_seconds):
                    return
                try:
                    with self.connect() as conn:
                        db.heartbeat(conn, run_id)
                        if not db.renew_lease(conn, job):
                            return
                except db.psycopg.Error as exc:
                    log.warning("lease renewal failed: %s", type(exc).__name__)

        thread = threading.Thread(target=renew, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=5)

    def process(self, conn, job: dict) -> str:
        try:
            if db.llm_assessments_today(conn) >= config.DAILY_ASSESSMENT_LIMIT:
                db.defer_job(conn, job, "daily assessment limit reached")
                return "retry"
            steps = research(job["name"], job["website"], job["company_key"], self.collect, self.assess)
            db.save_signals(conn, job, next(steps))
            db.save_assessment(conn, job, next(steps))
            return "done"
        except db.LeaseLost:
            log.warning("%s was taken over by another worker; this result is discarded", job["company_key"])
            return "lost"
        except llm.LLMUnavailable as exc:
            db.defer_job(conn, job, f"AI providers busy: {exc}")
            return "retry"
        except Exception as exc:
            log.exception("job failed for %s", job["company_key"])
            return db.fail_job(conn, job, f"{type(exc).__name__}: {exc}")

    def _loop(self, run_id) -> None:
        with self.connect() as conn:
            while True:
                with self.lock:
                    if self.started >= config.MAX_COMPANIES_PER_RUN:
                        return
                    self.started += 1
                job = db.claim_job(conn, run_id)
                if job is None:
                    with self.lock:
                        self.started -= 1
                    return
                self.sync(conn)  # shows RESEARCHING
                with self.keep_alive(run_id, job):
                    outcome = self.process(conn, job)
                log.info("%s: %s", job["company_key"], outcome)
                with self.lock:
                    self.counts[outcome] = self.counts.get(outcome, 0) + 1
                db.heartbeat(conn, run_id)
                self.sync(conn)

    def run(self, run_id: str | None = None, trigger: str = "schedule") -> int:
        with self.connect() as conn:
            db.init(conn)
            run = db.start_run(conn, run_id, trigger)
            if run is None:
                log.info("another run is active; nothing to do")
                return 0
            try:
                for _ in range(3):  # companies submitted while we were working are picked up before leaving
                    self.ingest(conn, run["id"])
                    self.sync(conn)
                    with ThreadPoolExecutor(config.WORKER_THREADS) as pool:
                        for f in [pool.submit(self._loop, run["id"]) for _ in range(config.WORKER_THREADS)]:
                            f.result()
                    unfinished = (
                        db.due_jobs(conn) or db.companies_missing_from_sheet(conn) or self.ingest_error
                    )
                    if not unfinished or self.started >= config.MAX_COMPANIES_PER_RUN:
                        break
                if self.sheet_error:
                    self.sync(conn)
            except Exception as exc:
                log.exception("run failed")
                error = f"{type(exc).__name__}: {exc}"[:300]
                db.finish_run(conn, run["id"], "failed", self.counts, error, self.sheet_problem)
                return 1
            db.finish_run(conn, run["id"], "done", self.counts, None, self.sheet_problem)
            log.info("run finished: %s", self.counts)
            return 1 if self.sheet_problem else 0  # a red run in GitHub, so the problem is noticed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-id", default="")
    parser.add_argument("--trigger", default="schedule", choices=["schedule", "manual"])
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return Pipeline(Sheet()).run(args.run_id or None, args.trigger)


if __name__ == "__main__":
    sys.exit(main())
