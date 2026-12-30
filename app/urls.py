"""URL cleaning, company identity, and protection against internal addresses.

Anyone with the Sheet link can type a URL, so every URL is untrusted input.
"""

import ipaddress
import socket
from urllib.parse import urlsplit, urlunsplit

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


def public_addresses(host: str) -> list[str]:
    """The host's addresses, or nothing at all if any of them is private, local or reserved."""
    try:
        found = {info[4][0].split("%")[0] for info in socket.getaddrinfo(host, None)}
        addresses = [ipaddress.ip_address(a) for a in found]
    except (OSError, UnicodeError, ValueError):
        return []
    for address in addresses:
        actual = getattr(address, "ipv4_mapped", None) or address
        if not actual.is_global or actual.is_multicast:
            return []
    return sorted((str(a) for a in addresses), key=lambda a: ":" in a)  # IPv4 first


def is_public_host(host: str) -> bool:
    return bool(public_addresses(host))
