import pytest

from app.utils import urls
from app.utils.retry import RetryableError, with_retry
from app.utils.text import plain_style
from app.utils.urls import InvalidWebsite, is_public_host, normalize_website, registered_domain, site_key

LONG_DASH = "\u2014"


@pytest.mark.parametrize(("raw", "expected"), [
    ("acme.com", "https://acme.com/"),
    (" HTTP://WWW.Acme.com/about?x=1#top ", "http://www.acme.com/about"),
    ("b\u00fccher.de", "https://xn" + "-" * 2 + "bcher-kva.de/"),
])
def test_normalize_website(raw, expected):
    assert normalize_website(raw) == expected


@pytest.mark.parametrize("raw", [
    "", "   ", "not a url", "localhost", "127.0.0.1", "http://169.254.169.254/latest", "http://[::1]/",
    "ftp://acme.com", "javascript:alert(1)", "https://user:pw@acme.com", "acme.com:8080", "N/A", "http://",
])
def test_invalid_websites_are_rejected(raw):
    with pytest.raises(InvalidWebsite):
        normalize_website(raw)


def test_domains():
    assert registered_domain("https://shop.acme.co.uk/x") == "acme.co.uk"
    assert registered_domain("jobs.acme.com") == "acme.com"
    assert site_key("https://www.acme.com/about") == site_key("http://acme.com/")


@pytest.mark.parametrize(("address", "public"), [("93.184.216.34", True), ("10.0.0.5", False),
                                                ("169.254.169.254", False), ("127.0.0.1", False)])
def test_private_addresses_are_not_public(monkeypatch, address, public):
    monkeypatch.setattr(urls.socket, "getaddrinfo", lambda *_a, **_k: [(2, 1, 6, "", (address, 0))])
    urls._public_cache.clear()
    assert is_public_host("host.example") is public
    urls._public_cache.clear()


def test_plain_style():
    text = f"Growing fast {LONG_DASH} hiring 10{LONG_DASH}20 people " + "\U0001f680" + " now " + "-" * 2 + " really"
    assert plain_style(text) == "Growing fast, hiring 10 to 20 people now, really"


def test_retry_backs_off_and_honours_retry_after():
    waits, outcomes = [], [RetryableError("a"), RetryableError("b", retry_after=30), "done"]

    def call():
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    assert with_retry(call, attempts=3, base_delay=2, sleep=waits.append) == "done"
    assert 2 <= waits[0] <= 3
    assert waits[1] == 30


def test_retry_gives_up():
    def call():
        raise RetryableError("still down")

    with pytest.raises(RetryableError):
        with_retry(call, attempts=2, sleep=lambda _s: None)
