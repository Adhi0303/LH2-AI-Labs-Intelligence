import os

# Must happen before app.config is imported: tests never read the real .env or touch real services.
for name in (
    "DATABASE_URL",
    "SHEET_ID",
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "GITHUB_DISPATCH_TOKEN",
    "GITHUB_TOKEN",
):
    os.environ[name] = ""
os.environ.setdefault("TEST_DATABASE_URL", "postgresql://postgres:test@127.0.0.1:55432/test")

from datetime import UTC, datetime, timedelta  # noqa: E402

import pytest  # noqa: E402

from app import db  # noqa: E402
from app.models import Judgment, Signal  # noqa: E402

TERMS = "Customer retains all rights. The Company owns all recordings it collects in its own studies."
HOME = "We analyse 12 million ECG recordings from 3,000 hospitals. Our cardiologists label every recording."


def connect():
    return db.connect(os.environ["TEST_DATABASE_URL"])


@pytest.fixture
def conn():
    with connect() as c:
        c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        db.init(c)
        yield c


def make_signals(**overrides):
    recent = datetime.now(UTC) - timedelta(days=30)
    signals = [
        Signal("website", "ok", "https://acme.com/", "home", HOME, ref="S1"),
        Signal("website", "ok", "https://acme.com/terms", "terms", TERMS, ref="S2"),
        Signal(
            "news",
            "ok",
            "https://news.example/1",
            "headline",
            "Acme raises $20 million to expand",
            recent,
            publisher="news.example",
            ref="S3",
        ),
        Signal("github", "not_found", "", "organization", "no link", ref="S4"),
    ]
    return [s for s in signals if s.ref not in overrides.get("without", ())]


def claim(ref, quote, kind="FACT"):
    return {"signal_id": ref, "quote": quote, "statement": "A statement.", "type": kind}


def make_judgment(**changes) -> Judgment:
    ecg = claim("S1", "12 million ECG recordings")
    data = {
        "identity_match": "yes",
        "company_does": "ECG analysis",
        "domain": "Medical",
        "data_asset": "Labelled ECG recordings",
        "domain_alignment": {"rating": 3, "reason": "r", "claims": [ecg]},
        "private_data": {
            "rating": 3,
            "reason": "r",
            "claims": [claim("S1", "Our cardiologists label every recording")],
        },
        "uniqueness_scale": {"rating": 3, "reason": "r", "claims": [ecg]},
        "timing": {"rating": 2, "reason": "r", "claims": [claim("S3", "Acme raises $20 million")]},
        "ownership": {
            "classification": "COMPANY_OWNED",
            "reason": "r",
            "claim": claim("S2", "The Company owns all recordings it collects"),
        },
        "biggest_risk": "Consent",
        "unknowns": ["Consent scope"],
        "follow_up_question": "Does consent allow licensing?",
        "reasoning": "Because.",
    }
    return Judgment.model_validate(data | changes)
