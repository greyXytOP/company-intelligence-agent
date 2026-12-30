"""Checks the sheet on an interval while the application is awake."""

from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler

from app.database.models import utcnow
from app.pipeline.orchestrator import Pipeline

JOB = "sheet-check"


class SheetPoller:
    def __init__(self, pipeline: Pipeline):
        self._pipeline = pipeline
        self._scheduler = BackgroundScheduler(timezone="UTC")
        self.interval_minutes: int | None = None

    def set_interval(self, minutes: int | None, first_check: timedelta | None = None) -> None:
        """Check every so many minutes, or never when it is None. The first check waits one interval by default."""
        if minutes is not None:
            self._scheduler.add_job(
                self._pipeline.poll, "interval", minutes=minutes, id=JOB, replace_existing=True, max_instances=1,
                coalesce=True, next_run_time=utcnow() + (first_check or timedelta(minutes=minutes)))
        elif self._scheduler.get_job(JOB):
            self._scheduler.remove_job(JOB)
        self.interval_minutes = minutes

    def start(self) -> None:
        self._scheduler.start()

    def stop(self) -> None:
        self._scheduler.shutdown(wait=False)

    @property
    def next_check(self) -> datetime | None:
        job = self._scheduler.get_job(JOB)
        return job.next_run_time if job else None
