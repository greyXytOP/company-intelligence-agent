"""Health endpoint. It answers 200 while the process is alive and reports each dependency."""

import time

from fastapi import APIRouter, Request
from sqlalchemy.exc import SQLAlchemyError

router = APIRouter(tags=["health"])
_CACHE_SECONDS = 30


@router.get("/health")
def health(request: Request) -> dict:
    state = request.app.state
    checked_at, database_ok = getattr(state, "database_check", (float("-inf"), False))
    if time.monotonic() - checked_at > _CACHE_SECONDS:
        try:
            state.db.ping()
            database_ok = True
        except SQLAlchemyError:
            database_ok = False
        state.database_check = (time.monotonic(), database_ok)
    settings = state.settings
    configured = {
        "google_sheets": bool(settings.google_service_account_json and settings.google_sheet_id),
        "gemini": bool(settings.gemini_api_key),
    }
    healthy = database_ok and all(configured.values())
    return {"status": "ok" if healthy else "degraded",
            "database": "connected" if database_ok else "unavailable", "configured": configured}
