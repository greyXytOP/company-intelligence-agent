import http.server
import threading

import httpx
import pytest

from app.config import Settings
from app.research import browser_agent, external_sources, website_research
from app.research.browser_agent import BlockedByWebsite, BrowserAgent, BrowserError
from app.research.data_extractor import detect_technologies, extract_page_signals
from app.research.external_sources import directory, dns_technology, news, short_name
from app.research.types import PageCapture
from app.research.website_research import choose_pages, research_website


def page(kind="home", html="", text="", links=(), url="https://acme.com/", **values):
    defaults = {"title": "Acme", "headers": {}, "resource_hosts": []}
    return PageCapture(url=url, kind=kind, html=html, text=text, links=list(links), **(defaults | values))


def by_type(signals):
    return {s.signal_type: s.content for s in signals}


def test_extracts_facts_from_a_page():
    html = """<html><head><meta name="description" content="Freight for retailers">
    <script type="application/ld+json">{"@graph": [{"@type": "Organization", "name": "Acme",
      "foundingDate": "2010", "address": {"addressLocality": "Pune", "addressCountry": "IN"}}]}</script></head>
    <body><nav>Menu</nav><main><h1>We move freight</h1><p>""" + "Shipping for shops. " * 20 + "</p></main></body>"
    text = "Our 1,200 employees work in 14 countries.\n0 employees\nsales@acme.com\n+91 20 5555 0100"
    signals = extract_page_signals(page(html=html, text=text, links=[("https://linkedin.com/company/acme", "")]))
    found = by_type(signals)
    assert "Freight for retailers" in found["company_overview"]
    assert "Menu" not in found["company_overview"]
    assert "Pune, IN" in found["company_profile"]
    assert "1,200 employees" in found["company_size"]
    assert " | " not in found["company_size"]
    assert "14 countries" in found["geographic_presence"]
    assert "sales@acme.com" in found["contact"] and "linkedin.com/company/acme" in found["contact"]
    assert all(s.source_url == "https://acme.com/" and s.collected_via == "browser" for s in signals)


def test_careers_and_news_pages():
    roles = [("https://acme.com/jobs/1", "Support Specialist"), ("https://acme.com/jobs/2", "Data Engineer")]
    careers = extract_page_signals(page("careers", links=roles, text="Join us"))
    assert any("at least 2 role titles" in s.content and s.source_type == "careers_page" for s in careers)
    html = "<body><article><h2><a href='/n/1'>Acme opens a new hub in Berlin</a></h2></article></body>"
    headlines = extract_page_signals(page("news", html=html, text="", url="https://acme.com/news"))
    assert headlines[-1].source_url == "https://acme.com/n/1"


def test_detects_technologies():
    captured = page(html='<script src="https://js.hs-scripts.com/1.js">', headers={"cf-ray": "1"},
                    resource_hosts=["widget.intercom.io"])
    assert detect_technologies([captured]) == ["HubSpot", "Intercom", "Cloudflare"]


def test_choose_pages_prefers_hub_pages_and_stays_on_site():
    home = page(links=[
        ("https://acme.com/about/team/history", "Our history"), ("https://acme.com/about", "About"),
        ("https://boards.greenhouse.io/acme", "Open roles"), ("https://other.com/careers", "Careers"),
        ("https://acme.com/terms-and-conditions", "Service terms"), ("https://acme.com/services", "Services"),
        ("https://acme.com/brochure.pdf", "Products"), ("mailto:hi@acme.com", "Contact"),
    ])
    assert choose_pages(home, 6) == [
        ("about", "https://acme.com/about"), ("careers", "https://boards.greenhouse.io/acme"),
        ("products", "https://acme.com/services")]
    assert len(choose_pages(home, 1)) == 1


def test_short_name():
    assert short_name("Acme Logistics Pvt. Ltd.") == "Acme Logistics"
    assert short_name("Visa") == "Visa"


