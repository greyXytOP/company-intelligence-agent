"""Research beyond the company's own website. Every source here is public and needs no key."""

import re
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from urllib.parse import quote
from xml.etree.ElementTree import ParseError

import httpx
from bs4 import BeautifulSoup

from app.research.browser_agent import USER_AGENT_TOKEN
from app.research.types import ResearchIssue, ResearchResult, Signal
from app.utils.logger import get_logger
from app.utils.retry import RetryableError, with_retry
from app.utils.text import one_line, truncate
from app.utils.urls import registered_domain, site_key

log = get_logger(__name__)

MAX_WAIT_SECONDS = 30
_WIKIMEDIA = {"wikidata.org", "wikipedia.org"}

_LEGAL = re.compile(r"[,.]?\s+(inc|llc|ltd|limited|corp|corporation|gmbh|plc|pvt|private|co|sa|ag|bv|nv)\.?$", re.I)
_MAIL_PROVIDERS = {"google.com": "Google Workspace", "googlemail.com": "Google Workspace",
                   "outlook.com": "Microsoft 365", "pphosted.com": "Proofpoint", "mimecast.com": "Mimecast",
                   "zoho.com": "Zoho Mail"}
_TXT_MARKERS = {"hubspot": "HubSpot", "atlassian-domain": "Atlassian", "docusign": "DocuSign",
                "salesforce": "Salesforce", "zendesk": "Zendesk", "stripe-verification": "Stripe",
                "slack-domain": "Slack", "notion": "Notion", "openai-domain": "OpenAI",
                "anthropic-domain": "Anthropic", "miro-verification": "Miro", "asana": "Asana",
                "dropbox-domain": "Dropbox", "zoom": "Zoom", "ms=": "Microsoft 365", "canva-site": "Canva",
                "onetrust": "OneTrust", "sendgrid": "SendGrid", "mailgun": "Mailgun", "intercom": "Intercom"}


def short_name(name: str) -> str:
    """Company name without its legal suffix."""
    previous = None
    while previous != name:
        previous, name = name, _LEGAL.sub("", name.strip())
    return name


def _get(client: httpx.Client, url: str, **params) -> httpx.Response:
    def call() -> httpx.Response:
        try:
            response = client.get(url, params=params or None)
        except httpx.TransportError as exc:
            raise RetryableError(f"{type(exc).__name__} for {url}") from exc
        if response.status_code == 429 or response.status_code >= 500:
            wait = response.headers.get("retry-after", "")
            seconds = int(wait) if wait.isdigit() else None
            if seconds and seconds > MAX_WAIT_SECONDS:
                response.raise_for_status()  # Asking again sooner than requested would be impolite.
            raise RetryableError(f"HTTP {response.status_code} from {url}", seconds)
        response.raise_for_status()
        if "too-busy" in response.text[:200]:
            raise RetryableError(f"{url} is too busy")
        return response

    return with_retry(call, attempts=3, base_delay=1.5, label="external source")


def news(client: httpx.Client, name: str, website: str) -> list[Signal]:
    """Recent coverage from the Google News RSS feed."""
    core = short_name(name)
    response = _get(client, "https://news.google.com/rss/search",
                    q=f'"{core}" when:1y', hl="en-US", gl="US", ceid="US:en")
    signals = []
    mention = re.compile(rf"(?<!\w){re.escape(core)}(?!\w)", re.I)
    for item in BeautifulSoup(response.content, "xml").find_all("item"):
        title, link = item.find("title"), item.find("link")
        if not title or not link or not mention.search(title.text):
            continue
        source = item.find("source")
        publisher = source.text if source else "Google News"
        if source and registered_domain(source.get("url", "")) == registered_domain(website):
            continue
        try:
            date = parsedate_to_datetime(item.find("pubDate").text).date().isoformat()
        except (AttributeError, ValueError):
            date = "unknown date"
        signals.append(Signal(
            signal_type="news", source_type="news", source_name=publisher, source_url=link.text,
            collected_via="http",
            content=f"{one_line(title.text)} (published {date}; matched by company name, not by website)"))
        if len(signals) == 8:
            break
    return signals


def directory(client: httpx.Client, name: str, website: str) -> list[Signal]:
    """Wikidata and Wikipedia facts, used only when the entry lists the same website."""
    api = "https://www.wikidata.org/w/api.php"
    hits = _get(client, api, action="wbsearchentities", search=short_name(name), language="en",
                limit=7, format="json").json().get("search", [])
    if not hits:
        return []
    entities = _get(client, api, action="wbgetentities", ids="|".join(h["id"] for h in hits),
                    props="claims|descriptions|sitelinks", languages="en", sitefilter="enwiki",
                    format="json").json().get("entities", {})
    domain = registered_domain(website)
    entity = next((e for e in entities.values()
                   if any(registered_domain(str(v)) == domain for v in _claims(e, "P856"))), None)
    if entity is None:
        return []

    linked = {"Headquarters": _claims(entity, "P159"), "Industry": _claims(entity, "P452"),
              "Country": _claims(entity, "P17")}
    ids = [v["id"] for values in linked.values() for v in values[:3] if isinstance(v, dict) and "id" in v]
    labels = {}
    if ids:
        data = _get(client, api, action="wbgetentities", ids="|".join(dict.fromkeys(ids)), props="labels",
                    languages="en", format="json").json().get("entities", {})
        labels = {k: v.get("labels", {}).get("en", {}).get("value", "") for k, v in data.items()}
    facts = []
    description = entity.get("descriptions", {}).get("en", {}).get("value")
    if description:
        facts.append(f"Description: {description}")
    for title, values in linked.items():
        names = [labels.get(v.get("id"), "") for v in values[:3] if isinstance(v, dict)]
        if any(names):
            facts.append(f"{title}: {', '.join(n for n in names if n)}")
    founded = _claims(entity, "P571")
    if founded:
        facts.append(f"Founded: {founded[0]['time'][1:5]}")
    employees = _latest_quantity(entity, "P1128")
    if employees:
        facts.append(f"Employees: {employees}")

    signals = []
    if facts:
        signals.append(Signal(
            signal_type="company_profile", source_type="public_directory", source_name="Wikidata",
            source_url=f"https://www.wikidata.org/wiki/{entity['id']}", collected_via="http",
            content="\n".join(facts)))
    article = entity.get("sitelinks", {}).get("enwiki", {}).get("title")
    if article:
        slug = quote(article.replace(" ", "_"), safe="")
        summary = _get(client, f"https://en.wikipedia.org/api/rest_v1/page/summary/{slug}").json()
        if summary.get("extract"):
            signals.append(Signal(
                signal_type="company_profile", source_type="public_directory", source_name="Wikipedia",
                source_url=f"https://en.wikipedia.org/wiki/{slug}", collected_via="http",
                content=truncate(summary["extract"], 1500)))
    return signals


