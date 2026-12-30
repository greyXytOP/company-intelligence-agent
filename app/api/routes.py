"""Pipeline control and read access to the results."""

import secrets
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from app.database.models import AIVerdict, Company, ErrorLog, PipelineRun, ResearchSignal

router = APIRouter()
MONITOR_PAGE = Path(__file__).parent.parent / "web" / "monitor.html"
Limit = Annotated[int, Query(ge=1, le=200)]


class Schedule(BaseModel):
    interval_minutes: Annotated[int, Field(ge=1, le=1440)] | None  # None turns the checks off


def require_token(request: Request, authorization: Annotated[str, Header()] = "",
                  x_api_key: Annotated[str, Header()] = "") -> None:
    settings = request.app.state.settings
    if not settings.run_token_required:
        return
    expected = settings.run_api_token
    if not expected:
        raise HTTPException(503, "RUN_API_TOKEN is not configured, manual runs are disabled")
    supplied = authorization.removeprefix("Bearer ").strip() or x_api_key
    if not secrets.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(401, "A valid token is required")


def _run(run: PipelineRun) -> dict:
    return {"id": run.id, "trigger": run.trigger, "status": run.status, "stage": run.stage,
            "started_at": run.started_at, "ended_at": run.ended_at, "companies_found": run.companies_found,
            "companies_processed": run.companies_processed, "succeeded": run.succeeded,
            "failed": run.failed, "reused": run.reused, "error": run.error}


def _company(company: Company) -> dict:
    return {"id": company.id, "name": company.name, "website": company.website, "industry": company.industry,
            "location": company.location, "status": company.status, "sheet_synced": company.sheet_synced,
            "created_at": company.created_at, "last_researched_at": company.last_researched_at}


def _verdict(verdict: AIVerdict) -> dict:
    return {"id": verdict.id, "run_id": verdict.run_id, "qualification": verdict.qualification,
            "confidence_score": verdict.confidence_score, "fit_score": verdict.fit_score,
            "reasoning": verdict.reasoning, "follow_up_question": verdict.follow_up_question,
            "supporting_evidence": verdict.supporting_evidence, "details": verdict.details,
            "model": verdict.model, "analyzed_at": verdict.analyzed_at}


def _signal(signal: ResearchSignal) -> dict:
    return {"id": signal.id, "signal": signal.content, "signal_type": signal.signal_type,
            "source": signal.source_url, "source_name": signal.source_name, "source_type": signal.source_type,
            "collected_via": signal.collected_via, "collected_at": signal.collected_at}


def _error(error: ErrorLog) -> dict:
    return {"id": error.id, "company_id": error.company_id, "run_id": error.run_id,
            "error_type": error.error_type, "message": error.message, "context": error.context,
            "retry_status": error.retry_status, "created_at": error.created_at}


@router.get("/", include_in_schema=False)
def monitor() -> FileResponse:
    return FileResponse(MONITOR_PAGE)


@router.post("/run", status_code=202, dependencies=[Depends(require_token)], tags=["pipeline"])
def trigger_run(request: Request, source: Literal["manual", "github"] = "manual") -> JSONResponse:
    """Start a research run. When one is already active its id is returned instead."""
    trigger = "github scheduler" if source == "github" else "manual"
    run_id, created = request.app.state.pipeline.start(trigger)
    return JSONResponse({"run_id": run_id, "status": "started" if created else "already_running"}, 202)


@router.get("/status", tags=["pipeline"])
def status(request: Request) -> dict:
    """The latest run and the time of the next scheduled check."""
    runs = request.app.state.repo.list_runs(limit=1)
    poller = request.app.state.poller
    return {"running": bool(runs) and runs[0].status == "Running",
            "latest_run": _run(runs[0]) if runs else None,
            "next_sheet_check": poller.next_check,
            "sheet_check_minutes": poller.interval_minutes,
            "run_token_required": request.app.state.settings.run_token_required}


@router.put("/schedule", dependencies=[Depends(require_token)], tags=["pipeline"])
def change_schedule(request: Request, schedule: Schedule) -> Schedule:
    """Change how often the sheet is checked. It is kept after a restart, unless this copy has
    SCHEDULER_ENABLED=false. Such a copy must not change the schedule of a deployment on the same database."""
    state = request.app.state
    if state.settings.scheduler_enabled:
        state.repo.save_setting("schedule", schedule.model_dump())
    state.poller.set_interval(schedule.interval_minutes)
    return schedule


@router.get("/companies", tags=["results"])
def companies(request: Request, qualification: str | None = None, status: str | None = None,
              limit: Limit = 50, offset: Annotated[int, Query(ge=0)] = 0) -> list[dict]:
    rows = request.app.state.repo.list_companies(qualification=qualification, status=status,
                                                 limit=limit, offset=offset)
    return [_company(company) | {
        "qualification": verdict.qualification if verdict else None,
        "confidence_score": verdict.confidence_score if verdict else None,
        "fit_score": verdict.fit_score if verdict else None,
    } for company, verdict in rows]


@router.get("/companies/{company_id}", tags=["results"])
def company_detail(request: Request, company_id: int) -> dict:
    repo = request.app.state.repo
    company = repo.get_company(company_id)
    if company is None:
        raise HTTPException(404, "Company not found")
    verdicts = [_verdict(v) for v in repo.verdicts(company_id)]
    return _company(company) | {
        "verdict": verdicts[0] if verdicts else None,
        "previous_verdicts": verdicts[1:],
        "research_signals": [_signal(s) for s in repo.latest_signals(company_id)],
        "errors": [_error(e) for e in repo.list_errors(company_id=company_id, limit=20)],
    }


@router.get("/runs", tags=["pipeline"])
def runs(request: Request, limit: Limit = 50) -> list[dict]:
    return [_run(run) for run in request.app.state.repo.list_runs(limit)]


@router.get("/runs/{run_id}", tags=["pipeline"])
def run_detail(request: Request, run_id: int) -> dict:
    run = request.app.state.repo.get_run(run_id)
    if run is None:
        raise HTTPException(404, "Run not found")
    return _run(run) | {"errors": [_error(e) for e in request.app.state.repo.list_errors(run_id=run_id)]}
