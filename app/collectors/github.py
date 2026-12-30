"""Public engineering activity. Only used when the company's own site links to the account."""

import requests

from app import config
from app.models import Signal

API = "https://api.github.com"


def collect(org: str | None) -> list[Signal]:
    if not org:
        return [
            Signal("github", "not_found", "", "organization", "the website does not link to a GitHub account")
        ]
    headers = {"Accept": "application/vnd.github+json"}
    if token := config.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    profile = requests.get(f"{API}/users/{org}", headers=headers, timeout=15)
    if profile.status_code == 404:
        return [
            Signal("github", "not_found", f"https://github.com/{org}", "organization", "account not found")
        ]
    profile.raise_for_status()
    p = profile.json()
    repos = requests.get(
        f"{API}/users/{org}/repos", params={"sort": "pushed", "per_page": 8}, headers=headers, timeout=15
    )
    repos.raise_for_status()
    lines = [
        f"GitHub account {p['login']}: {p['public_repos']} public repositories, {p['followers']} followers, "
        f"created {p['created_at'][:10]}."
    ]
    for r in repos.json():
        lines.append(
            f"{r['name']}: {(r['description'] or 'no description')[:160]} "
            f"({r['stargazers_count']} stars, last pushed {(r['pushed_at'] or '')[:10]})"
        )
    return [Signal("github", "ok", p["html_url"], "organization", "\n".join(lines))]
