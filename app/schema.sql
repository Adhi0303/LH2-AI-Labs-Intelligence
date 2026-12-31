CREATE TABLE IF NOT EXISTS companies (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_key      text NOT NULL UNIQUE,          -- registrable domain, never a row number
    name             text NOT NULL,
    website          text NOT NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    last_assessed_at timestamptz
);

CREATE TABLE IF NOT EXISTS runs (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    trigger      text NOT NULL,
    status       text NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed', 'expired')),
    requested_at timestamptz NOT NULL DEFAULT now(),
    started_at   timestamptz,
    heartbeat_at timestamptz,
    finished_at  timestamptz,
    counts       jsonb NOT NULL DEFAULT '{}',
    error        text
);
-- At most one queued or running run at a time.
CREATE UNIQUE INDEX IF NOT EXISTS one_active_run ON runs ((true)) WHERE status IN ('queued', 'running');

CREATE TABLE IF NOT EXISTS jobs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id      uuid NOT NULL REFERENCES companies (id),
    run_id          uuid REFERENCES runs (id),
    status          text NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'running', 'retry', 'done', 'failed')),
    attempts        int NOT NULL DEFAULT 0,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    lease_until     timestamptz,
    error           text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz
);
-- At most one active job per company, so overlapping triggers cannot duplicate work.
CREATE UNIQUE INDEX IF NOT EXISTS one_active_job ON jobs (company_id)
    WHERE status IN ('pending', 'running', 'retry');

CREATE TABLE IF NOT EXISTS signals (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id       uuid NOT NULL REFERENCES jobs (id),
    ref          text NOT NULL,
    source_type  text NOT NULL,
    kind         text NOT NULL DEFAULT '',
    status       text NOT NULL,
    url          text NOT NULL DEFAULT '',
    text         text NOT NULL DEFAULT '',
    published_at timestamptz,
    fetched_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS signals_job ON signals (job_id);

CREATE TABLE IF NOT EXISTS assessments (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    job_id     uuid NOT NULL UNIQUE REFERENCES jobs (id),
    company_id uuid NOT NULL REFERENCES companies (id),
    verdict    text NOT NULL,
    score      int NOT NULL,
    confidence int NOT NULL,
    domain     text NOT NULL,
    data_asset text NOT NULL,
    ownership  text NOT NULL,
    details    jsonb NOT NULL,
    model      text,                                -- null when no LLM call was needed
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS assessments_company ON assessments (company_id, created_at DESC);

-- Added after the first release. IF NOT EXISTS makes this file safe to run on every start.
ALTER TABLE companies ADD COLUMN IF NOT EXISTS submitted_at timestamptz;              -- typed into the website
ALTER TABLE companies ADD COLUMN IF NOT EXISTS sheet_pending boolean NOT NULL DEFAULT false;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS saved boolean NOT NULL DEFAULT true;     -- false until someone keeps it
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS claim_id uuid;                              -- changes on every claim
ALTER TABLE jobs ADD COLUMN IF NOT EXISTS started_at timestamptz;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS sheet_error text;
ALTER TABLE signals ADD COLUMN IF NOT EXISTS publisher text NOT NULL DEFAULT '';
