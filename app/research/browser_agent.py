"""Browser automation with Playwright.

One browser is started per company and one page is open at a time, which keeps memory use low
enough for small hosting plans.
"""

import ctypes
import ipaddress
import re
import sys

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, Route, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from app.research.types import PageCapture
from app.utils.logger import get_logger
from app.utils.text import collapse
from app.utils.urls import host_of, is_public_host

log = get_logger(__name__)

USER_AGENT_TOKEN = "CompanyIntelligenceAgent"  # noqa: S105  (a product name, not a credential)
USER_AGENT = f"Mozilla/5.0 (compatible; {USER_AGENT_TOKEN}/1.0) AppleWebKit/537.36 Chrome Safari/537.36"

_SKIPPED_RESOURCES = {"image", "media", "font"}
_BLOCK_STATUS = {401, 403, 407, 429, 503}
_CHALLENGE = re.compile(
    r"just a moment|verify(ing)? (that )?you are (a )?human|checking your browser|"
    r"enable javascript and cookies to continue|attention required|access denied|"
    r"challenge validation|security check|are you a robot",
    re.I,
)
_MAX_HTML = 1_500_000
_MIN_TEXT = 20
_LOW_MEMORY_FLAGS = ("disable-gpu", "disable-extensions", "disable-background-networking",
                     "renderer-process-limit=1", "js-flags=-max-old-space-size=192")


class BrowserError(Exception):
    """The page could not be loaded."""


class BrowserCrashed(BrowserError):
    """The page or the browser ran out of resources."""


class BlockedByWebsite(BrowserError):
    """The website refused automated access. This is respected and never worked around."""


def _release_dead_console() -> None:
    """Let the browser start on Windows after the terminal that started this server was closed.

    A program that inherits a console which no longer exists fails with error 0xC0000142. Once the dead
    console is released, Windows gives the browser driver a new hidden one.
    """
    if sys.platform == "win32" and not ctypes.windll.kernel32.GetConsoleCP():
        ctypes.windll.kernel32.FreeConsole()


class BrowserAgent:
    def __init__(self, timeout_seconds: int = 45):
        self.timeout_ms = timeout_seconds * 1000

    def __enter__(self) -> "BrowserAgent":
        _release_dead_console()
        self._playwright = sync_playwright().start()
        try:
            self._launch()
        except Exception:
            self._playwright.stop()
            raise
        return self

    def __exit__(self, *_exc) -> None:
        self._close_browser()
        self._playwright.stop()

    def _launch(self) -> None:
        self._browser = self._playwright.chromium.launch(
            headless=True, args=["-" * 2 + flag for flag in _LOW_MEMORY_FLAGS]
        )
        self._context = self._browser.new_context(
            user_agent=USER_AGENT, locale="en-US", viewport={"width": 1280, "height": 900},
            service_workers="block", accept_downloads=False,
        )
        self._context.set_default_timeout(self.timeout_ms)
        self._context.route("**/*", self._filter_request)

    def _close_browser(self) -> None:
        try:
            self._browser.close()
        except PlaywrightError as exc:
            log.debug("Browser was already closed: %s", exc)

    @staticmethod
    def _filter_request(route: Route) -> None:
        """Block private addresses, and content that costs memory but is never read, such as embedded frames."""
        request = route.request
        embedded = request.is_navigation_request() and request.frame.parent_frame is not None
        if embedded or request.resource_type in _SKIPPED_RESOURCES or not is_public_host(host_of(request.url)):
            route.abort()
        else:
            route.continue_()

    def visit(self, url: str, kind: str = "page") -> PageCapture:
        """Open a page, wait for it to render, scroll it and return the visible content."""
        try:
            return self._visit(url, kind)
        except BrowserCrashed as exc:
            log.warning("%s on %s, trying again with a new browser", exc, url)
            self._close_browser()
            self._launch()
            return self._visit(url, kind)

    def _visit(self, url: str, kind: str) -> PageCapture:
        try:
            page = self._context.new_page()
        except PlaywrightError as exc:
            raise BrowserCrashed("The browser stopped working") from exc
        try:
            return self._capture(page, url, kind)
        except PlaywrightTimeout as exc:
            raise BrowserError(f"Timed out after {self.timeout_ms // 1000}s") from exc
        except PlaywrightError as exc:
            reason = exc.message.splitlines()[0]
            if "crashed" in reason or "has been closed" in reason:
                raise BrowserCrashed(reason) from exc
            raise BrowserError(reason) from exc
        finally:
            try:
                page.close()
            except PlaywrightError as exc:
                log.debug("Page was already closed: %s", exc)

    def _capture(self, page: Page, url: str, kind: str) -> PageCapture:
        hosts: set[str] = set()
        page.on("request", lambda request: hosts.add(host_of(request.url)))

        response = page.goto(url, wait_until="domcontentloaded")
        if response is None:
            raise BrowserError("The website returned no response")
        self._require_public_address(response.server_addr())
        self._settle(page)

        text = collapse(page.evaluate("() => document.body ? document.body.innerText : ''"))
        title = page.title().strip()
        challenged = len(text) < 1500 and _CHALLENGE.search(f"{title}\n{text}")
        if response.status in _BLOCK_STATUS or challenged:
            raise BlockedByWebsite(f"The website refused automated access (HTTP {response.status})")
        if response.status >= 400:
            raise BrowserError(f"The website returned HTTP {response.status}")
        if len(text) < _MIN_TEXT:
            raise BrowserError("The page shows no readable text")

        links = page.evaluate(
            "() => Array.from(document.querySelectorAll('a[href]')).slice(0, 800)"
            ".map(a => [a.href, (a.innerText || a.getAttribute('aria-label') || '').trim().slice(0, 200)])"
        )
        return PageCapture(
            url=page.url, kind=kind, title=title, text=text, html=page.content()[:_MAX_HTML],
            links=[(href, " ".join(label.split())) for href, label in links],
            headers=dict(response.headers), resource_hosts=sorted(h for h in hosts if h),
        )

    @staticmethod
    def _settle(page: Page) -> None:
        """Give scripts a moment to render, then scroll so that lazy content loads."""
        for step in ("settle", "scroll"):
            if step == "scroll":
                page.evaluate("() => window.scrollTo(0, document.body ? document.body.scrollHeight : 0)")
            try:
                page.wait_for_load_state("networkidle", timeout=3500)
            except PlaywrightTimeout:
                log.debug("Network stayed busy on %s, continuing", page.url)

    @staticmethod
    def _require_public_address(address) -> None:
        """Redirects are not seen by the request filter, so the connected address is checked too."""
        if not address:
            return
        ip = address["ipAddress"].strip("[]")
        if not ipaddress.ip_address(ip).is_global:
            raise BrowserError("The website redirected to a private network address")
