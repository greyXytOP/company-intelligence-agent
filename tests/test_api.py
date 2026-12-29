import time

import pytest
from fastapi.testclient import TestClient

from app.ai.qualification import QualificationEngine
from app.main import create_app
from app.pipeline import orchestrator
from app.pipeline.orchestrator import Pipeline
from app.research.types import ResearchResult
from tests.conftest import FakeModel, FakeSheet, answer, signals

TOKEN = {"Authorization": "Bearer secret-token"}


@pytest.fixture
def client(db, settings, monkeypatch):
    monkeypatch.setattr(orchestrator, "is_public_host", lambda _host: True)
    sheet = FakeSheet(("Acme", "acme.com", "", "", "Pending"))

    def factory(config, repo):
        return Pipeline(config, repo, sheet, QualificationEngine(FakeModel(answer())),
                        lambda *_a: ResearchResult(signals=signals(), website_reached=True))

    url = db.engine.url.render_as_string(hide_password=False)
    with TestClient(create_app(settings.model_copy(update={"database_url": url}), factory)) as test_client:
        yield test_client


def test_health(client):
    body = client.get("/health").json()
    assert body["database"] == "connected"
    assert body["status"] == "degraded" and body["configured"] == {"google_sheets": False, "gemini": False}


def test_run_requires_the_token(client):
    assert client.post("/run").status_code == 401
    assert client.post("/run", headers={"X-Api-Key": "wrong"}).status_code == 401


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
