"""Application entry point: python -m app.main"""

from contextlib import asynccontextmanager
from datetime import timedelta

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from app.ai.qualification import GeminiClient, QualificationEngine
from app.api import health, routes
from app.config import Settings, get_settings
from app.database.connection import Database
from app.database.repository import Repository
from app.integrations.google_sheets import GoogleSheet
from app.pipeline.orchestrator import Pipeline
from app.pipeline.scheduler import SheetPoller
from app.utils.logger import configure_logging, get_logger
from app.utils.retry import with_retry

log = get_logger(__name__)


def build_pipeline(settings: Settings, repo: Repository) -> Pipeline:
    sheet = GoogleSheet(settings.google_service_account_json, settings.google_sheet_id, settings.google_sheet_tab)
    client = GeminiClient(settings.gemini_api_key, settings.model_list, timeout=settings.ai_timeout_seconds,
                          attempts=settings.ai_attempts_per_model)
    return Pipeline(settings, repo, sheet, QualificationEngine(client))


def create_app(settings: Settings | None = None, pipeline_factory=build_pipeline) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = Database(settings.database_url)
        with_retry(db.create_tables, attempts=5, retry_on=(SQLAlchemyError,), label="database setup")
        app.state.settings, app.state.db, app.state.repo = settings, db, Repository(db)
        app.state.pipeline = pipeline_factory(settings, app.state.repo)
        app.state.poller = SheetPoller(app.state.pipeline)
        app.state.poller.start()
        if settings.scheduler_enabled:
            saved = app.state.repo.get_setting("schedule") or {"interval_minutes": settings.scheduler_interval_minutes}
            app.state.poller.set_interval(saved["interval_minutes"], first_check=timedelta(seconds=10))
        yield
        app.state.poller.stop()
        db.engine.dispose()

    app = FastAPI(title="Company Intelligence Agent", version="1.0.0", lifespan=lifespan,
                  description="Researches companies listed in Google Sheets and qualifies them with AI.")
    app.include_router(health.router)
    app.include_router(routes.router)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(_request: Request, exc: SQLAlchemyError) -> JSONResponse:
        log.error("Database error: %s", exc)
        return JSONResponse({"detail": "The database is unavailable, try again shortly"}, 503)

    return app


if __name__ == "__main__":
    config = get_settings()
    uvicorn.run(create_app(config), host=config.host, port=config.port, log_config=None)
