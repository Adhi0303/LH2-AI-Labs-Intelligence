import os

import pytest
from conftest import make_judgment, make_signals
from fastapi.testclient import TestClient
from test_pipeline import FakeGoogle, pipeline

from app import db, web


@pytest.fixture
def client(conn, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    monkeypatch.setattr(web, "_ready", True)
    client = TestClient(web.app)
    client.dispatched = []
    monkeypatch.setattr(web, "dispatch_workflow", client.dispatched.append)
    return client


def test_trigger_starts_one_run_however_often_it_is_pressed(client):
    first, second = client.post("/api/runs"), client.post("/api/runs")
    assert first.status_code == 202 and second.json()["already_active"]
    assert client.dispatched == [first.json()["id"]] and second.json()["id"] == first.json()["id"]


def test_worker_completes_the_requested_run(client):
    run_id = client.post("/api/runs").json()["id"]
    pipeline(FakeGoogle(["Acme", "acme.com"])).run(run_id, "manual")
    body = client.get(f"/api/runs/{run_id}").json()
    assert (body["status"], body["trigger"], body["jobs"][0]["status"]) == ("done", "manual", "done")
    assert client.post("/api/runs").status_code == 429  # cooldown


def test_failed_dispatch_is_reported_and_does_not_block(client, monkeypatch, conn):
    def fail(run_id):
        raise RuntimeError("GitHub returned HTTP 401")

    monkeypatch.setattr(web, "dispatch_workflow", fail)
    assert client.post("/api/runs").status_code == 502
    assert db.active_run(conn) is None and "401" in db.latest_run(conn)["error"]


def test_run_that_never_starts_expires(client, conn):
    client.post("/api/runs")
    conn.execute("UPDATE runs SET requested_at = now() - interval '20 minutes'")
    assert client.post("/api/runs").json()["already_active"] is False


def test_results_can_be_queried_and_filtered(client):
    pipeline(FakeGoogle(["Acme", "acme.com"])).run()
    company = client.get("/api/companies", params={"verdict": "STRONG"}).json()[0]
    assert client.get("/api/companies", params={"verdict": "LOW"}).json() == []
    detail = client.get(f"/api/companies/{company['id']}").json()
    assert detail["assessment"]["claims"][0]["url"] and len(detail["signals"]) == 4


def test_pages_escape_untrusted_text(client):
    evil = make_judgment(data_asset="<script>alert(1)</script>")
    signals = make_signals()
    signals[0].url = "javascript:alert(1)"
    google = FakeGoogle(["<img src=x onerror=alert(1)>", "acme.com"])
    pipeline(google, lambda *a: signals, lambda *a: (evil, "m")).run()
    company = client.get("/api/companies").json()[0]
    for path in ("/", f"/companies/{company['id']}"):
        page = client.get(path)
        assert page.status_code == 200
        assert (
            "<script>alert" not in page.text
            and "<img src=x" not in page.text
            and 'href="javascript' not in page.text
        )


def test_empty_page_and_missing_records(client):
    assert "No companies here yet" in client.get("/").text
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/api/companies/{missing}").status_code == 404
    assert client.get(f"/api/runs/{missing}").status_code == 404
    assert client.get("/healthz").json() == {"status": "ok"}


def test_database_outage_gives_a_clear_error(client, monkeypatch):
    def broken():
        raise db.psycopg.OperationalError("down")

    monkeypatch.setattr(db, "connect", broken)
    assert client.get("/healthz").status_code == 503


@pytest.fixture
def resolvable(monkeypatch):
    monkeypatch.setattr(web, "is_public_host", lambda host: host != "typo.com")


def add(client, company="Acme", website="acme.com"):
    return client.post("/api/companies", json={"company": company, "website": website})


def test_company_can_be_checked_from_the_website(client, conn, resolvable):
    body = add(client).json()
    assert (body["outcome"], body["worker_started"], len(client.dispatched)) == ("queued", True, 1)
    assert client.get(f"/api/companies/{body['id']}").json()["status"] == "pending"
    google = FakeGoogle()
    pipeline(google).run(client.dispatched[0], "manual")
    done = client.get(f"/api/companies/{body['id']}").json()
    assert (done["status"], done["verdict"], done["saved"]) == ("done", "STRONG", False)
    assert google.rows() == [] and client.get("/api/companies").json() == []
    assert "data-save=" in client.get(f"/companies/{body['id']}").text
    again = add(client, website="https://www.acme.com/about").json()
    assert (again["outcome"], again["id"], len(client.dispatched)) == ("existing", body["id"], 1)


@pytest.mark.parametrize(
    "company, website, expected",
    [("  ", "acme.com", "name"), ("Acme", "http://127.0.0.1/", "address"), ("Acme", "typo.com", "found"),
     ("Acme", "", "address"), ("Acme", "javascript:alert(1)", "address")],
)  # fmt: skip
def test_bad_submissions_are_explained_and_not_saved(client, conn, resolvable, company, website, expected):
    response = add(client, company, website)
    assert response.status_code == 422 and expected in response.json()["detail"]
    assert db.list_companies(conn) == [] and client.dispatched == []


def test_submission_is_kept_when_github_does_not_start(client, conn, resolvable, monkeypatch):
    def fail(run_id):
        raise RuntimeError("GitHub returned HTTP 500")

    monkeypatch.setattr(web, "dispatch_workflow", fail)
    response = add(client)
    assert response.status_code == 202 and response.json()["worker_started"] is False
    pipeline(FakeGoogle()).run()  # the next scheduled run
    assert client.get(f"/api/companies/{response.json()['id']}").json()["status"] == "done"


def test_repeated_submissions_cannot_start_endless_runs(client, conn, resolvable):
    add(client)
    conn.execute("UPDATE runs SET status = 'failed', finished_at = now()")  # run ended, company still waiting
    for _ in range(5):
        assert add(client).status_code == 202
    assert len(client.dispatched) == 1


def test_submission_joins_a_run_that_is_already_active(client, resolvable):
    client.post("/api/runs")
    assert add(client).json()["worker_started"] and len(client.dispatched) == 1


def test_submission_limit_is_reported(client, resolvable, monkeypatch):
    monkeypatch.setattr(web.config, "DAILY_SUBMISSION_LIMIT", 0)
    response = add(client)
    assert response.status_code == 429 and "Sheet" in response.json()["detail"]


def test_statistics_show_totals_and_no_settings(client):
    pipeline(FakeGoogle(["Acme", "acme.com"])).run()
    stats = client.get("/api/stats").json()
    assert (stats["companies"], stats["jobs_done"], stats["models"]) == (1, 1, {"fake-model": 1})
    assert stats["sheet"]["status"] == "in sync"
    assert not any(word in str(stats).lower() for word in ("postgres", "key", "token", "password"))


def test_pages_show_the_quote_behind_the_verdict_and_the_help(client):
    pipeline(FakeGoogle(["Acme", "acme.com"])).run()
    home = client.get("/").text
    assert "Check a company" in home and "How to use this" in home and "Company says it owns it" in home
    company = client.get("/api/companies").json()[0]
    page = client.get(f"/companies/{company['id']}").text
    assert "<mark>The Company owns all recordings it collects</mark>" in page
    assert client.get("/static/app.css").status_code == client.get("/static/app.js").status_code == 200


def test_saving_adds_the_company_to_the_list_and_sheet_once(client, conn, resolvable):
    company = add(client).json()["id"]
    google = FakeGoogle()
    pipeline(google).run(client.dispatched[0], "manual")
    for _ in range(3):
        assert client.post(f"/api/companies/{company}/save").json()["saved"] is True
    assert len(client.dispatched) == 2  # one worker for the search, one for the Sheet
    assert [c["id"] for c in client.get("/api/companies").json()] == [company]
    assert f'id="c-{company}"' in client.get("/").text
    assert "data-save=" not in client.get(f"/companies/{company}").text
    pipeline(google).run(client.dispatched[1], "manual")
    assert [r["Verdict"] for r in google.rows()] == ["STRONG"]
    assert client.post("/api/companies/00000000-0000-0000-0000-000000000000/save").status_code == 404


def test_saving_works_when_github_does_not_start(client, conn, resolvable, monkeypatch):
    company = add(client).json()["id"]
    conn.execute("UPDATE runs SET status = 'failed', finished_at = now()")

    def fail(run_id):
        raise RuntimeError("GitHub returned HTTP 500")

    monkeypatch.setattr(web, "dispatch_workflow", fail)
    assert client.post(f"/api/companies/{company}/save").status_code == 202
    assert len(client.get("/api/companies").json()) == 1
