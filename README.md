# LH2 Company Intelligence Agent

Add a company to a Google Sheet, or type it into the web app. The agent researches it using public sources, judges whether it could license data to LH2 AI Labs, and writes the verdict and its evidence back to the Sheet.

- **Live app:** https://lh2-company-intelligence.onrender.com (may take about a minute to wake up)
- **Google Sheet:** https://docs.google.com/spreadsheets/d/1jEJxqwpw6FC88KzvHkUIBwoIc0sd_WxFsotTs4bar-E/edit

## How to use it

1. **From the web app:** enter a company's name and website and press "Research company". The page follows the progress and links to the verdict. Press "Save to list" to keep the company: it joins the list and is added to the Sheet. Searches you do not save stay out of both.
2. **From the Sheet:** fill in `Company` and `Website` on an empty row, then press "Run now" in the web app or wait for the schedule.

"How to use this" in the web app explains the verdicts, scores and confidence.

## What "fit" means

> Is this organization a promising **data-licensing or research partner** for LH2 AI Labs?

LH2 licenses proprietary data for AI training in five areas: code, company operations, medical, audio, and finance/legal. So the agent judges each company as a possible **supplier of data**, not as a customer, and not by how famous it is.

The deciding question is usually not whether a company has data, but **whether it is allowed to license it**. The agent therefore reads each company's terms and privacy pages and quotes the clause that matters.

### Scoring

The LLM rates four dimensions from 0 to 3, for a total out of 12.

| Dimension | Question |
|---|---|
| Domain alignment | Does its core work match one of LH2's five areas? |
| Private data | Does it regularly generate data that is not public? |
| Uniqueness and scale | Is the data hard to recreate, and is its size stated? |
| Timing | Is there a dated event in the last 12 months that makes now a good time? |

**Ownership is a limit, not a score.** It is company-owned, customer-owned, mixed or unknown.

| Verdict | Rule (first match wins) |
|---|---|
| INSUFFICIENT EVIDENCE | Wrong or unreadable website without enough other sources, or confidence below 30 |
| LOW | No domain match, no private data, or a score below 6 |
| STRONG | Score of 9 or more, confidence of 60 or more, **and** a quoted right to the data |
| POTENTIAL | Everything else, including good companies whose data rights are unknown |

**Confidence (0-100)** measures the evidence, not the company. It never goes above 95, because public pages alone cannot prove a deal is possible. It rises with readable pages, independent publishers, verified quotes and recent dates. It falls with conflicting sources and rejected quotes. It is capped when ownership is unknown, when nothing independent supports the claims, or when the website may not belong to the company. Only news counts as independent, one point per publisher: the company's own website and GitHub do not, and reprints of the same story are dropped. The weights are a reasoned starting point and have not been calibrated against real partnership outcomes.

### How claims stay grounded

The LLM proposes ratings and quotes. Code makes the decision ([`app/judge.py`](app/judge.py)):

- Every quote must appear word for word in the stored source. If one does not, the LLM gets one chance to copy it correctly, without changing any rating. If it is still wrong, the claim is dropped.
- A dimension with no verified quote cannot score above 1.
- An ownership quote must actually be about ownership. "Hospitals use our product" proves nothing.
- A right to use data to improve the company's own service does **not** count as a right to license it, and neither does a refusal such as "we do not sell your data".
- Each claim is labelled FACT or INFERENCE, and missing facts are listed as unknowns.

## Architecture

```
Google Sheet <------------------------------+
    | read rows                             | write verdicts
    v                                       |
Worker (Docker, on a GitHub Actions runner)-+
    |  Playwright, news, GitHub -> LLM -> rule checks
    v
PostgreSQL (Neon): companies, runs, jobs, signals, assessments
    ^
    |
Web app (Docker, on Render): results page + API
    +-- "Run now" and "Research company" start the worker through the GitHub API
```

| Choice | Why |
|---|---|
| Worker on GitHub Actions, web app on Render | Chromium needs more memory than Render's free 512 MB |
| PostgreSQL as the job queue | Jobs survive restarts, without running Redis or Celery |
| Playwright | Many company sites need JavaScript, and it is the required real-browser signal |
| Gemini Flash-Lite, then Groq | Free models are often busy or rate limited, so there are two fallbacks |
| One LLM call, no agent framework | Easier to test and explain, and uses less free quota |
| Service account | Signs in to Google Sheets without anyone's personal login |
| The worker, not the web app, writes to the Sheet | The public website never holds the Google key |
| "Run now" and the form need no API key | Reviewers can use them straight away. Limits protect the free quota instead: one run at a time, a pause between runs, 20 new companies and 100 AI assessments a day |

### Signals

| Source | Method | Notes |
|---|---|---|
| Company website | **Playwright (real browser)** | Home, terms, privacy, about, product, careers. Follows robots.txt |
| News | Google News RSS | Dated headlines, excluding the company's own site |
| GitHub | REST API | Only if the company's website links to the account |

