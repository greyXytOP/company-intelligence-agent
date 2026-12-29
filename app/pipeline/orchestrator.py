"""Runs the pipeline: read the sheet, research, analyse, save, write back."""

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy.exc import SQLAlchemyError

from app.ai.qualification import AIError, QualificationEngine, evidence_gap
from app.config import Settings
from app.database.models import AIVerdict, Company, utcnow
from app.database.repository import Repository
from app.integrations.google_sheets import OUTPUT_COLUMNS, GoogleSheet, SheetError, SheetRow
from app.research.browser_agent import BrowserAgent
from app.research.external_sources import research_external
from app.research.types import ResearchIssue, ResearchResult
from app.research.website_research import research_website
from app.utils.logger import get_logger
from app.utils.retry import with_retry
from app.utils.text import plain_style, truncate
from app.utils.urls import InvalidWebsite, host_of, is_public_host, normalize_website, site_key

log = get_logger(__name__)

PENDING, PROCESSING, COMPLETED, FAILED, REFRESH = "Pending", "Processing", "Completed", "Failed", "Refresh"
INVALID_PREFIX = "Invalid input: "
HEARTBEAT_SECONDS = 30
Progress = Callable[[str], None]


class ResearchFailed(Exception):
    """Nothing could be collected because of a failure, so another attempt makes sense."""


@dataclass(slots=True)
class WorkItem:
    row: SheetRow
    website: str = ""
    problem: str = ""
    force: bool = False


def research_company(name: str, website: str, settings: Settings, on_progress: Progress) -> ResearchResult:
    """Collect evidence with the browser first, then from external sources."""
    deadline = time.monotonic() + settings.company_budget_seconds

    def browse() -> ResearchResult:
        with BrowserAgent(settings.page_timeout_seconds) as browser:
            on_progress("Opening the website in a browser")
            return research_website(browser, website, max_pages=settings.max_pages_per_site,
                                    deadline=deadline, on_progress=on_progress)

    try:
        result = with_retry(browse, attempts=2, base_delay=2, retry_on=(Exception,), label="browser start")
    except Exception as exc:  # A browser failure must not lose the external research.
        log.exception("Browser research failed for %s", website)
        result = ResearchResult(issues=[ResearchIssue("BrowserFailed", f"{type(exc).__name__}: {exc}", website)])
    external = research_external(name, website, on_progress, contact=settings.contact_url)
    result.signals += external.signals
    result.issues += external.issues
    return result


