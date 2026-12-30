"""All database reads and writes used by the pipeline and the API."""

from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import aliased

from app.database.connection import Database
from app.database.models import AIVerdict, AppSetting, Company, ErrorLog, PipelineRun, ResearchSignal, utcnow
from app.research.types import Signal


class Repository:
    def __init__(self, db: Database):
        self.db = db

    # Pipeline runs

    def start_run(self, trigger: str, stale_minutes: int) -> tuple[int, bool]:
        """Create a run and return (run id, True), or (id of the active run, False)."""
        with self.db.session() as s:
            if s.get_bind().dialect.name == "postgresql":
                # Serialises starts across instances, for example during a rolling deploy.
                s.execute(select(func.pg_advisory_xact_lock(824613)))
            cutoff = utcnow() - timedelta(minutes=stale_minutes)
            s.execute(
                update(PipelineRun)
                .where(PipelineRun.status == "Running", PipelineRun.heartbeat_at < cutoff)
                .values(status="Interrupted", ended_at=utcnow(), error="The process stopped before the run ended")
            )
            active = s.scalar(select(PipelineRun.id).where(PipelineRun.status == "Running"))
            if active:
                return active, False
            run = PipelineRun(trigger=trigger)
            s.add(run)
            s.flush()
            return run.id, True

    def update_run(self, run_id: int, **values) -> None:
        with self.db.session() as s:
            s.execute(update(PipelineRun).where(PipelineRun.id == run_id)
                      .values(heartbeat_at=utcnow(), **values))

    def list_runs(self, limit: int = 50) -> list[PipelineRun]:
        with self.db.session() as s:
            return list(s.scalars(select(PipelineRun).order_by(PipelineRun.id.desc()).limit(limit)))

    def get_run(self, run_id: int) -> PipelineRun | None:
        with self.db.session() as s:
            return s.get(PipelineRun, run_id)

    # Companies

    def upsert_company(self, *, name: str, website: str, site_key: str, industry: str, location: str) -> Company:
        with self.db.session() as s:
            company = s.scalar(select(Company).where(Company.site_key == site_key))
            if company is None:
                company = Company(name=name, website=website, site_key=site_key,
                                  industry=industry, location=location, status="Pending", attempts=0)
                s.add(company)
            else:
                company.name, company.website = name, website
                company.industry = industry or company.industry
                company.location = location or company.location
            s.flush()
            return company

    def find_company(self, site_key: str) -> Company | None:
        with self.db.session() as s:
            return s.scalar(select(Company).where(Company.site_key == site_key))

    def update_company(self, company_id: int, **values) -> None:
        with self.db.session() as s:
            s.execute(update(Company).where(Company.id == company_id).values(**values))

    def record_failure(self, company_id: int, max_attempts: int, delay_minutes: int) -> bool:
        """Mark the company failed. Returns True when another automatic attempt is planned."""
        with self.db.session() as s:
            company = s.get(Company, company_id)
            company.attempts += 1
            company.status = "Failed"
            again = company.attempts < max_attempts
            company.next_retry_at = (
                utcnow() + timedelta(minutes=delay_minutes * 2 ** (company.attempts - 1)) if again else None
            )
            return again

    def list_companies(self, *, qualification: str | None = None, status: str | None = None,
                       limit: int = 100, offset: int = 0) -> list[tuple[Company, AIVerdict | None]]:
        newest = select(func.max(AIVerdict.id).label("id")).group_by(AIVerdict.company_id).subquery()
        latest = select(AIVerdict).join(newest, AIVerdict.id == newest.c.id).subquery()
        verdict = aliased(AIVerdict, latest)
        query = select(Company, verdict).outerjoin(verdict, verdict.company_id == Company.id)
        if qualification:
            query = query.where(func.lower(verdict.qualification) == qualification.lower())
        if status:
            query = query.where(func.lower(Company.status) == status.lower())
        with self.db.session() as s:
            rows = s.execute(query.order_by(Company.id.desc()).limit(limit).offset(offset))
            return [(row[0], row[1]) for row in rows]

    def get_company(self, company_id: int) -> Company | None:
        with self.db.session() as s:
            return s.get(Company, company_id)

    # Research signals

    def save_signals(self, company_id: int, run_id: int, signals: list[Signal]) -> None:
        with self.db.session() as s:
            s.add_all(ResearchSignal(company_id=company_id, run_id=run_id, **signal.as_record())
                      for signal in signals)

    def latest_signals(self, company_id: int, max_age_days: int | None = None) -> list[ResearchSignal]:
        """Signals from the most recent research run of the company. Older runs stay as history."""
        with self.db.session() as s:
            newest = s.scalar(select(func.max(ResearchSignal.run_id))
                              .where(ResearchSignal.company_id == company_id))
            if newest is None:
                return []
            query = select(ResearchSignal).where(ResearchSignal.company_id == company_id,
                                                 ResearchSignal.run_id == newest)
            if max_age_days is not None:
                query = query.where(ResearchSignal.collected_at >= utcnow() - timedelta(days=max_age_days))
            return list(s.scalars(query.order_by(ResearchSignal.id)))

    # Verdicts

    def save_verdict(self, verdict: AIVerdict) -> AIVerdict:
        """Store the verdict and mark the company researched in the same transaction."""
        with self.db.session() as s:
            s.add(verdict)
            company = s.get(Company, verdict.company_id)
            company.status = "Completed"
            company.sheet_synced = False
            company.attempts = 0
            company.next_retry_at = None
            company.last_researched_at = utcnow()
            s.flush()
            return verdict

    def verdicts(self, company_id: int, limit: int = 20) -> list[AIVerdict]:
        with self.db.session() as s:
            return list(s.scalars(select(AIVerdict).where(AIVerdict.company_id == company_id)
                                  .order_by(AIVerdict.id.desc()).limit(limit)))

    # Settings

    def get_setting(self, key: str) -> dict | None:
        with self.db.session() as s:
            setting = s.get(AppSetting, key)
            return setting.value if setting else None

    def save_setting(self, key: str, value: dict) -> None:
        with self.db.session() as s:
            s.merge(AppSetting(key=key, value=value))

    # Errors

    def log_error(self, *, error_type: str, message: str, company_id: int | None = None,
                  run_id: int | None = None, context: str = "", retry_status: str = "Not retried") -> None:
        with self.db.session() as s:
            s.add(ErrorLog(company_id=company_id, run_id=run_id, error_type=error_type[:100],
                           message=message[:4000], context=context[:500], retry_status=retry_status))

    def list_errors(self, *, company_id: int | None = None, run_id: int | None = None,
                    limit: int = 50) -> list[ErrorLog]:
        query = select(ErrorLog)
        if company_id is not None:
            query = query.where(ErrorLog.company_id == company_id)
        if run_id is not None:
            query = query.where(ErrorLog.run_id == run_id)
        with self.db.session() as s:
            return list(s.scalars(query.order_by(ErrorLog.id.desc()).limit(limit)))

