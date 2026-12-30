"""Public page and API. Reads results and starts runs; never does research itself."""

import logging
from uuid import UUID

import requests
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from app import config, db

log = logging.getLogger("web")
app = FastAPI(title="LH2 Company Intelligence Agent", version="1.0")
templates = Jinja2Templates(directory="app/templates")
templates.env.globals["sheet_url"] = lambda: (
    f"https://docs.google.com/spreadsheets/d/{config.get('SHEET_ID')}/edit"
)
templates.env.globals["repo_url"] = f"https://github.com/{config.GITHUB_REPO}"
templates.env.tests["web_url"] = lambda value: str(value).startswith(("https://", "http://"))

VERDICTS = ["STRONG", "POTENTIAL", "LOW", "INSUFFICIENT EVIDENCE"]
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


@app.post("/api/runs", status_code=202)
def start_run():
    """Start a run. If one is already active, returns that one instead."""
    with connection() as conn:
        run, outcome = db.request_run(conn)
        if outcome == "cooldown":
            raise HTTPException(
                429,
                "A run was just requested. Please wait a minute.",
                {"Retry-After": str(config.RUN_COOLDOWN_SECONDS)},
            )
        if outcome == "created":
            try:
                dispatch_workflow(str(run["id"]))
            except Exception as exc:
                log.error("dispatch failed: %s", exc)
                db.finish_run(conn, run["id"], "failed", error=f"could not start the worker: {exc}"[:300])
                raise HTTPException(
                    502, "GitHub did not start the worker. The schedule will still run."
                ) from exc
        return {"id": run["id"], "status": run["status"], "already_active": outcome == "active"}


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
        return [summary(c) for c in db.list_companies(conn, verdict, domain)]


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
        companies, run = db.list_companies(conn), db.latest_run(conn)
    totals = {v: sum(c["verdict"] == v for c in companies) for v in VERDICTS}
    shown = [c for c in companies if not verdict or c["verdict"] == verdict]
    return templates.TemplateResponse(
        request,
        "home.html",
        {"companies": shown, "total": len(companies), "totals": totals, "run": run, "selected": verdict},
    )


@app.get("/companies/{company_id}", response_class=HTMLResponse)
def company_page(request: Request, company_id: UUID):
    with connection() as conn:
        company = db.get_company(conn, str(company_id))
    if not company:
        raise HTTPException(404, "Company not found")
    return templates.TemplateResponse(request, "company.html", {"c": company, "d": company["details"] or {}})