def client_for(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_news_keeps_only_items_that_name_the_company():
    feed = """<rss><channel>
    <item><title>Acme raises funds - Daily</title><link>https://news.google.com/1</link>
      <pubDate>Mon, 02 Nov 2026 08:00:00 GMT</pubDate><source url="https://daily.example">Daily</source></item>
    <item><title>Acmeology explained - Blog</title><link>https://news.google.com/2</link></item>
    <item><title>Acme news from Acme</title><link>https://news.google.com/3</link>
      <source url="https://www.acme.com">Acme</source></item></channel></rss>"""
    signals = news(client_for(lambda _r: httpx.Response(200, text=feed)), "Acme Inc.", "https://acme.com/")
    assert [s.source_url for s in signals] == ["https://news.google.com/1"]
    assert "2026-11-02" in signals[0].content


def test_directory_requires_the_same_website():
    def handler(request):
        params = request.url.params
        if params.get("action") == "wbsearchentities":
            return httpx.Response(200, json={"search": [{"id": "Q1"}]})
        site = {"mainsnak": {"datavalue": {"value": "https://www.acme.com"}}}
        size = {"mainsnak": {"datavalue": {"value": {"amount": "+1200"}}},
                "qualifiers": {"P585": [{"datavalue": {"value": {"time": "+2025-01-01T00:00:00Z"}}}]}}
        return httpx.Response(200, json={"entities": {"Q1": {
            "id": "Q1", "descriptions": {"en": {"value": "freight company"}},
            "claims": {"P856": [site], "P1128": [size]}}}})

    found = directory(client_for(handler), "Acme", "https://acme.com/")
    assert "Employees: 1200 (as of 2025)" in found[0].content
    assert directory(client_for(handler), "Acme", "https://acme.org/") == []


def test_dns_technology():
    answers = {"MX": [{"data": "1 aspmx.l.google.com."}], "TXT": [{"data": "hubspot-developer-verification=1"}]}
    found = dns_technology(
        client_for(lambda r: httpx.Response(200, json={"Answer": answers[r.url.params["type"]]})),
        "Acme", "https://acme.com/")
    assert found[0].content.endswith("Google Workspace, HubSpot")


def test_long_waits_requested_by_a_source_are_respected():
    asked = []

    def handler(request):
        asked.append(request)
        return httpx.Response(429, headers={"Retry-After": "600"})

    with pytest.raises(httpx.HTTPStatusError):
        directory(client_for(handler), "Acme", "https://acme.com/")
    assert len(asked) == 1


def agents_sent(monkeypatch, contact, handler=lambda _request: httpx.Response(200, json={})):
    """Run every real source against a fake network and return the User-Agent each host received."""
    sent = {}

    def record(request):
        sent[request.url.host] = request.headers["User-Agent"]
        return handler(request)

    real = httpx.Client
    monkeypatch.setattr(external_sources.httpx, "Client",
                        lambda **options: real(transport=httpx.MockTransport(record), **options))
    external_sources.research_external("Acme", "https://acme.com/", contact=contact)
    return sent


def test_contact_is_sent_to_wikimedia_only(monkeypatch):
    sent = agents_sent(monkeypatch, "https://example.org/bot")
    assert set(sent) == {"news.google.com", "www.wikidata.org", "dns.google", "hn.algolia.com"}
    assert [host for host, agent in sent.items() if "example.org" in agent] == ["www.wikidata.org"]
    assert "(research bot; https://example.org/bot)" in sent["www.wikidata.org"]


@pytest.mark.parametrize(("target", "shared"), [
    ("en.wikipedia.org", True), ("wikidata.org.example.net", False), ("notwikidata.org", False)])
def test_contact_follows_redirects_only_within_wikimedia(monkeypatch, target, shared):
    def handler(request):
        if request.url.host == "www.wikidata.org":
            return httpx.Response(302, headers={"Location": f"https://{target}/"})
        return httpx.Response(200, json={})

    sent = agents_sent(monkeypatch, "https://example.org/bot", handler)
    assert "example.org" in sent["www.wikidata.org"]
    assert ("example.org" in sent[target]) is shared


def test_no_contact_is_sent_by_default(monkeypatch):
    assert Settings(_env_file=None).contact_url == ""
    sent = agents_sent(monkeypatch, "")
    assert len(sent) == 4 and all("(research bot) " in agent for agent in sent.values())


def test_one_failing_source_does_not_stop_the_others(monkeypatch):
    def broken(*_args):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(external_sources, "SOURCES", {"bad": broken, "good": lambda *_a: ["signal"]})
    result = external_sources.research_external("Acme", "https://acme.com/")
    assert result.signals == ["signal"]
    assert result.issues[0].context == "bad"


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        pages = {
            "/": "<title>Acme</title><main id=m></main><a href='/careers'>Careers</a><a href='/private'>About</a>"
                 "<script>document.getElementById('m').innerText = 'Rendered by script. ' + 'We ship. '.repeat(60)"
                 "</script>",
            "/careers": "<title>Jobs</title><p>Come and work with us</p><a href='/j/1'>Support Specialist</a>",
            "/robots.txt": "User-agent: *\nDisallow: /private",
            "/empty": "<title>Acme</title><div></div>",
            "/challenge": "<title>Just a moment...</title>Checking your browser",
        }
        body = pages.get(self.path)
        self.send_response(200 if body else 403 if self.path == "/blocked" else 404)
        self.send_header("Content-Type", "text/plain" if self.path == "/robots.txt" else "text/html")
        self.end_headers()
        self.wfile.write((body or "no").encode())

    def log_message(self, *_args):
        pass


@pytest.fixture(scope="module")
def site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def allow_local(monkeypatch):
    monkeypatch.setattr(browser_agent, "is_public_host", lambda _h: True)
    monkeypatch.setattr(website_research, "is_public_host", lambda _h: False)
    monkeypatch.setattr(BrowserAgent, "_require_public_address", staticmethod(lambda _a: None))


def test_browser_research_end_to_end(site, allow_local):
    with BrowserAgent(15) as browser:
        result = research_website(browser, site + "/", max_pages=5, deadline=float("inf"))
        with pytest.raises(BlockedByWebsite):
            browser.visit(site + "/blocked")
        with pytest.raises(BlockedByWebsite):
            browser.visit(site + "/challenge")
        with pytest.raises(BrowserError, match="no readable text"):
            browser.visit(site + "/empty")
        with pytest.raises(BrowserError, match="404"):
            browser.visit(site + "/missing")
    assert result.website_reached
    found = by_type(result.signals)
    assert "Rendered by script" in found["company_overview"]
    assert "Support Specialist" in found["hiring"]
    assert not any("/private" in s.source_url for s in result.signals)


def test_crashed_page_is_retried_in_a_new_browser(site, allow_local, monkeypatch):
    original, attempts = BrowserAgent._capture, []

    def crash_once(self, page, url, kind):
        attempts.append(self._browser)
        if len(attempts) == 1:
            raise browser_agent.PlaywrightError("Page.evaluate: Page crashed")
        return original(self, page, url, kind)

    monkeypatch.setattr(BrowserAgent, "_capture", crash_once)
    with BrowserAgent(15) as browser:
        assert browser.visit(site + "/careers").title == "Jobs"
    assert attempts[0] is not attempts[1]


def test_browser_refuses_private_addresses(site):
    with BrowserAgent(10) as browser:
        with pytest.raises(BrowserError):
            browser.visit(site + "/")
        with pytest.raises(BrowserError, match="private"):
            browser._require_public_address({"ipAddress": "169.254.169.254", "port": 80})
