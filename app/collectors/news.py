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
FILLER = set("a an and as at by for from in into is its new of on or the to with after over why how".split())


def _words(title: str, name: str) -> set[str]:
    """The words that carry the story: no publisher suffix, company name or filler."""
    story = re.sub(re.escape(name), " ", title.rsplit(" - ", 1)[0], flags=re.I)
    return set(re.findall(r"\w+", story.lower())) - FILLER


def _same_story(a: set[str], b: set[str]) -> bool:
    """Syndicated copies are reworded, so compare shared words instead of exact titles."""
    smaller = min(len(a), len(b))
    return a == b or (smaller >= 3 and len(a & b) / smaller >= 0.6)


def parse(xml: str, name: str, own_domain: str) -> list[Signal]:
    # Feeds never need a DTD, and refusing one rules out entity-expansion attacks.
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        raise ValueError("unexpected DTD in news feed")
    mentions = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", re.I)
    items = []
    for item in ElementTree.fromstring(xml).iter("item"):
        title, source = (item.findtext("title") or "").strip(), item.find("source")
        address = source.get("url", "") if source is not None else ""
        publisher = registrable_domain(urlsplit(address).hostname or "") or title.rsplit(" - ", 1)[-1].lower()
        if not mentions.search(title) or publisher == own_domain:
            continue
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError):
            continue
        if published.tzinfo is None:
            published = published.replace(tzinfo=UTC)
        link = item.findtext("link") or ""
        items.append(Signal("news", "ok", link, "headline", title, published, publisher))
    kept, stories = [], []
    for signal in sorted(items, key=lambda s: s.published_at, reverse=True):
        words = _words(signal.text, name)
        if not any(_same_story(words, seen) for seen in stories):
            stories.append(words)
            kept.append(signal)
    return kept[:MAX_ITEMS]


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