class Pipeline:
    def __init__(self, settings: Settings, repo: Repository, sheet: GoogleSheet, engine: QualificationEngine,
                 researcher: Callable[..., ResearchResult] = research_company):
        self.settings, self.repo, self.sheet, self.engine = settings, repo, sheet, engine
        self.researcher = researcher
        self._lock = threading.Lock()

    # Starting a run

    def start(self, trigger: str) -> tuple[int, bool]:
        """Start a run in a background thread. Returns (run id, whether it is new)."""
        with self._lock:
            run_id, created = self.repo.start_run(trigger, self.settings.stale_run_minutes)
            if created:
                threading.Thread(target=self.execute, args=(run_id,), name=f"run-{run_id}", daemon=True).start()
        return run_id, created

    def poll(self) -> None:
        """Scheduled check. A run is only recorded when the sheet has work, so history stays readable."""
        try:
            if self.select_work(self.sheet.read_rows()):
                self.start("internal scheduler")
        except (SheetError, SQLAlchemyError) as exc:
            log.error("Scheduled check failed: %s", exc)
            self._log_error(type(exc).__name__, str(exc), context="scheduled check")

    # Choosing rows

    def select_work(self, rows: list[SheetRow]) -> list[WorkItem]:
        """Rows that need attention now. Completed rows are never touched."""
        work = []
        for row in rows:
            status = row.status.lower()
            if status == COMPLETED.lower():
                continue
            item = WorkItem(row, force=status == REFRESH.lower())
            try:
                if not row.name:
                    raise InvalidWebsite("Company name is missing")
                item.website = normalize_website(row.website)
            except InvalidWebsite as exc:
                item.problem = str(exc)
            if status == FAILED.lower() and not self._retry_due(row, item):
                continue
            work.append(item)
        return work

    def _retry_due(self, row: SheetRow, item: WorkItem) -> bool:
        if row.error.startswith(INVALID_PREFIX):
            return row.error != INVALID_PREFIX + item.problem  # The user edited the input.
        if item.problem:
            return True
        company = self.repo.find_company(site_key(item.website))
        if company is None:
            return True
        return company.next_retry_at is not None and company.next_retry_at <= utcnow()

    # Running

    def execute(self, run_id: int) -> None:
        """Run the pipeline while a heartbeat shows other instances that this run is alive."""
        done = threading.Event()

        def beat() -> None:
            while not done.wait(HEARTBEAT_SECONDS):
                try:
                    self.repo.update_run(run_id)
                except SQLAlchemyError as exc:
                    log.warning("Heartbeat failed: %s", exc)

        threading.Thread(target=beat, name=f"heartbeat-{run_id}", daemon=True).start()
        try:
            self._execute(run_id)
        finally:
            done.set()

    def _execute(self, run_id: int) -> None:
        counts = {"companies_processed": 0, "succeeded": 0, "failed": 0, "reused": 0}
        try:
            self.repo.update_run(run_id, stage="Reading Google Sheets")
            work = self.select_work(self.sheet.read_rows())
            batch = work[: self.settings.max_companies_per_run]
            self.repo.update_run(run_id, companies_found=len(work))
            for item in batch:
                outcome = self._process(item, run_id)
                counts["companies_processed"] += 1
                counts[outcome] += 1
                self.repo.update_run(run_id, **counts)
            status = "Completed with errors" if counts["failed"] else "Completed"
            self.repo.update_run(run_id, status=status, stage="Finished", ended_at=utcnow(), **counts)
        except Exception as exc:
            log.exception("Run %s failed", run_id)
            self._log_error(type(exc).__name__, str(exc), run_id=run_id, context="pipeline run",
                            retry_status="Next run")
            try:
                self.repo.update_run(run_id, status="Failed", stage="Stopped", ended_at=utcnow(),
                                     error=f"{type(exc).__name__}: {exc}"[:2000], **counts)
            except SQLAlchemyError:
                log.exception("Could not record the failure of run %s, it will be marked as stale", run_id)

    def _process(self, item: WorkItem, run_id: int) -> str:
        """Handle one row and return succeeded, reused or failed. Errors stay inside this row."""
        row, company = item.row, None
        label = row.name or row.website
        try:
            if item.problem:
                self._log_error("InvalidInput", item.problem, run_id=run_id, context=f"row {row.number}: {label}",
                                retry_status="Waiting for input")
                self.sheet.write(row, {"Status": FAILED, "Error Details": INVALID_PREFIX + item.problem})
                return "failed"

            company = self.repo.upsert_company(
                name=row.name, website=item.website, site_key=site_key(item.website),
                industry=row.industry, location=row.location)

            if company.status == PROCESSING and not self._resume_allowed(company, item, run_id):
                return "failed"

            verdict = None if item.force else self._recent_verdict(company)
            if verdict:
                self.sheet.write(row, self._cells(verdict))
                self.repo.update_company(company.id, sheet_synced=True)
                return "reused"

            self.sheet.write(row, {"Status": PROCESSING, "Error Details": ""})
            self.repo.update_company(company.id, status=PROCESSING)
            warning = self._research(company, run_id, force=item.force)

            self._stage(run_id, company, "AI analysis")
            signals = self.repo.latest_signals(company.id)
            verdict = self.repo.save_verdict(self.engine.qualify(company, signals, run_id))

            # The verdict is committed before the row can say Completed. If this write fails, the next
            # run finds the saved verdict and only repeats the write.
            self._stage(run_id, company, "Updating Google Sheets")
            self.sheet.write(row, self._cells(verdict, warning))
            self.repo.update_company(company.id, sheet_synced=True)
            return "succeeded"
        except Exception as exc:
            log.exception("Processing failed for %s", label)
            self._fail(item, company, run_id, exc)
            return "failed"

    def _resume_allowed(self, company: Company, item: WorkItem, run_id: int) -> bool:
        """An earlier run died on this company. Count that as an attempt so it cannot repeat forever."""
        again = self.repo.record_failure(company.id, self.settings.max_attempts, 0)
        self._log_error("Interrupted", "The application stopped while this company was being researched",
                        company_id=company.id, run_id=run_id, context=f"row {item.row.number}: {company.name}",
                        retry_status="Retrying now" if again else "No automatic retry")
        if not again:
            self.sheet.write(item.row, {"Status": FAILED, "Error Details":
                                        "Research was interrupted repeatedly. Set Status to Pending to try again."})
        return again

    def _recent_verdict(self, company: Company) -> AIVerdict | None:
        """A saved verdict that is still fresh. Used for duplicates and for repeating a failed write."""
        fresh = utcnow() - timedelta(days=self.settings.research_ttl_days)
        if not company.last_researched_at or company.last_researched_at < fresh:
            return None
        return next(iter(self.repo.verdicts(company.id, limit=1)), None)

    def _research(self, company: Company, run_id: int, *, force: bool) -> str:
        """Collect and save evidence. Returns a note for the user when the website was not readable."""
        if company.attempts and not force and self.repo.latest_signals(company.id, max_age_days=1):
            log.info("Reusing evidence saved by the previous attempt for %s", company.name)
            return ""
        if not is_public_host(host_of(company.website)):
            raise ResearchFailed(f"The domain {host_of(company.website)} does not resolve to a public website")

        result = self.researcher(company.name, company.website, self.settings,
                                 lambda text: self._stage(run_id, company, text))
        for issue in result.issues:
            self._log_error(issue.error_type, issue.message, company_id=company.id, run_id=run_id,
                            context=issue.context)
        # An unreachable website may be back soon, so external sources alone are only accepted on the last
        # attempt, and only when they describe the company. News alone may be about someone else.
        last_attempt = company.attempts + 1 >= self.settings.max_attempts
        unreachable = not result.website_reached and not result.website_blocked
        if unreachable and (not last_attempt or evidence_gap(result.signals)):
            raise ResearchFailed(result.issues[0].message if result.issues else "No source could be reached")
        self.repo.save_signals(company.id, run_id, result.signals)
        if result.website_reached:
            return ""
        return "Website could not be read, result uses external sources only: " + result.issues[0].message

    def _fail(self, item: WorkItem, company: Company | None, run_id: int, exc: Exception) -> None:
        """Record the failure everywhere it can be recorded. Each step may fail without stopping the run."""
        message = str(exc) if isinstance(exc, (ResearchFailed, AIError, SheetError)) else type(exc).__name__
        again = False
        saved = False
        if company:
            try:
                current = self.repo.get_company(company.id)
                saved = current is not None and current.status == COMPLETED
                if not saved:
                    again = self.repo.record_failure(company.id, self.settings.max_attempts,
                                                     self.settings.retry_delay_minutes)
            except SQLAlchemyError:
                log.exception("Could not update the company status")
        retry = "Sheet update pending" if saved else "Scheduled" if again else "No automatic retry"
        self._log_error(type(exc).__name__, str(exc), company_id=company.id if company else None, run_id=run_id,
                        context=f"row {item.row.number}: {item.row.name}", retry_status=retry)
        note = ("Results are saved and will be written on the next run." if saved else
                "Will retry automatically." if again else "Set Status to Pending to try again.")
        try:
            # A row whose results are saved goes back to Pending so that the next run writes them.
            self.sheet.write(item.row, {"Status": PENDING if saved else FAILED,
                                        "Error Details": truncate(plain_style(f"{message}. {note}"), 600)})
        except SheetError as sheet_exc:
            log.error("Could not write the failure to the sheet: %s", sheet_exc)

    # Helpers

    def _stage(self, run_id: int, company: Company, text: str) -> None:
        log.info("%s: %s", company.name, text)
        self.repo.update_run(run_id, stage=truncate(f"{company.name}: {text}", 290))

    def _log_error(self, error_type: str, message: str, **values) -> None:
        try:
            self.repo.log_error(error_type=error_type, message=message, **values)
        except SQLAlchemyError:
            log.exception("Could not store an error log entry (%s: %s)", error_type, message)

    @staticmethod
    def _cells(verdict: AIVerdict, warning: str = "") -> dict[str, str]:
        details = verdict.details

        def offer(name: str) -> str:
            fit = details.get(name)
            return f"{fit['score']}/100: {fit['explanation']}" if fit else "Not scored"

        def bullets(items: list[str]) -> str:
            return "\n".join(f"{i}. {text}" for i, text in enumerate(items, start=1))

        findings = [f["claim"] for f in details["key_findings"]]
        urls = list(dict.fromkeys(e["source"] for e in verdict.supporting_evidence))
        gaps = details["missing_information"] + [f"Conflict: {c}" for c in details["conflicting_information"]]
        cells = {
            "Status": COMPLETED,
            "Qualification": verdict.qualification,
            "Confidence": f"{verdict.confidence_score}%",
            "Key Finding": findings[0] if findings else "Limited supporting evidence",
            "Company Overview": details["company_overview"],
            "Detected Industry": details["industry"],
            "AI Automation Fit": offer("ai_automation_fit"),
            "B2B SaaS Fit": offer("b2b_saas_fit"),
            "Business Opportunities": bullets([o["claim"] for o in details["potential_opportunities"]]),
            "AI Reasoning": verdict.reasoning,
            "Missing Information": bullets(gaps),
            "Evidence URLs": "\n".join(urls[:12]),
            "Follow Up Question": verdict.follow_up_question,
            "Last Researched": verdict.analyzed_at.strftime("%Y-%m-%d %H:%M UTC"),
            "Error Details": truncate(plain_style(warning), 600),
        }
        assert cells.keys() == {"Status", *OUTPUT_COLUMNS}
        return cells
