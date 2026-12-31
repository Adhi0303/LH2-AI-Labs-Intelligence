# LH2 Company Intelligence Agent

Give it a company name and website. It researches the company from public sources and answers one question: **could this company license data to LH2 AI Labs?**

- **Live app:** https://lh2-company-intelligence.onrender.com (may take a minute to wake up)
- **Google Sheet:** https://docs.google.com/spreadsheets/d/1jEJxqwpw6FC88KzvHkUIBwoIc0sd_WxFsotTs4bar-E/edit

## Why it helps

Finding data partners means reading websites, terms pages and news for every company. The hardest part is working out whether a company is even **allowed** to license its data.

This agent does that first pass. For each company it gives:

- a verdict, a score out of 12 and a confidence level
- the exact sentence from the company's terms that allows or blocks licensing, with a link
- the biggest risk, what is still unknown, and one question to ask them

The team can then spend its time on the companies worth contacting.

## How to use it

- **In the web app:** enter a name and website, press **Research company**, then **Save to list** to keep it.
- **In the Sheet:** fill in `Company` and `Website` on an empty row, then press **Run now** in the web app or wait for the schedule.

## How it works

1. **Collect.** Reads the company website in a real browser (Playwright), recent news (Google News) and GitHub, if the site links to it.
2. **Judge.** An AI model (Gemini, with Groq as backup) rates the evidence and quotes its sources.
3. **Check.** Code, not the AI, decides the verdict. Quotes that are not in the source are dropped.
4. **Save.** Results go to PostgreSQL and back to the Sheet.

```
Google Sheet <--> Worker (Docker on GitHub Actions) --> PostgreSQL (Neon)
                        ^                                    |
                        +---- starts it ---- Web app (Docker on Render)
```

## What "fit" means

> Is this organization a promising **data-licensing or research partner** for LH2 AI Labs?

The company is judged as a possible **supplier of data** in LH2's areas: code, company operations, medical, audio, and finance/legal. It is rated 0 to 3 on each of:

- match with those areas
- private data it generates
- how unique and large that data is
- timing (a relevant event in the last 12 months)

| Verdict | Rule |
|---|---|
| STRONG | Score 9 or more with a clear match and private data, confidence 60 or more, **and** a quoted right to the data |
| POTENTIAL | Worth a conversation, often because the data rights are unclear |
| LOW | No match, no private data, or a score below 6 |
| INSUFFICIENT EVIDENCE | Too little could be read to judge fairly |

A high score alone is never enough for STRONG. "We may use data to improve our service" and "we do not sell your data" do not count as a right to license it.

**Confidence (0 to 95)** measures the evidence, not the company. It rises with readable pages, independent news publishers, checked quotes and recent dates, and falls when sources conflict or ownership is unknown.

## Key choices

| Choice | Why |
|---|---|
| Worker on GitHub Actions, web app on Render | A real browser needs more memory than Render's free plan gives |
| PostgreSQL as the job queue | Jobs survive restarts without extra services |
| Rules in code, not in the prompt | Verdicts can be tested and explained |
| Two AI providers | Free models are often busy |

## When things fail

- A blocked or broken website is recorded, and confidence drops. Logins and CAPTCHAs are never bypassed.
- One failed company does not stop the others. It is retried, and its last good verdict is kept.
- If the Sheet cannot be written, results stay in the database and the next run fills them in.
- A stopped worker's job is picked up by a later run. Duplicate companies are researched once.
- Internal network addresses are refused, and web text is treated as evidence, never as instructions.

## Automation

| Workflow | What it does |
|---|---|
| [`ci.yml`](.github/workflows/ci.yml) | On every push: tests, lint and both Docker images |
| [`pipeline.yml`](.github/workflows/pipeline.yml) | Runs the research on a schedule or on request. It is set for every 15 minutes, but GitHub can leave an hour or more between runs |

On demand: `POST /api/runs`, `POST /api/companies` and `GET /api/companies`. All endpoints are listed at [`/docs`](https://lh2-company-intelligence.onrender.com/docs). To protect the free quotas, limits are 20 new companies from the web app and 100 AI assessments a day.

## Run it yourself

1. Create a Google Sheet with `Company` and `Website` in the first row.
2. Create a Google service account with the Sheets API enabled, and share the Sheet with it as Editor.
3. Copy `.env.example` to `.env`, fill it in, and save the key as `service-account.json`. Git ignores both.

```bash
pip install -r requirements-dev.txt
playwright install --only-shell chromium
python -m app.worker            # research the companies in the Sheet
uvicorn app.web:app --reload    # web app on http://localhost:8000
```

Tests need only a local PostgreSQL, no keys:

```bash
docker run -d -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=test -e POSTGRES_DB=test postgres:17-alpine
pytest
```

To deploy, add `DATABASE_URL`, `SHEET_ID`, `GEMINI_API_KEY`, `GROQ_API_KEY` and `GOOGLE_SERVICE_ACCOUNT_JSON` as GitHub Actions secrets. In Render, create a Blueprint from this repo and set `DATABASE_URL`, `SHEET_ID` and `GITHUB_DISPATCH_TOKEN`.

## Limitations

- Website terms are not legal clearance. Consent and privacy law can still prevent licensing.
- Results can change between runs, because the AI may rate differently. Read the quoted clause before acting.
- News evidence is headlines only, and common names can bring in unrelated stories.

**Next:** compare the scores with companies LH2 has actually approached, start a run as soon as a Sheet row is added, and watch for changes to companies' terms.
