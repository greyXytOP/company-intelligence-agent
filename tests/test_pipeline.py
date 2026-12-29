from datetime import timedelta

from app.ai.qualification import AIError
from app.database.models import utcnow
from app.pipeline import orchestrator
from app.research.types import ResearchIssue, ResearchResult
from tests.conftest import FakeModel, FakeSheet, answer, signals

ACME = ("Acme", "acme.com", "Freight", "Pune", "Pending")


def test_full_flow(make_pipeline, repo):
    sheet = FakeSheet(ACME, ("Beta", "beta.com", "", "", ""), ("Done", "done.com", "", "", "Completed"))
    pipeline = make_pipeline(sheet)
    run = pipeline.run_now()
    assert (run.status, run.succeeded, run.failed) == ("Completed", 2, 0)
    assert sheet.status_history == {2: ["Processing", "Completed"], 3: ["Processing", "Completed"], 4: []}
    cells = sheet.cells[2]
    assert (cells["Qualification"], cells["Confidence"]) == ("High", "75%")
    assert "https://acme.com/about" in cells["Evidence URLs"]
    company = repo.find_company("acme.com")
    assert company.status == "Completed" and company.sheet_synced and company.last_researched_at
    assert len(repo.latest_signals(company.id)) == 3
    assert pipeline.select_work(sheet.read_rows()) == []


def test_invalid_input_is_marked_once_and_rechecked_after_an_edit(make_pipeline, repo):
    sheet = FakeSheet(("Acme", "", "", "", ""), ("", "beta.com", "", "", "Pending"),
                      ("Local", "http://127.0.0.1/", "", "", "Pending"))
    pipeline = make_pipeline(sheet)
    assert pipeline.run_now().failed == 3
    assert sheet.cells[2] == {"Status": "Failed", "Error Details": "Invalid input: Website is missing"}
    assert "name is missing" in sheet.cells[3]["Error Details"]
    assert pipeline.select_work(sheet.read_rows()) == []
    sheet.rows[0].website = "acme.com"
    assert pipeline.run_now().succeeded == 1
    assert repo.list_errors()[0].error_type == "InvalidInput"


def test_duplicates_reuse_the_saved_verdict(make_pipeline):
    sheet = FakeSheet(ACME, ("Acme again", "https://www.acme.com/home", "", "", "Pending"))
    pipeline = make_pipeline(sheet)
    run = pipeline.run_now()
    assert (run.succeeded, run.reused) == (1, 1)
    assert len(pipeline.research_calls) == 1
    assert sheet.cells[3]["Qualification"] == "High"


def test_refresh_forces_new_research_and_keeps_history(make_pipeline, repo):
    sheet = FakeSheet(ACME)
    pipeline = make_pipeline(sheet)
    pipeline.run_now()
    sheet.rows[0].status = "Refresh"
    pipeline.run_now()
    assert len(pipeline.research_calls) == 2
    assert len(repo.verdicts(repo.find_company("acme.com").id)) == 2


def test_one_failure_does_not_stop_the_run(make_pipeline, repo):
    def researcher(name, *_args):
        if name == "Acme":
            return ResearchResult(issues=[ResearchIssue("WebsiteUnavailable", "Timed out", "acme.com")])
        return ResearchResult(signals=signals(), website_reached=True)

    sheet = FakeSheet(ACME, ("Beta", "beta.com", "", "", "Pending"))
    pipeline = make_pipeline(sheet, researcher=researcher, max_attempts=2)
    run = pipeline.run_now()
    assert (run.status, run.succeeded, run.failed) == ("Completed with errors", 1, 1)
    assert "Will retry automatically" in sheet.cells[2]["Error Details"]
    assert pipeline.run_now().failed == 1
    assert "Set Status to Pending" in sheet.cells[2]["Error Details"]
    assert pipeline.select_work(sheet.read_rows()) == []
    assert repo.find_company("acme.com").attempts == 2


def test_blocked_website_uses_external_sources_with_a_note(make_pipeline):
    def researcher(*_args):
        return ResearchResult(signals=signals(), website_blocked=True,
                              issues=[ResearchIssue("WebsiteBlocked", "HTTP 403", "acme.com")])

    sheet = FakeSheet(ACME)
    assert make_pipeline(sheet, researcher=researcher).run_now().succeeded == 1
    assert "external sources only" in sheet.cells[2]["Error Details"]


def test_nothing_public_means_insufficient_evidence(make_pipeline):
    sheet = FakeSheet(ACME)
    pipeline = make_pipeline(sheet, researcher=lambda *_a: ResearchResult(website_reached=True))
    assert pipeline.run_now().succeeded == 1
    assert sheet.cells[2]["Qualification"] == "Insufficient Evidence"


