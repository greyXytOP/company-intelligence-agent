"""Data passed between the research modules."""

from dataclasses import asdict, dataclass, field
from datetime import datetime

from app.database.models import utcnow


@dataclass(slots=True)
class Signal:
    """One piece of evidence, always tied to the page it came from."""

    signal_type: str
    content: str
    source_url: str
    source_name: str
    source_type: str
    collected_via: str = "browser"
    collected_at: datetime = field(default_factory=utcnow)

    def as_record(self) -> dict:
        return asdict(self)


@dataclass(slots=True)
class PageCapture:
    """What the browser saw on one page."""

    url: str
    kind: str
    title: str
    text: str
    html: str
    links: list[tuple[str, str]]
    headers: dict[str, str]
    resource_hosts: list[str]


@dataclass(slots=True)
class ResearchIssue:
    """A non fatal problem met during research. The pipeline logs it and carries on."""

    error_type: str
    message: str
    context: str


@dataclass(slots=True)
class ResearchResult:
    signals: list[Signal] = field(default_factory=list)
    issues: list[ResearchIssue] = field(default_factory=list)
    website_reached: bool = False
    website_blocked: bool = False
