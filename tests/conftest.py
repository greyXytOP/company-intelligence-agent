import json
import os

import pytest
from sqlalchemy.exc import OperationalError

from app.ai.qualification import QualificationEngine
from app.config import Settings
from app.database.connection import Database
from app.database.models import Base
from app.database.repository import Repository
from app.integrations.google_sheets import OUTPUT_COLUMNS, SheetError, SheetRow
from app.pipeline import orchestrator
from app.pipeline.orchestrator import Pipeline
from app.research.types import ResearchResult, Signal
from app.utils.retry import with_retry


@pytest.fixture
def db(tmp_path):
    """SQLite by default. CI sets TEST_DATABASE_URL to run the same tests on PostgreSQL."""
    database = Database(os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{tmp_path / 'test.db'}")
    with_retry(database.ping, attempts=10, base_delay=1, max_delay=3, retry_on=(OperationalError,))
    Base.metadata.drop_all(database.engine)
    database.create_tables()
    yield database
    database.engine.dispose()


@pytest.fixture
def repo(db):
    return Repository(db)


@pytest.fixture
def settings():
    return Settings(_env_file=None, scheduler_enabled=False, run_api_token="secret-token", retry_delay_minutes=0)


def answer(**changes) -> str:
    """A valid AI answer. The scores add up to 76, which is High."""
    data = {
        "company_overview": "Acme moves freight for retailers.",
        "industry": "Logistics",
        "criteria": [
            {"criterion": "business_relevance", "score": 5, "explanation": "x"},
            {"criterion": "company_size", "score": 4, "explanation": "x"},
            {"criterion": "growth_signals", "score": 3, "explanation": "x"},
            {"criterion": "technology_adoption", "score": 2, "explanation": "x"},
            {"criterion": "business_opportunities", "score": 4, "explanation": "x"},
        ],
        "ai_automation_fit": {"score": 80, "explanation": "Many manual steps"},
        "b2b_saas_fit": {"score": 70, "explanation": "Uses modern tools"},
        "key_findings": [{"claim": "Employs 1,200 people", "evidence_ids": ["S1"]}],
        "potential_opportunities": [{"claim": "Support automation", "evidence_ids": ["S2"]}],
        "missing_information": ["Revenue"],
        "conflicting_information": [],
        "qualification": "High",
        "confidence_score": 90,
        "reasoning": "Large logistics operation with support teams that are hiring.",
        "follow_up_question": "How are support tickets handled today?",
    }
    return json.dumps(data | changes)


class FakeModel:
    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def generate(self, system, prompt):
        self.prompts.append(prompt)
        reply = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(reply, Exception):
            raise reply
        return reply, "fake-model"


class FakeSheet:
    """In memory sheet with the same rules as the real one."""

    def __init__(self, *rows):
        self.rows = [SheetRow(i, *row) for i, row in enumerate(rows, start=2)]
        self.cells = {row.number: {} for row in self.rows}
        self.status_history = {row.number: [] for row in self.rows}
        self.fail_on = None

    def read_rows(self):
        return [SheetRow(r.number, r.name, r.website, r.industry, r.location, r.status, r.error) for r in self.rows]

    def write(self, row, values):
        assert values.keys() <= {"Status", *OUTPUT_COLUMNS}
        if self.fail_on and values.get("Status") in self.fail_on:
            raise SheetError("quota")
        target = next(r for r in self.rows if r.number == row.number)
        target.status = values.get("Status", target.status)
        target.error = values.get("Error Details", target.error)
        self.cells[row.number].update(values)
        if "Status" in values:
            self.status_history[row.number].append(values["Status"])


def signals() -> list[Signal]:
    return [
        Signal("company_overview", "Acme moves freight and employs 1,200 people. " * 12,
               "https://acme.com/about", "acme.com about page", "company_website"),
        Signal("hiring", "Hiring support agents", "https://acme.com/careers", "acme.com careers page",
               "careers_page"),
        Signal("news", "Acme opens a new hub", "https://news.example/1", "Example News", "news", "http"),
    ]


@pytest.fixture
def make_pipeline(settings, repo, monkeypatch):
    monkeypatch.setattr(orchestrator, "is_public_host", lambda _host: True)

    def build(sheet, model=None, researcher=None, **changes):
        calls = []

        def default(name, website, _settings, progress):
            calls.append(website)
            progress("Browsing")
            return ResearchResult(signals=signals(), website_reached=True)

        pipeline = Pipeline(settings.model_copy(update=changes), repo, sheet,
                            QualificationEngine(model or FakeModel(answer())), researcher or default)
        pipeline.research_calls = calls

        def run():
            run_id, created = repo.start_run("test", 15)
            assert created
            pipeline.execute(run_id)
            return repo.get_run(run_id)

        pipeline.run_now = run
        return pipeline

    return build
