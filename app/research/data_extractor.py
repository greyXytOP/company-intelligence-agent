"""Turns captured pages into research signals. No network access happens here."""

import json
import re
from collections.abc import Iterator
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from app.research.types import PageCapture, Signal
from app.utils.text import collapse, one_line, truncate
from app.utils.urls import registered_domain

PAGE_SIGNALS = {
    "home": "company_overview",
    "about": "company_overview",
    "products": "products_services",
    "solutions": "products_services",
    "customers": "target_customers",
    "pricing": "business_model",
    "careers": "hiring",
    "news": "announcement",
    "blog": "announcement",
    "contact": "contact",
}
_TEXT_LIMITS = {"home": 3500, "about": 3500, "careers": 2500, "contact": 1200}

_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]*[a-z]{2,}\b", re.I)
_PHONE = re.compile(r"(?:\+\d{1,3}[\s().-]*)(?:\d[\s().-]*){7,12}\d")
_SIZE = re.compile(
    r"[^.\n]{0,120}\b[1-9][\d,.]*\s?(?:k|\+|k\+|thousand|million)?\s*(?:\+\s*)?"
    r"(?:full[- ]time\s+|global\s+|dedicated\s+)?"
    r"(?:employees|team members|people worldwide|staff|professionals|teammates|colleagues)\b[^.\n]{0,120}", re.I)
_PRESENCE = re.compile(
    r"[^.\n]{0,120}\b[1-9][\d,]*\+?\s+(?:countries|cities|offices|locations|warehouses|facilities|stores)\b"
    r"[^.\n]{0,120}", re.I)
_JOB = re.compile(
    r"\b(engineer|developer|manager|analyst|designer|specialist|representative|associate|director|"
    r"coordinator|executive|scientist|architect|consultant|recruiter|technician|accountant|counsel|"
    r"administrator|operator|driver|nurse|supervisor|partner|intern)\b", re.I)
_SOCIAL = {"linkedin.com": "LinkedIn", "x.com": "X", "twitter.com": "X", "facebook.com": "Facebook",
           "instagram.com": "Instagram", "youtube.com": "YouTube", "github.com": "GitHub"}

# Technology name: text to look for in page HTML, resource hosts and response headers.
TECHNOLOGIES = {
    "HubSpot": ("js.hs-scripts.com", "hs-analytics", "hsforms.net"),
    "Salesforce": ("force.com", "salesforceliveagent", "pardot.com"),
    "Marketo": ("marketo.net", "mktoforms"),
    "Intercom": ("intercom.io", "intercomcdn"),
    "Zendesk": ("zdassets.com", "zendesk.com/embeddable"),
    "Drift": ("drift.com/include", "js.driftt.com"),
    "Freshworks": ("freshchat.com", "freshworks.com/widget"),
    "Segment": ("cdn.segment.com",),
    "Google Analytics": ("google-analytics.com", "googletagmanager.com"),
    "Mixpanel": ("mixpanel.com",),
    "Amplitude": ("amplitude.com",),
    "Hotjar": ("hotjar.com",),
    "Stripe": ("js.stripe.com",),
    "Shopify": ("cdn.shopify.com",),
    "WordPress": ("wp-content/", "wp-includes/"),
    "Webflow": ("website-files.com", "data-wf-page"),
    "Contentful": ("ctfassets.net",),
    "Adobe Experience Manager": ("/etc.clientlibs/", "/content/dam/"),
    "Next.js": ("/_next/", "__next_data__"),
    "React": ("data-reactroot", "react-dom"),
    "Angular": ("ng-version=",),
    "Cloudflare": ("cf-ray", "cdn-cgi"),
    "Amazon CloudFront": ("x-amz-cf-id", "cloudfront.net"),
    "Fastly": ("x-served-by: cache",),
    "Akamai": ("akamaihd.net", "x-akamai"),
    "Vercel": ("x-vercel-id",),
    "Calendly": ("calendly.com",),
    "Greenhouse": ("greenhouse.io",),
    "Lever": ("jobs.lever.co",),
    "Workday": ("myworkdayjobs.com",),
    "Ashby": ("ashbyhq.com",),
    "OneTrust": ("onetrust.com", "cookielaw.org"),
}


def _signal(page: PageCapture, signal_type: str, content: str, *, url: str | None = None,
            source_type: str | None = None) -> Signal:
    return Signal(
        signal_type=signal_type, content=content, source_url=url or page.url,
        source_name=f"{registered_domain(page.url)} {page.kind} page",
        source_type=source_type or ("careers_page" if page.kind == "careers" else "company_website"),
    )


def extract_page_signals(page: PageCapture) -> list[Signal]:
    """All signals found on one page."""
    soup = BeautifulSoup(page.html, "lxml")
    signals = list(_structured_data(page, soup))
    signals += _main_text(page, soup)
    signals += _facts(page)
    if page.kind in ("home", "contact"):
        signals += _contacts(page)
    if page.kind == "careers":
        signals += _open_roles(page)
    if page.kind in ("news", "blog"):
        signals += _headlines(page, soup)
    return signals


