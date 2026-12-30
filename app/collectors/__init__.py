"""Runs every collector. One failing source becomes a recorded failure, never a crash."""

import logging

from app.collectors import github, news, website
from app.models import Signal

log = logging.getLogger(__name__)


def _guard(source_type: str, collect, url: str = ""):
    try:
        return collect()
    except Exception as exc:
        log.warning("%s collector failed: %s", source_type, type(exc).__name__)
        return [Signal(source_type, "error", url, "", f"source could not be read ({type(exc).__name__})")]


def collect_all(name: str, url: str, own_domain: str) -> list[Signal]:
    org = None

    def site():
        nonlocal org
        signals, org = website.collect(url)
        return signals

    signals = _guard("website", site, url)
    signals += _guard("news", lambda: news.collect(name, own_domain))
    signals += _guard("github", lambda: github.collect(org))
    for number, signal in enumerate(signals, 1):
        signal.ref = f"S{number}"
    return signals
