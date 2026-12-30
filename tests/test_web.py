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
