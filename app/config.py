"""All settings come from environment variables (or a local .env file)."""

import json
import os

from dotenv import load_dotenv

load_dotenv()


def get(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def required(name: str) -> str:
    value = get(name)
    if not value:
        raise RuntimeError(f"Missing required setting: {name}")
    return value


def service_account_info() -> dict:
    """The key is an env var when deployed and a git-ignored file on a laptop."""
    raw = get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if raw:
        return json.loads(raw)
    with open(get("GOOGLE_SERVICE_ACCOUNT_FILE", "service-account.json"), encoding="utf-8") as f:
        return json.load(f)


GITHUB_REPO = get("GITHUB_REPO", "Adhi0303/LH2-AI-Labs-Intelligence")

MAX_COMPANIES_PER_RUN = int(get("MAX_COMPANIES_PER_RUN", "25"))
WORKER_THREADS = int(get("WORKER_THREADS", "3"))
DAILY_ASSESSMENT_LIMIT = int(get("DAILY_ASSESSMENT_LIMIT", "100"))
DAILY_SUBMISSION_LIMIT = int(get("DAILY_SUBMISSION_LIMIT", "20"))
MAX_ATTEMPTS = 3
LEASE_MINUTES = 10
RUN_COOLDOWN_SECONDS = 60