def _claims(entity: dict, prop: str) -> list:
    values = []
    for claim in entity.get("claims", {}).get(prop, []):
        value = claim.get("mainsnak", {}).get("datavalue", {}).get("value")
        if value is not None and claim.get("rank") != "deprecated":
            values.append(value)
    return values


def _latest_quantity(entity: dict, prop: str) -> str:
    """The most recent dated value, with its year, so that an old headcount is not read as current."""
    dated = []
    for claim in entity.get("claims", {}).get(prop, []):
        value = claim.get("mainsnak", {}).get("datavalue", {}).get("value")
        if not value:
            continue
        when = claim.get("qualifiers", {}).get("P585", [{}])[0].get("datavalue", {}).get("value", {})
        dated.append((when.get("time", "")[1:5], value["amount"].lstrip("+")))
    if not dated:
        return ""
    year, amount = max(dated)
    return f"{amount} (as of {year})" if year else f"{amount} (undated)"


def dns_technology(client: httpx.Client, name: str, website: str) -> list[Signal]:
    """Business tools revealed by public DNS records."""
    domain = registered_domain(website)
    found: list[str] = []
    for record in ("MX", "TXT"):
        answers = _get(client, "https://dns.google/resolve", name=domain, type=record).json().get("Answer", [])
        for answer in answers:
            value = answer.get("data", "").lower()
            if record == "MX":
                host = registered_domain(value.split()[-1].rstrip(".")) if value.split() else ""
                found += [tool for mark, tool in _MAIL_PROVIDERS.items() if host == mark]
            else:
                found += [tool for mark, tool in _TXT_MARKERS.items() if mark in value]
    if not found:
        return []
    return [Signal(
        signal_type="technology", source_type="technology_detection", source_name="Public DNS records",
        source_url=f"https://dns.google/query?name={domain}&rr_type=TXT", collected_via="http",
        content="Tools indicated by mail and domain verification records: " + ", ".join(dict.fromkeys(found)))]


def articles(client: httpx.Client, name: str, website: str) -> list[Signal]:
    """Public discussion of pages on the company's own domain, from the Hacker News archive."""
    domain = site_key(website)
    hits = _get(client, "https://hn.algolia.com/api/v1/search", query=domain, tags="story",
                restrictSearchableAttributes="url", hitsPerPage=10).json().get("hits", [])
    signals = []
    for hit in hits:
        if registered_domain(hit.get("url") or "") != registered_domain(website):
            continue
        signals.append(Signal(
            signal_type="public_article", source_type="public_article", source_name="Hacker News",
            source_url=f"https://news.ycombinator.com/item?id={hit['objectID']}", collected_via="http",
            content=f"{one_line(hit.get('title') or '')} (posted {hit.get('created_at', '')[:10]}, "
                    f"{hit.get('points') or 0} points, {hit.get('num_comments') or 0} comments)"))
        if len(signals) == 4:
            break
    return signals


SOURCES: dict[str, Callable[[httpx.Client, str, str], list[Signal]]] = {
    "news": news,
    "public directory": directory,
    "DNS technology": dns_technology,
    "public articles": articles,
}


def research_external(name: str, website: str, on_progress=lambda _text: None, contact: str = "") -> ResearchResult:
    """Query every source. One failing source never stops the others."""
    result = ResearchResult()

    def identify(request: httpx.Request) -> None:
        """Runs for every request and redirect, so that only Wikimedia, which asks for a contact, receives it."""
        share = contact and registered_domain(request.url.host) in _WIKIMEDIA
        about = f"research bot; {contact}" if share else "research bot"
        request.headers["User-Agent"] = f"{USER_AGENT_TOKEN}/1.0 ({about}) httpx/{httpx.__version__}"

    with httpx.Client(timeout=20, event_hooks={"request": [identify]}, follow_redirects=True) as client:
        for label, source in SOURCES.items():
            on_progress(f"Checking {label}")
            try:
                result.signals += source(client, name, website)
            except (RetryableError, httpx.HTTPError, ValueError, KeyError, TypeError, IndexError,
                    AttributeError, ParseError) as exc:
                log.warning("External source %s failed: %s", label, exc)
                result.issues.append(ResearchIssue("ExternalSourceFailed", f"{type(exc).__name__}: {exc}", label))
    return result