def test_ai_failure_keeps_research_for_the_next_attempt(make_pipeline):
    sheet = FakeSheet(ACME)
    pipeline = make_pipeline(sheet, model=FakeModel(AIError("No model"), answer()))
    assert pipeline.run_now().failed == 1
    assert sheet.rows[0].status == "Failed"
    assert pipeline.run_now().succeeded == 1
    assert len(pipeline.research_calls) == 1


def test_never_completed_when_the_database_save_fails(make_pipeline, repo, monkeypatch):
    from sqlalchemy.exc import OperationalError

    def broken(_verdict):
        raise OperationalError("insert", {}, Exception("down"))

    monkeypatch.setattr(repo, "save_verdict", broken)
    sheet = FakeSheet(ACME)
    assert make_pipeline(sheet).run_now().failed == 1
    assert "Completed" not in sheet.status_history[2]


def test_failed_sheet_write_is_repeated_without_new_research(make_pipeline, repo):
    sheet = FakeSheet(ACME)
    sheet.fail_on = {"Completed"}
    pipeline = make_pipeline(sheet)
    assert pipeline.run_now().failed == 1
    assert sheet.rows[0].status == "Pending"
    assert not repo.find_company("acme.com").sheet_synced
    sheet.fail_on = None
    assert pipeline.run_now().reused == 1
    assert len(pipeline.research_calls) == 1 and sheet.rows[0].status == "Completed"
    assert repo.find_company("acme.com").sheet_synced


def test_rows_left_processing_by_a_crash_are_picked_up(make_pipeline):
    sheet = FakeSheet(("Acme", "acme.com", "", "", "Processing"))
    assert make_pipeline(sheet).run_now().succeeded == 1


def test_only_one_run_at_a_time_and_stale_runs_are_closed(repo):
    first, created = repo.start_run("test", 15)
    assert created
    assert repo.start_run("test", 15) == (first, False)
    from sqlalchemy import update

    from app.database.models import PipelineRun
    with repo.db.session() as s:
        s.execute(update(PipelineRun).values(heartbeat_at=utcnow() - timedelta(minutes=16)))
    second, created = repo.start_run("test", 15)
    assert created and second != first
    assert repo.get_run(first).status == "Interrupted"


def test_repeated_crashes_on_one_company_end_in_failure(make_pipeline, repo):
    sheet = FakeSheet(ACME)
    pipeline = make_pipeline(sheet, max_attempts=2)
    company = repo.upsert_company(name="Acme", website="https://acme.com/", site_key="acme.com",
                                  industry="", location="")
    repo.update_company(company.id, status="Processing", attempts=1)
    sheet.rows[0].status = "Processing"
    assert pipeline.run_now().failed == 1
    assert "interrupted repeatedly" in sheet.cells[2]["Error Details"]
    assert pipeline.research_calls == []
    assert pipeline.select_work(sheet.read_rows()) == []


def test_unreachable_website_with_only_news_is_retried(make_pipeline):
    def researcher(*_args):
        return ResearchResult(signals=signals()[2:], issues=[ResearchIssue("WebsiteUnavailable", "Timed out", "x")])

    sheet = FakeSheet(ACME)
    assert make_pipeline(sheet, researcher=researcher).run_now().failed == 1
    assert sheet.cells[2]["Error Details"] == "Timed out. Will retry automatically."


def test_external_sources_are_accepted_only_on_the_last_attempt(make_pipeline):
    def researcher(*_args):
        return ResearchResult(signals=signals(), issues=[ResearchIssue("WebsiteUnavailable", "Timed out", "x")])

    sheet = FakeSheet(ACME)
    pipeline = make_pipeline(sheet, researcher=researcher, max_attempts=2)
    assert pipeline.run_now().failed == 1
    assert pipeline.run_now().succeeded == 1
    assert "external sources only" in sheet.cells[2]["Error Details"]


def test_browser_start_is_retried(settings, monkeypatch):
    starts = []

    class Flaky:
        def __init__(self, _timeout):
            starts.append(1)

        def __enter__(self):
            if len(starts) == 1:
                raise RuntimeError("Connection closed while reading from the driver")

        def __exit__(self, *_exc):
            pass

    monkeypatch.setattr(orchestrator, "BrowserAgent", Flaky)
    monkeypatch.setattr(orchestrator, "research_website", lambda *_a, **_k: ResearchResult(website_reached=True))
    monkeypatch.setattr(orchestrator, "research_external", lambda *_a, **_k: ResearchResult())
    result = orchestrator.research_company("Acme", "https://acme.com/", settings, lambda _text: None)
    assert result.website_reached and len(starts) == 2


def test_run_limit(make_pipeline):
    sheet = FakeSheet(*[(f"C{i}", f"c{i}.com", "", "", "") for i in range(4)])
    run = make_pipeline(sheet, max_companies_per_run=2).run_now()
    assert (run.companies_found, run.companies_processed) == (4, 2)
