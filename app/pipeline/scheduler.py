"""Checks the sheet on an interval while the application is awake."""

from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler

from app.database.models import utcnow
from app.pipeline.orchestrator import Pipeline


class SheetPoller:
    def __init__(self, pipeline: Pipeline, interval_minutes: int):
        self._scheduler = BackgroundScheduler(timezone="UTC")
        self._job = self._scheduler.add_job(
            pipeline.poll, "interval", minutes=interval_minutes, max_instances=1, coalesce=True,
            next_run_time=utcnow() + timedelta(seconds=10))

    def start(self) -> None:
        self._scheduler.start()

    def stop(self) -> None:
        self._scheduler.shutdown(wait=False)

    @property
    def next_check(self) -> datetime | None:
        return self._job.next_run_time
