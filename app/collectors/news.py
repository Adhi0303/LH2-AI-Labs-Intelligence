"""Recent headlines from Google News RSS. A source the company does not control."""

import re
from datetime import UTC
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
from xml.etree import ElementTree

import requests

from app.models import Signal
from app.urls import registrable_domain

FEED = "https://news.google.com/rss/search"
MAX_ITEMS = 8
# Many company names are ordinary words ("Postman"), so ask for business news.
CONTEXT = "(startup OR funding OR CEO OR AI OR software OR platform OR partnership OR acquires OR launches)"


def parse(xml: str, name: str, own_domain: str) -> list[Signal]:
    # Feeds never need a DTD, and refusing one rules out entity-expansion attacks.
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise ValueError("unexpected DTD in news feed")
    mentions = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", re.I)
    items, seen = [], set()
    for item in ElementTree.fromstring(xml).iter("item"):
        title, source = (item.findtext("title") or "").strip(), item.find("source")
        publisher = registrable_domain(
            urlsplit(source.get("url", "") if source is not None else "").hostname or ""
        )
        if not mentions.search(title) or title.lower() in seen or publisher == own_domain:
            continue
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError):
            continue
        if published.tzinfo is None:
            published = published.replace(tzinfo=UTC)
        seen.add(title.lower())
        items.append(Signal("news", "ok", item.findtext("link") or "", "headline", title, published))
    return sorted(items, key=lambda s: s.published_at, reverse=True)[:MAX_ITEMS]


def collect(name: str, own_domain: str) -> list[Signal]:
    response = requests.get(
        FEED,
        params={"q": f'"{name}" {CONTEXT} when:1y', "hl": "en-IN", "gl": "IN", "ceid": "IN:en"},
        timeout=20,
    )
    response.raise_for_status()
    found = parse(response.text, name, own_domain)
    return found or [
        Signal("news", "not_found", response.url, "headline", "no headlines naming this company")
    ]