Only public pages are read. Logins, CAPTCHAs and bot walls are recorded as "blocked" and never bypassed.

## When things fail

| Problem | What happens |
|---|---|
| A website is down or blocks us | It is recorded, other sources continue, and confidence drops |
| One company crashes | Only that job fails, with up to 3 attempts. The batch continues, and the last good verdict stays |
| The LLM returns broken JSON | One repair attempt, then the next model |
| The LLM is rate limited | Next model, then the next run. This does not use up an attempt |
| The worker is killed | Its job lease expires and a later run picks the job up |
| A slow worker comes back after its job was taken over | Its result is refused, because every claim has its own ID |
| GitHub does not start a worker | The request is kept, the page says so, and the next scheduled run researches it |
| Writing to the Sheet fails | The verdict is safe in the database, the Sheet error is recorded separately, and the next run repairs the Sheet |
| A row is duplicated | It is marked DUPLICATE and researched once. Companies are matched by domain |
| Rows are sorted or edited | Every run compares the Sheet with the database and fixes differences |
| Two runs start together | A database constraint allows only one active run and one job per company |

Anyone can edit the Sheet or use the form, so their contents are treated as untrusted. All browser traffic goes through a small local proxy ([`app/guard.py`](app/guard.py)) that refuses internal network addresses, including through redirects, embedded content and DNS changes. Scraped text cannot run as a formula, and web text is passed to the LLM as evidence rather than instructions. The LLM has no tools, so an injected instruction cannot trigger an action.

## Running it

**Schedule:** [`pipeline.yml`](.github/workflows/pipeline.yml) is set to run every 15 minutes, but GitHub does not guarantee the timing, and automatic runs can be an hour or more apart. **On demand:** press "Run now" or call the API.

| Endpoint | Purpose |
|---|---|
| `POST /api/companies` | Research a company: `{"company": "...", "website": "..."}` |
| `POST /api/companies/{id}/save` | Add a researched company to the list and the Sheet |
| `POST /api/runs` | Start a run, or return the one already active |
| `GET /api/runs/{id}` | Run progress and job status |
| `GET /api/companies?verdict=STRONG` | Saved companies, with optional `verdict` and `domain` filters |
| `GET /api/companies/{id}` | Full assessment, evidence and sources |
| `GET /api/stats` | Totals, timings, models used, sources read, Sheet status |
| `GET /healthz` | App and database health |

A company is researched again after 7 days, after 1 day if evidence was insufficient, or when its name or website changes.

## Setup

You need Python 3.12, Docker, and free accounts with Google Cloud, Neon, Gemini, Groq, GitHub and Render.

1. Create a Google Sheet with `Company` and `Website` in the first row. The agent adds its own columns.
2. In Google Cloud, enable the Sheets API, create a service account and download its JSON key. Share the Sheet with the service account's email as Editor.
3. Copy `.env.example` to `.env`, fill it in, and save the key as `service-account.json`. Git ignores both files.
4. Run it:

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
playwright install --only-shell chromium
python -m app.worker            # one pipeline run
uvicorn app.web:app --reload    # web app on http://localhost:8000
```

**Deploying:** add these as GitHub Actions secrets: `DATABASE_URL`, `SHEET_ID`, `GEMINI_API_KEY`, `GROQ_API_KEY` and `GOOGLE_SERVICE_ACCOUNT_JSON` (the full contents of the key file). In Render, create a Blueprint from this repo and set `DATABASE_URL`, `SHEET_ID` and `GITHUB_DISPATCH_TOKEN`, a fine-grained GitHub token for this repo with **Actions: read and write**.

### Tests

```bash
docker run -d -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=test -e POSTGRES_DB=test postgres:17-alpine
pytest
```

Tests use a real PostgreSQL database with a fake Sheet, web and LLM, so they need no keys. One test opens a real browser to check that internal addresses stay unreachable. The rest cover poor fits, invented quotes, unknown and customer ownership, rate limits, crashes, restarts, simultaneous runs, website submissions and Sheet failures. [`ci.yml`](.github/workflows/ci.yml) runs them on every push and builds both images.

## Known limitations

- Terms pages show what a company says it may do. They are not legal clearance, and patient consent or privacy law can still prevent licensing.
- Results can differ between runs. The rules do not vary, but the LLM may rate differently or miss a key clause. In repeated tests, clear cases kept the same verdict, while two borderline companies (Postman and SpotDraft) moved between POTENTIAL and STRONG. Read the quoted clause before acting on a borderline verdict.
- News evidence is headlines only, and a common company name can still bring in unrelated stories.
- Some sites block cloud servers, which lowers confidence.
- The free web app sleeps when idle and takes about a minute to wake.

## What I would change next

1. Calibrate the scores against companies LH2 has actually approached.
2. Trigger a run from the Sheet itself as soon as a row is added.
3. Track changes to a company's terms, since a new data clause is a reason to get in touch.
4. Suggest new companies similar to the strongest ones.
