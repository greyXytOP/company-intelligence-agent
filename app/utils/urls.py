"""URL validation.

The input sheet can be edited by other people, so a URL in it is untrusted. Only public http(s)
hosts are allowed. That keeps the browser away from localhost, private networks and cloud
metadata addresses.
"""

import ipaddress
import re
import socket
import time
from urllib.parse import urlsplit, urlunsplit

_HOST = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]$")
_TWO_PART_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "co.in", "net.in", "org.in", "gov.in", "com.au", "net.au",
    "org.au", "co.nz", "co.jp", "co.kr", "com.br", "com.mx", "com.sg", "com.my", "com.hk", "com.tr",
    "co.za", "com.cn", "com.tw", "co.id", "com.ph", "com.ar", "com.co", "co.il", "com.sa", "com.ng",
}
_CACHE_SECONDS = 300
_public_cache: dict[str, tuple[float, bool]] = {}


class InvalidWebsite(ValueError):
    """The website value cannot be researched. The message is shown to the user."""


def normalize_website(raw: str) -> str:
    """Return a canonical https://host/path URL or raise InvalidWebsite."""
    value = (raw or "").strip()
    if not value:
        raise InvalidWebsite("Website is missing")
    if "://" not in value:
        value = "https://" + value
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        port = parts.port
    except (ValueError, UnicodeError) as exc:
        raise InvalidWebsite(f"Website is not a valid URL: {raw!r}") from exc
    if parts.scheme not in ("http", "https"):
        raise InvalidWebsite(f"Website must use http or https: {raw!r}")
    if parts.username or parts.password or port not in (None, 80, 443) or not _HOST.match(host):
        raise InvalidWebsite(f"Website is not a valid public domain: {raw!r}")
    return urlunsplit((parts.scheme, host, parts.path or "/", "", ""))


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def registered_domain(url_or_host: str) -> str:
    """Approximate the registrable domain, for example shop.example.co.uk gives example.co.uk."""
    host = host_of(url_or_host) if "://" in url_or_host else url_or_host.lower()
    labels = host.split(".")
    keep = 3 if ".".join(labels[-2:]) in _TWO_PART_SUFFIXES else 2
    return ".".join(labels[-keep:])


def site_key(url: str) -> str:
    """Identity of a company site. Subdomains stay distinct because they can be different companies."""
    return host_of(url).removeprefix("www.")


def is_public_host(host: str) -> bool:
    """True when every address the host resolves to is a public one."""
    now = time.monotonic()
    cached = _public_cache.get(host)
    if cached and now - cached[0] < _CACHE_SECONDS:
        return cached[1]
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        public = bool(infos) and all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)
    except (OSError, ValueError):
        public = False
    if len(_public_cache) > 2000:
        _public_cache.clear()
    _public_cache[host] = (now, public)
    return public
