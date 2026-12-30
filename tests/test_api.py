import threading
import time
from datetime import datetime, timedelta

import pytest
import uvicorn
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from app.ai.qualification import QualificationEngine
from app.database.models import utcnow
from app.main import create_app
from app.pipeline import orchestrator
from app.pipeline.orchestrator import Pipeline
from app.research.types import ResearchResult
from tests.conftest import FakeModel, FakeSheet, answer, signals

TOKEN = {"Authorization": "Bearer secret-token"}


@pytest.fixture
def app(db, settings, monkeypatch):
    monkeypatch.setattr(orchestrator, "is_public_host", lambda _host: True)
    sheet = FakeSheet(("Acme", "acme.com", "", "", "Pending"))

    def factory(config, repo):
        return Pipeline(config, repo, sheet, QualificationEngine(FakeModel(answer())),
                        lambda *_a: ResearchResult(signals=signals(), website_reached=True))

    url = db.engine.url.render_as_string(hide_password=False)
    return create_app(settings.model_copy(update={"database_url": url}), factory)


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def monitor(app):
    """The monitoring page in a real browser, served by a real server."""
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "The test server did not start"
            time.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page()
            page.set_default_timeout(10_000)
            page.goto(f"http://127.0.0.1:{port}/")
            yield page
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_health(client):
    body = client.get("/health").json()
    assert body["database"] == "connected"
    assert body["status"] == "degraded" and body["configured"] == {"google_sheets": False, "gemini": False}


def test_run_requires_the_token(client):
    assert client.post("/run").status_code == 401
    assert client.post("/run", headers={"X-Api-Key": "wrong"}).status_code == 401
    assert client.get("/status").json()["run_token_required"] is True


def test_run_and_read_results(client):
    assert client.get("/status").json()["latest_run"] is None
    started = client.post("/run", headers=TOKEN)
    assert started.status_code == 202 and started.json()["status"] == "started"
    run_id = started.json()["run_id"]
    for _ in range(100):
        run = client.get(f"/runs/{run_id}").json()
        if run["status"] != "Running":
            break
        time.sleep(0.1)
    assert run["status"] == "Completed" and run["errors"] == []
    assert client.get("/runs").json()[0]["trigger"] == "manual"

    listed = client.get("/companies", params={"qualification": "high"}).json()
    assert [c["name"] for c in listed] == ["Acme"]
    assert client.get("/companies", params={"qualification": "Low"}).json() == []
    detail = client.get(f"/companies/{listed[0]['id']}").json()
    assert detail["verdict"]["qualification"] == "High"
    assert detail["research_signals"][0]["source"] == "https://acme.com/about"


def test_unknown_ids(client):
    assert client.get("/companies/999").status_code == 404
    assert client.get("/runs/999").status_code == 404
    assert client.get("/companies", params={"limit": 0}).status_code == 422


def test_monitor_page(client):
    assert "Company Intelligence Agent" in client.get("/").text


def test_monitor_page_starts_a_run(monitor):
    monitor.get_by_label("Run token").fill("secret-token")
    monitor.get_by_role("button", name="Run now").click()
    expect(monitor.locator("#run-result")).to_have_text("Run 1 started.")
    expect(monitor.locator("#runs")).to_contain_text("manual")
    expect(monitor.locator("#companies")).to_contain_text("Acme", timeout=15_000)


def test_monitor_page_rejects_a_wrong_token(monitor):
    monitor.get_by_label("Run token").fill("wrong")
    monitor.get_by_role("button", name="Run now").click()
    expect(monitor.locator("#run-result")).to_have_text("Could not start a run: A valid token is required")
    expect(monitor.get_by_role("button", name="Run now")).to_be_enabled()
    expect(monitor.locator("#runs")).to_contain_text("Nothing yet")


def test_monitor_page_reports_a_run_that_is_already_active(app, monitor):
    run_id, _ = app.state.repo.start_run("github scheduler", 15)
    monitor.get_by_label("Run token").fill("secret-token")
    monitor.get_by_role("button", name="Run now").click()
    expect(monitor.locator("#run-result")).to_have_text(f"Run {run_id} is already active.")


def test_monitor_page_needs_no_token_when_only_this_computer_can_connect(app, monitor):
    app.state.settings.host = "127.0.0.1"
    monitor.reload()
    expect(monitor.get_by_label("Run token")).to_be_hidden()
    monitor.get_by_role("button", name="Run now").click()
    expect(monitor.locator("#run-result")).to_have_text("Run 1 started.")
    expect(monitor.locator("#companies")).to_contain_text("Completed", timeout=15_000)


def test_schedule_can_be_changed(client):
    assert client.put("/schedule", json={"interval_minutes": 10}).status_code == 401
    assert client.put("/schedule", json={"interval_minutes": 0}, headers=TOKEN).status_code == 422
    assert client.get("/status").json()["sheet_check_minutes"] is None

    assert client.put("/schedule", json={"interval_minutes": 10}, headers=TOKEN).status_code == 200
    status = client.get("/status").json()
    assert status["sheet_check_minutes"] == 10
    wait = datetime.fromisoformat(status["next_sheet_check"]) - utcnow()
    assert timedelta(minutes=9) < wait <= timedelta(minutes=10)

    assert client.put("/schedule", json={"interval_minutes": None}, headers=TOKEN).status_code == 200
    status = client.get("/status").json()
    assert status["sheet_check_minutes"] is None and status["next_sheet_check"] is None


@pytest.mark.parametrize("minutes", [25, None])
def test_schedule_survives_a_restart(app, minutes):
    with TestClient(app) as client:
        app.state.settings.scheduler_enabled = True
        client.put("/schedule", json={"interval_minutes": minutes}, headers=TOKEN)
    with TestClient(app) as client:
        assert client.get("/status").json()["sheet_check_minutes"] == minutes


def test_a_copy_without_the_scheduler_never_saves_a_schedule(app):
    with TestClient(app) as client:
        client.put("/schedule", json={"interval_minutes": 25}, headers=TOKEN)
    app.state.settings.scheduler_enabled = True
    with TestClient(app) as client:
        assert client.get("/status").json()["sheet_check_minutes"] == 3


def test_monitor_page_changes_the_schedule(monitor):
    now = monitor.locator("#schedule-now")
    expect(now).to_contain_text("Automatic checks are off.")
    monitor.get_by_label("Run token").fill("secret-token")
    monitor.get_by_label("Check the sheet every").fill("15")
    monitor.get_by_role("button", name="Save schedule").click()
    expect(monitor.locator("#schedule-result")).to_have_text("Saved.")
    expect(now).to_contain_text("The sheet is checked every 15 minutes.")
    monitor.get_by_role("button", name="Turn off").click()
    expect(now).to_contain_text("Automatic checks are off.")