def _main_text(page: PageCapture, soup: BeautifulSoup) -> list[Signal]:
    description = soup.find("meta", attrs={"name": "description"}) or soup.find(
        "meta", attrs={"property": "og:description"})
    summary = one_line(description.get("content", "")) if description else ""
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "form", "iframe", "template"]):
        tag.decompose()
    main = soup.find("main") or soup.body or soup
    body = _drop_repeats(collapse(main.get_text("\n")))
    if len(body) < 200:
        body = _drop_repeats(page.text)
    parts = [f"Title: {page.title}" if page.title else "", f"Description: {summary}" if summary else "", body]
    content = "\n".join(p for p in parts if p)
    if len(content) < 40:
        return []
    return [_signal(page, PAGE_SIGNALS.get(page.kind, "company_overview"),
                    truncate(content, _TEXT_LIMITS.get(page.kind, 2200)))]


def _drop_repeats(text: str) -> str:
    seen: set[str] = set()
    lines = []
    for line in text.splitlines():
        key = line.strip().lower()
        if len(key) > 1 and key not in seen:
            seen.add(key)
            lines.append(line.strip())
    return "\n".join(lines)


def _facts(page: PageCapture) -> list[Signal]:
    found = []
    for pattern, signal_type in ((_SIZE, "company_size"), (_PRESENCE, "geographic_presence")):
        matches = list(dict.fromkeys(one_line(m.group()) for m in pattern.finditer(page.text)))[:3]
        if matches:
            found.append(_signal(page, signal_type, " | ".join(matches)))
    return found


def _contacts(page: PageCapture) -> list[Signal]:
    emails = [e for e in dict.fromkeys(_EMAIL.findall(page.text)) if not e.lower().endswith((".png", ".jpg"))]
    phones = list(dict.fromkeys(one_line(p) for p in _PHONE.findall(page.text)))
    social = {}
    for href, _label in page.links:
        name = _SOCIAL.get(registered_domain(href)) if "://" in href else None
        if name:
            social.setdefault(name, href)
    parts = []
    if emails:
        parts.append("Emails: " + ", ".join(emails[:4]))
    if phones:
        parts.append("Phones: " + ", ".join(phones[:4]))
    if social:
        parts.append("Profiles: " + ", ".join(f"{k} {v}" for k, v in list(social.items())[:6]))
    return [_signal(page, "contact", "\n".join(parts))] if parts else []


def _open_roles(page: PageCapture) -> list[Signal]:
    titles = [label for _href, label in page.links if 5 < len(label) < 100 and _JOB.search(label)]
    if not titles:
        titles = [line for line in page.text.splitlines() if 5 < len(line) < 80 and _JOB.search(line)]
    titles = list(dict.fromkeys(titles))
    if not titles:
        return []
    sample = "; ".join(titles[:15])
    return [_signal(page, "hiring", f"The careers page shows at least {len(titles)} role titles, including: {sample}")]


def _headlines(page: PageCapture, soup: BeautifulSoup) -> list[Signal]:
    found: dict[str, str] = {}
    for heading in soup.find_all(["h2", "h3", "h4"]):
        text = one_line(heading.get_text(" "))
        if not 25 <= len(text) <= 180 or text in found:
            continue
        anchor = heading.find("a", href=True) or heading.find_parent("a", href=True)
        found[text] = urljoin(page.url, anchor["href"]) if anchor else page.url
        if len(found) == 5:
            break
    return [_signal(page, "announcement", f"Company headline: {text}", url=url)
            for text, url in found.items()]


def _structured_data(page: PageCapture, soup: BeautifulSoup) -> Iterator[Signal]:
    """Read schema.org organisation details that the site publishes for search engines."""
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except ValueError:
            continue
        for item in _walk(data):
            kinds = item.get("@type", "")
            kinds = kinds if isinstance(kinds, list) else [kinds]
            if not any(str(k).endswith(("Organization", "Corporation", "LocalBusiness")) for k in kinds):
                continue
            facts = [f"{key}: {one_line(str(item[key]))}" for key in
                     ("name", "legalName", "description", "foundingDate") if isinstance(item.get(key), str)]
            employees = item.get("numberOfEmployees")
            if employees:
                value = employees.get("value") if isinstance(employees, dict) else employees
                facts.append(f"numberOfEmployees: {value}")
            for address in _as_list(item.get("address"))[:3]:
                if isinstance(address, dict):
                    place = [address.get(k) for k in ("addressLocality", "addressRegion", "addressCountry")]
                    facts.append("address: " + ", ".join(p for p in place if isinstance(p, str)))
            if len(facts) > 1:
                yield _signal(page, "company_profile", truncate("\n".join(facts), 1200))
                return


def _walk(node) -> Iterator[dict]:
    if isinstance(node, list):
        for child in node:
            yield from _walk(child)
    elif isinstance(node, dict):
        yield node
        yield from _walk(node.get("@graph", []))


def _as_list(value) -> list:
    return value if isinstance(value, list) else [value]


def detect_technologies(pages: list[PageCapture]) -> list[str]:
    """Technologies visible in HTML, loaded resources and response headers."""
    haystack = "\n".join(
        "\n".join([page.html, *page.resource_hosts, *(f"{k}: {v}" for k, v in page.headers.items())])
        for page in pages
    ).lower()
    return [name for name, marks in TECHNOLOGIES.items() if any(mark in haystack for mark in marks)]
