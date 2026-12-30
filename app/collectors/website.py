"""The company's own site, read through a real browser (Playwright + Chromium).

Public pages only: follows robots.txt, and stops at logins, CAPTCHAs and bot walls.
"""

import re
import time
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests
from playwright.sync_api import Error as BrowserError
from playwright.sync_api import TimeoutError as BrowserTimeout
from playwright.sync_api import sync_playwright

from app.guard import GuardProxy
from app.models import Signal
from app.urls import USER_AGENT, company_key, is_public_host

PAGE_TIMEOUT_MS = 25_000
TOTAL_BUDGET_SECONDS = 120
MAX_TEXT = 60_000

# One page of each kind at most, most useful first. Terms and privacy pages show who owns the data.
PAGE_KINDS = [
    ("terms", r"terms (of|and|&)|terms-(of|and)|/terms|/tos\b|\beula\b|service-agreement|/legal/?\s"),
    ("privacy", r"privacy"),
    ("about", r"about|who-we-are|our-story|/company/?\s"),
    ("product", r"product|platform|solution|technology|research|service"),
    ("careers", r"career|jobs|join-us"),
]
CLAUSES = re.compile(r"\bhereby\b|right, title|\bshall (retain|own|not)\b|you (grant|retain|own)", re.I)
WALL = re.compile(
    r"just a moment|attention required|verify you are (a )?human|are you a robot|access denied|"
    r"checking your browser|complete the captcha|enable javascript and cookies",
    re.I,
)


def pick_pages(links: list[dict], home: str) -> list[tuple[str, str]]:
    key, home_path = company_key(home), urlsplit(home).path.rstrip("/")
    candidates = []
    for link in links:
        url = urljoin(home, link["href"]).split("#")[0]
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or company_key(url) != key:
            continue
        if parts.path.rstrip("/") == home_path or re.search(
            r"\.(pdf|zip|png|jpe?g|docx?)$", parts.path, re.I
        ):
            continue
        candidates.append((url, f"{parts.path} {link['text'][:60]}"))
    picked, used = [], set()
    for kind, pattern in PAGE_KINDS:
        matches = [u for u, label in candidates if u not in used and re.search(pattern, label, re.I)]
        if matches:
            best = min(matches, key=lambda u: len(urlsplit(u).path))  # shortest path is usually the main page
            used.add(best)
            picked.append((kind, best))
    return picked


def pick_terms(links: list[dict], index_url: str) -> str | None:
    """From a legal index page, the most general terms document."""
    named = re.compile(r"/terms|terms (of|and|&)|terms-(of|and)|/tos\b", re.I)
    urls = [
        urljoin(index_url, link["href"]).split("#")[0]
        for link in links
        if named.search(f"{link['href']} {link['text']}")
    ]
    urls = [
        u for u in urls if company_key(u) == company_key(index_url) and u.rstrip("/") != index_url.rstrip("/")
    ]
    return min(urls, key=lambda u: len(urlsplit(u).path), default=None)


def _links(page) -> list[dict]:
    return page.evaluate(
        "() => [...document.querySelectorAll('a[href]')].slice(0, 600)"
        ".map(a => ({href: a.href, text: (a.innerText || '').trim()}))"
    )


def find_github_org(links: list[dict]) -> str | None:
    reserved = {"features", "about", "orgs", "sponsors", "login", "topics", "marketplace", "apps", "join"}
    for link in links:
        if m := re.match(
            r"https?://(?:www\.)?github\.com/(?:orgs/)?([A-Za-z0-9-]{1,39})(?:[/?#]|$)", link["href"]
        ):
            if m[1].lower() not in reserved:
                return m[1]
    return None


def _robots(url: str, proxy: str) -> RobotFileParser | None:
    parts = urlsplit(url)
    try:
        with requests.Session() as session:
            session.trust_env = False
            session.proxies = {"http": proxy, "https": proxy}
            session.headers["User-Agent"] = USER_AGENT
            response = session.get(f"{parts.scheme}://{parts.netloc}/robots.txt", timeout=8)
    except requests.RequestException:
        return None
    if response.status_code != 200 or "<html" in response.text[:500].lower():
        return None
    robots = RobotFileParser()
    robots.parse(response.text.splitlines())
    return robots


