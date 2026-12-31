"""Public page and API. Reads results and starts runs; never does research itself."""

import logging
from uuid import UUID

import requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from app import config, db
from app.urls import InvalidURL, company_key, is_public_host, normalize_url

log = logging.getLogger("web")
app = FastAPI(title="LH2 Company Intelligence Agent", version="1.0")
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")
templates.env.globals["sheet_url"] = lambda: (
    f"https://docs.google.com/spreadsheets/d/{config.get('SHEET_ID')}/edit"
)
templates.env.globals["repo_url"] = f"https://github.com/{config.GITHUB_REPO}"
templates.env.tests["web_url"] = lambda value: str(value).startswith(("https://", "http://"))

VERDICTS = {
    "STRONG": "Strong",
    "POTENTIAL": "Potential",
    "LOW": "Low",
    "INSUFFICIENT EVIDENCE": "Not enough evidence",
}
DIMENSIONS = {
    "domain_alignment": "Match with LH2",
    "private_data": "Private data",
    "uniqueness_scale": "Uniqueness and scale",
    "timing": "Timing",
}


def license_answer(company: dict) -> str:
    """A short answer to the question that decides most verdicts: may they license the data?"""
    if (company.get("details") or {}).get("licensing_claim"):
        return "Terms appear to allow it"
    return {
        "COMPANY_OWNED": "Company says it owns it",
        "CUSTOMER_OWNED": "Customers own it",
        "MIXED": "Shared, no right to license found",
        "UNKNOWN": "Not stated",
    }.get(company.get("ownership"), "")


templates.env.globals.update(verdicts=VERDICTS, dimensions=DIMENSIONS, license_answer=license_answer)
templates.env.globals["submission_limit"] = config.DAILY_SUBMISSION_LIMIT

_ready = False


def connection():
    global _ready
    conn = db.connect()
    if not _ready:  # created on first use, so a sleeping database cannot stop the app from starting
        db.init(conn)
        _ready = True
    return conn


@app.exception_handler(db.psycopg.OperationalError)
def database_down(request: Request, exc: Exception):
    log.error("database unavailable: %s", type(exc).__name__)
    return JSONResponse({"detail": "The database is unavailable. Try again in a moment."}, status_code=503)


def dispatch_workflow(run_id: str) -> None:
    """Ask GitHub to start pipeline.yml. The worker needs more memory than the free web host has."""
    response = requests.post(
        f"https://api.github.com/repos/{config.GITHUB_REPO}/actions/workflows/pipeline.yml/dispatches",
        headers={
            "Authorization": f"Bearer {config.required('GITHUB_DISPATCH_TOKEN')}",
            "Accept": "application/vnd.github+json",
        },
        json={"ref": "main", "inputs": {"run_id": run_id}},
        timeout=20,
    )
    if response.status_code not in (200, 204):
        raise RuntimeError(f"GitHub returned HTTP {response.status_code}")


def summary(company: dict) -> dict:
    details = company.get("details") or {}
    return {
        "id": company["id"],
        "company": company["name"],
        "website": company["website"],
        "saved": company["saved"],
        "status": company["job_status"],
        "error": company["job_error"],
        "verdict": company["verdict"],
        "score": company["score"],
        "confidence": company["confidence"],
        "domain": company["domain"],
        "data_asset": company["data_asset"],
        "ownership": company["ownership"],
        "biggest_risk": details.get("biggest_risk"),
        "follow_up_question": details.get("follow_up_question"),
        "assessed_at": company["assessed_at"],
    }


@app.get("/healthz")
def health():
    with connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


def start_worker(conn, cooldown: bool = True) -> tuple[dict, str]:
    """Create a run and ask GitHub to start it. Raises RuntimeError if GitHub refuses."""
    run, outcome = db.request_run(conn, cooldown)
    if outcome == "created":
        try:
            dispatch_workflow(str(run["id"]))
        except Exception as exc:
            log.error("dispatch failed: %s", exc)
            db.finish_run(conn, run["id"], "failed", error=f"could not start the worker: {exc}"[:300])
            raise RuntimeError("GitHub did not start the worker") from exc
    return run, outcome


