"""Plans and performs the visit to a company's own website."""

import re
import time
from urllib.parse import urldefrag, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx

from app.research.browser_agent import USER_AGENT_TOKEN, BlockedByWebsite, BrowserAgent, BrowserError
from app.research.data_extractor import detect_technologies, extract_page_signals
from app.research.types import PageCapture, ResearchIssue, ResearchResult, Signal
from app.utils.logger import get_logger
from app.utils.urls import host_of, is_public_host, registered_domain

log = get_logger(__name__)

# Page kinds in the order they are worth visiting, with the words that identify a link to them.
PAGE_KINDS = {
    "about": r"about([ -]?us)?|company|who[ -]we[ -]are|our[ -]story",
    "careers": r"careers?|jobs?|join[ -]?us|work[ -]with[ -]us|open[ -](roles|positions)",
    "products": r"products?|services?|platform|features|what[ -]we[ -]do",
    "solutions": r"solutions?|industries|use[ -]cases?",
    "news": r"news(room)?|press([ -]releases?)?|media[ -]cent(er|re)|announcements?",
    "customers": r"customers?|case[ -]stud(y|ies)|success[ -]stories",
    "contact": r"contact([ -]us)?|locations?|offices",
    "blog": r"blog|insights|resources",
    "pricing": r"pricing|plans",
}
_PATTERNS = {kind: re.compile(rf"(?:^|[/\s-])(?:{words})(?:$|[/\s.?-])", re.I) for kind, words in PAGE_KINDS.items()}
_JOB_BOARDS = {"greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "myworkdayjobs.com",
               "smartrecruiters.com", "bamboohr.com", "teamtailor.com", "recruitee.com"}
_SKIP = re.compile(r"\.(pdf|zip|jpe?g|png|docx?|xlsx?|mp4)$|"
                   r"/(login|signin|signup|register|cart|legal|privacy|terms|cookies?|conditions)\b", re.I)


def choose_pages(home: PageCapture, limit: int) -> list[tuple[str, str]]:
    """Pick the best link for each page kind. Short paths win because they are usually the hub page."""
    domain = registered_domain(home.url)
    best: dict[str, tuple[int, str]] = {}
    for href, label in home.links:
        url = urldefrag(href).url
        if not url.startswith(("http://", "https://")) or _SKIP.search(urlsplit(url).path):
            continue
        link_domain = registered_domain(url)
        on_job_board = link_domain in _JOB_BOARDS
        if link_domain != domain and not on_job_board:
            continue
        path = urlsplit(url).path.rstrip("/").lower()
        host_label = host_of(url).split(".")[0]
        for kind, pattern in _PATTERNS.items():
            if on_job_board and kind != "careers":
                continue
            in_path = pattern.search(path) or pattern.search(host_label)
            in_label = len(label) <= 40 and pattern.search(label)
            if not (in_path or in_label or on_job_board):
                continue
            score = len(path) + 25 * path.count("/") + (0 if in_path else 20) + (0 if in_label else 20)
            if kind not in best or score < best[kind][0]:
                best[kind] = (score, url)
    chosen, used = [], {home.url.rstrip("/")}
    for kind in PAGE_KINDS:
        if kind in best and best[kind][1].rstrip("/") not in used:
            used.add(best[kind][1].rstrip("/"))
            chosen.append((kind, best[kind][1]))
    return chosen[:limit]


def load_robots(url: str) -> RobotFileParser | None:
    """robots.txt rules for the site, or None when the site publishes none."""
    parts = urlsplit(url)
    try:
        response = httpx.get(f"{parts.scheme}://{parts.netloc}/robots.txt", timeout=10,
                             headers={"User-Agent": f"{USER_AGENT_TOKEN}/1.0"})
    except httpx.HTTPError:
        return None
    if response.status_code != 200 or "<html" in response.text[:500].lower():
        return None
    parser = RobotFileParser()
    parser.parse(response.text[:200_000].splitlines())
    return parser


def _alternate(url: str) -> str:
    parts = urlsplit(url)
    host = parts.netloc[4:] if parts.netloc.startswith("www.") else "www." + parts.netloc
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def _open_home(browser: BrowserAgent, url: str) -> PageCapture:
    try:
        return browser.visit(url, "home")
    except BlockedByWebsite:
        raise
    except BrowserError as exc:
        other = _alternate(url)
        if not is_public_host(host_of(other)):
            raise
        log.info("Could not open %s (%s), trying %s", url, exc, other)
        try:
            return browser.visit(other, "home")
        except BlockedByWebsite:
            raise
        except BrowserError:
            raise exc from None


def research_website(browser: BrowserAgent, url: str, *, max_pages: int, deadline: float,
                     on_progress=lambda _text: None) -> ResearchResult:
    """Visit the homepage and the most useful pages behind it."""
    result = ResearchResult()
    robots = load_robots(url)

    def allowed(target: str) -> bool:
        if robots is None or registered_domain(target) != registered_domain(url):
            return True
        return robots.can_fetch(USER_AGENT_TOKEN, target)

    if not allowed(url):
        result.website_blocked = True
        result.issues.append(ResearchIssue("RobotsDisallowed", "robots.txt does not allow automated visits", url))
        return result
    try:
        home = _open_home(browser, url)
    except BlockedByWebsite as exc:
        result.website_blocked = True
        result.issues.append(ResearchIssue("WebsiteBlocked", str(exc), url))
        return result
    except BrowserError as exc:
        result.issues.append(ResearchIssue("WebsiteUnavailable", str(exc), url))
        return result

    result.website_reached = True
    pages = [home]
    for kind, target in choose_pages(home, max_pages - 1):
        if time.monotonic() > deadline:
            result.issues.append(ResearchIssue("TimeBudget", "Time budget reached, remaining pages skipped", target))
            break
        if not allowed(target):
            log.info("robots.txt disallows %s, skipped", target)
            continue
        on_progress(f"Browsing the {kind} page")
        try:
            pages.append(browser.visit(target, kind))
        except BrowserError as exc:
            result.issues.append(ResearchIssue(type(exc).__name__, str(exc), target))

    seen: set[tuple[str, str]] = set()
    for page in pages:
        for signal in extract_page_signals(page):
            if (signal.signal_type, signal.content) not in seen:
                seen.add((signal.signal_type, signal.content))
                result.signals.append(signal)
    technologies = detect_technologies(pages)
    if technologies:
        result.signals.append(Signal(
            signal_type="technology", source_type="technology_detection", source_url=home.url,
            source_name="Technology fingerprints on the website",
            content="Detected in page code, loaded resources and headers: " + ", ".join(technologies)))
    return result
