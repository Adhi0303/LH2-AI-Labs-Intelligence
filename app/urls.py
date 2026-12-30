"""URL cleaning, company identity, and protection against internal addresses.

Anyone with the Sheet link can type a URL, so every URL is untrusted input.
"""

import ipaddress
import socket
from urllib.parse import urljoin, urlsplit, urlunsplit

import requests
import tldextract

# Uses the suffix list bundled with the package, so identity never depends on the network.
_extract = tldextract.TLDExtract(suffix_list_urls=(), include_psl_private_domains=True)

USER_AGENT = "LH2CompanyIntelligenceBot/1.0"


class InvalidURL(ValueError):
    pass


def normalize_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        raise InvalidURL("website is missing")
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError as exc:
        raise InvalidURL("website is not a valid URL") from exc
    if parts.scheme.lower() not in ("http", "https"):
        raise InvalidURL("website must start with http or https")
    if parts.username or parts.password or port not in (None, 80, 443):
        raise InvalidURL("website must be a plain public address")
    host = (parts.hostname or "").rstrip(".").lower()
    if any(c.isspace() for c in host) or not registrable_domain(host):
        raise InvalidURL("website is not a valid public domain")
    return urlunsplit((parts.scheme.lower(), host, parts.path or "/", parts.query, ""))


def registrable_domain(host: str) -> str:
    """'diagnostics.acme.co.in' -> 'acme.co.in'. Empty for IPs, localhost and unknown suffixes."""
    found = _extract(host)
    return f"{found.domain}.{found.suffix}".lower() if found.domain and found.suffix else ""


def company_key(url: str) -> str:
    return registrable_domain(urlsplit(url).hostname or "")


def is_public_host(host: str) -> bool:
    """True only if every address the host resolves to is on the public internet."""
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError):
        return False
    return bool(infos) and all(ipaddress.ip_address(i[4][0].split("%")[0]).is_global for i in infos)


def safe_get(url: str, timeout: int = 15, max_redirects: int = 5, **kwargs) -> requests.Response:
    """requests.get that re-checks the destination on every redirect."""
    for _ in range(max_redirects + 1):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not is_public_host(parts.hostname or ""):
            raise InvalidURL("address is not reachable on the public internet")
        headers = {"User-Agent": USER_AGENT, **kwargs.get("headers", {})}
        response = requests.get(
            url, timeout=timeout, allow_redirects=False, headers=headers, params=kwargs.get("params")
        )
        if not response.is_redirect:
            return response
        url, kwargs["params"] = urljoin(response.url, response.headers["location"]), None
    raise InvalidURL("too many redirects")