@app.post("/api/runs", status_code=202)
def start_run():
    """Start a run. If one is already active, returns that one instead."""
    with connection() as conn:
        try:
            run, outcome = start_worker(conn)
        except RuntimeError as exc:
            raise HTTPException(502, "GitHub did not start the worker. The schedule will still run.") from exc
        if outcome == "cooldown":
            raise HTTPException(
                429,
                "A run just finished. Please wait a minute before starting another.",
                {"Retry-After": str(config.RUN_COOLDOWN_SECONDS)},
            )
        return {"id": run["id"], "status": run["status"], "already_active": outcome == "active"}


class Submission(BaseModel):
    company: str = Field(max_length=120)
    website: str = Field(max_length=500)


@app.post("/api/companies", status_code=202)
def submit_company(submission: Submission):
    """Add a company from the website. The worker researches it. Save it to keep it."""
    name = " ".join(submission.company.split())
    if not name:
        raise HTTPException(422, "Enter the company's name.")
    try:
        url = normalize_url(submission.website)
    except InvalidURL as exc:
        raise HTTPException(422, f"Check the website address: {exc}.") from exc
    if not is_public_host(url.split("/")[2]):
        raise HTTPException(422, "That website could not be found. Check the address for typing mistakes.")
    with connection() as conn:
        company, outcome = db.submit_company(conn, company_key(url), name, url)
        if outcome == "limit":
            raise HTTPException(
                429, "Today's limit for new companies is used up. Add the company to the Sheet instead."
            )
        started = True
        if outcome != "existing":
            try:
                start_worker(conn, cooldown=outcome == "waiting")  # asking again cannot start endless runs
            except RuntimeError:
                started = False  # the job is stored, so the scheduled run will still pick it up
    return {"id": company["id"], "company": company["name"], "outcome": outcome, "worker_started": started}


@app.post("/api/companies/{company_id}/save", status_code=202)
def save_company(company_id: UUID):
    """Add a searched company to the list, and start a worker to add it to the Sheet."""
    with connection() as conn:
        if not db.get_company(conn, str(company_id)):
            raise HTTPException(404, "Company not found")
        if db.save_company(conn, str(company_id)):
            try:
                start_worker(conn, cooldown=False)
            except RuntimeError:
                pass  # it is saved, and the next scheduled run adds it to the Sheet
    return {"id": company_id, "saved": True}


@app.get("/api/stats")
def read_stats():
    """Totals, timings, models, sources and Sheet status."""
    with connection() as conn:
        return db.stats(conn)


@app.get("/api/runs/{run_id}")
def read_run(run_id: UUID):
    with connection() as conn:
        db.expire_stale_runs(conn)
        run = db.get_run(conn, str(run_id))
    if not run:
        raise HTTPException(404, "Run not found")
    return run


@app.get("/api/companies")
def read_companies(verdict: str | None = None, domain: str | None = None):
    with connection() as conn:
        return [summary(c) for c in db.list_companies(conn, verdict, domain, saved_only=True)]


@app.get("/api/companies/{company_id}")
def read_company(company_id: UUID):
    with connection() as conn:
        company = db.get_company(conn, str(company_id))
    if not company:
        raise HTTPException(404, "Company not found")
    signals = [{k: v for k, v in s.items() if k != "text"} for s in company["signals"]]
    return {
        **summary(company),
        "assessment": company["details"],
        "model": company["model"],
        "signals": signals,
    }


@app.get("/", response_class=HTMLResponse)
def home(request: Request, verdict: str | None = None):
    with connection() as conn:
        db.expire_stale_runs(conn)
        companies = db.list_companies(conn, saved_only=True)
        run, stats = db.latest_run(conn), db.stats(conn)
    totals = {v: sum(c["verdict"] == v for c in companies) for v in VERDICTS}
    context = {
        "companies": [c for c in companies if not verdict or c["verdict"] == verdict],
        "total": len(companies),
        "totals": totals,
        "run": run,
        "stats": stats,
        "selected": verdict,
    }
    return templates.TemplateResponse(request, "home.html", context)


@app.get("/companies/{company_id}", response_class=HTMLResponse)
def company_page(request: Request, company_id: UUID):
    with connection() as conn:
        company = db.get_company(conn, str(company_id))
    if not company:
        raise HTTPException(404, "Company not found")
    return templates.TemplateResponse(request, "company.html", {"c": company, "d": company["details"] or {}})