def _read(page, url: str, kind: str) -> Signal:
    if not is_public_host(urlsplit(url).hostname or ""):
        return Signal("website", "error", url, kind, "domain does not resolve to a public address")
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
        try:
            page.wait_for_load_state("networkidle", timeout=4_000)
        except BrowserTimeout:
            pass  # chat widgets and trackers often never go quiet
        final = page.url
        if not is_public_host(urlsplit(final).hostname or ""):
            return Signal("website", "blocked", url, kind, "redirected to a non-public address")
        text = page.evaluate(
            """() => [document.title,
                      document.querySelector('meta[name=description]')?.content || '',
                      document.body?.innerText || ''].join('\\n')"""
        )
    except BrowserTimeout:
        return Signal("website", "error", url, kind, "page timed out")
    except BrowserError as exc:
        return Signal("website", "error", url, kind, str(exc).splitlines()[0][:200])
    text = re.sub(r"[ \t\r\f\v\u00a0]+", " ", text)
    text = re.sub(r"\s*\n\s*", "\n", text).strip()
    code = response.status if response else 0
    if code in (401, 403, 429, 451) or (len(text) < 1500 and WALL.search(text)):
        return Signal("website", "blocked", final, kind, f"site refused automated access (HTTP {code})")
    if code >= 400:
        return Signal("website", "error", final, kind, f"HTTP {code}")
    if len(text) < 120:
        return Signal("website", "error", final, kind, "page has no readable text")
    return Signal("website", "ok", final, kind, text[:MAX_TEXT])


def open_browser(playwright, proxy: str):
    """Chromium that can only reach the network through the guard proxy, including for WebRTC."""
    return playwright.chromium.launch(
        proxy={"server": proxy}, args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
    )


def collect(website: str) -> tuple[list[Signal], str | None]:
    """Returns page signals and the GitHub organization the site links to, if any."""
    with GuardProxy() as guard:
        return _collect(website, guard.url)


def _collect(website: str, proxy: str) -> tuple[list[Signal], str | None]:
    deadline = time.monotonic() + TOTAL_BUDGET_SECONDS
    robots = _robots(website, proxy)

    def allowed(url: str) -> bool:
        return robots is None or robots.can_fetch(USER_AGENT, url)

    if not allowed(website):
        return [Signal("website", "blocked", website, "home", "robots.txt disallows this page")], None

    with sync_playwright() as p:
        browser = open_browser(p, proxy)
        try:
            page = browser.new_context(locale="en-US").new_page()
            page.route(
                "**/*",
                lambda route: (
                    route.abort()
                    if route.request.resource_type in ("image", "media", "font")
                    else route.continue_()
                ),
            )
            home = _read(page, website, "home")
            host = urlsplit(website).hostname or ""
            if home.status == "error" and not host.startswith("www."):
                retry = _read(page, website.replace(host, f"www.{host}", 1), "home")
                home = retry if retry.status == "ok" else home
            if home.status != "ok":
                return [home], None
            links = _links(page)
            signals, seen = [home], {home.url.rstrip("/")}

            def visit(kind: str, url: str) -> Signal | None:
                if time.monotonic() > deadline or not allowed(url) or url.rstrip("/") in seen:
                    return None
                signal = _read(page, url, kind)
                if signal.url.rstrip("/") in seen:  # a different link that led to the same page
                    return None
                seen.update({url.rstrip("/"), signal.url.rstrip("/")})
                signals.append(signal)
                return signal

            for kind, url in pick_pages(links, home.url):
                signal = visit(kind, url)
                # "Legal" is often only an index, so follow it one step to the real terms.
                if kind == "terms" and signal and signal.status == "ok" and not CLAUSES.search(signal.text):
                    if deeper := pick_terms(_links(page), signal.url):
                        visit("terms", deeper)
            return signals, find_github_org(links)
        finally:
            browser.close()
