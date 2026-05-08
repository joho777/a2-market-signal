# A2 Market Signal

## 1. Project Purpose

`a2-market-signal` is a daily fact-verification pipeline for an Ann Arbor real estate briefing.

The project exists to turn public-source market information into a short written briefing that is:

- quote-backed
- validation-aware
- fail-closed
- human-reviewable before delivery

The scope is intentionally narrow.

This project is for Ann Arbor real estate monitoring.

It uses public sources only.

### Public-source-only scraping rules

See the [source compliance guide](docs/source_compliance.md) for the full public-source-only scraping rules.

It does not rely on MLS data.

It does not rely on private portals.

It does not rely on paid feeds unless a later licensed integration is explicitly added and approved.

The governing rule for every later ticket is:

`no quote, no fact. no verified fact, no claim.`

That rule is not optional.

If a source cannot support a quote-backed extraction, the pipeline must drop the claim.

If a verifier cannot support the claim, the briefing must drop the claim.

If a stage errors in a fail-closed path, the pipeline must stop.

## 2. Architecture Diagram

The pipeline architecture is fixed at this foundation stage:

```text
public sources
  -> scrapers
  -> raw_documents (Postgres)
  -> local LLM (relevance + quote-backed extraction)
  -> extracted_facts
  -> deterministic validation
  -> GPT verifier (editor-in-chief)
  -> final briefing
```

Expanded view:

```text
public sources -> scrapers -> raw_documents (Postgres)
  -> local LLM (relevance + quote-backed extraction) -> extracted_facts
  -> deterministic validation
  -> GPT verifier (editor-in-chief) -> final briefing
```

The database schema in this phase provides the durable backbone for that flow:

- `sources`
- `raw_documents`
- `document_relevance`
- `extracted_facts`
- `fact_verifications`
- `signals`
- `briefings`
- `pipeline_runs`

Those tables are deliberately minimal.

They are intended to preserve provenance and support future tickets without weakening the fail-closed model.

## 3. Local Setup

Clone the repository and create the virtual environment:

```bash
git clone https://github.com/joho777/a2-market-signal.git
cd a2-market-signal
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create your local environment file:

```bash
cp .env.example .env
```

Edit `.env` and set real values where placeholders exist.

Start Postgres:

```bash
docker compose up -d
```

Apply the schema:

```bash
python -m app.db.init_db
```

Run the health check:

```bash
python check_pipeline.py
```

Expected outcome in this scaffold phase:

- imports should work
- schema application should work when Postgres is running
- health checks should report cleanly
- runner dry-runs should not crash

The current repo intentionally includes stubs for later tickets.

That means several pipeline stages are present but not implemented yet.

They should log and skip cleanly.

They should not silently fabricate data.

## 4. Environment Variable Reference

Every environment variable from `.env.example` is listed below.

| Variable | Purpose |
| --- | --- |
| `POSTGRES_USER` | Username for the local Postgres service used by the pipeline. |
| `POSTGRES_PASSWORD` | Password for the Postgres user. |
| `POSTGRES_DB` | Database name for the pipeline schema and run metadata. |
| `DATABASE_URL` | Full psycopg2 connection string used by application code. |
| `LOCAL_BASE_URL` | Base URL for the local OpenAI-compatible endpoint serving the extraction model. |
| `LOCAL_MODEL_NAME` | Model identifier for the local extraction and relevance model. |
| `LOCAL_API_KEY` | API key value for the local endpoint, even when the local server ignores it. |
| `OPENAI_API_KEY` | API key for the GPT verifier and final briefing editor role. |
| `OPENAI_BASE_URL` | Base URL for the OpenAI-compatible verifier endpoint. |
| `OPENAI_MODEL` | Model identifier used for verification and briefing generation. |
| `FRED_API_KEY` | API key for FRED access in later structured-data tickets. |
| `DELIVERY_EMAIL_TO` | Destination email address for briefing delivery in later delivery tickets. |
| `DELIVERY_EMAIL_FROM` | Sender email address for local or production delivery wiring. |
| `SMTP_HOST` | SMTP server hostname for delivery. |
| `SMTP_PORT` | SMTP server port for delivery. |
| `FAIL_CLOSED_ON_LLM_ERROR` | When `true`, an LLM-stage error fails the stage and stops the pipeline. |
| `FAIL_CLOSED_ON_NO_QUOTE` | When `true`, facts without supporting quotes must be rejected. |
| `FAIL_CLOSED_ON_VERIFIER_ERROR` | When `true`, verifier-stage errors stop the pipeline instead of degrading gracefully. |
| `REQUIRE_HUMAN_REVIEW` | When `true`, human review is required before delivery. |
| `LOG_DIR` | Directory for date-stamped stage and runner log files. |
| `BRIEFING_DIR` | Directory for generated briefing artifacts. |
| `TIMEZONE` | Local timezone used for run dates, daily logs, and briefing dates. |

Notes on placeholders:

- `OPENAI_API_KEY` ships as a placeholder and must be replaced before verifier usage.
- `FRED_API_KEY` ships as a placeholder because the FRED integration is not built in this phase.
- `LOCAL_API_KEY` may remain a dummy value if the local endpoint does not enforce authentication.

Notes on booleans:

- the project treats the fail-closed switches as operational policy flags
- production should keep them enabled unless there is a deliberate, documented exception

## 5. Running The Pipeline

Run the entire pipeline:

```bash
python run_daily.py
```

Run scraper-only stages:

```bash
python run_scrapers.py
```

Run one stage by name:

```bash
python run_daily.py --stage extract_facts
```

Run a dry-run:

```bash
python run_daily.py --dry-run
```

Run the health check:

```bash
python check_pipeline.py
```

Behavior of `run_daily.py` in this phase:

1. It defines the full ordered pipeline stage list now.
2. It records `pipeline_runs` rows when not in dry-run mode.
3. It stops immediately on stage failure.
4. It logs TODO-based skips for stages not yet implemented.

The defined stage order is:

1. `load_sources`
2. `scrape`
3. `classify_relevance`
4. `extract_facts`
5. `verify_facts`
6. `generate_signals`
7. `generate_briefing`
8. `deliver`

This stage order is part of the system contract.

Later tickets should extend implementations behind these stage names rather than inventing a different orchestration model.

## 6. Model Role Separation (Critical)

Two model roles exist in the architecture.

They are not interchangeable.

### Local LLM

The local model is the cheap, local-first worker.

It is responsible for:

- relevance classification
- quote-backed extraction
- first-pass signal support

It should only output facts that are explicitly supported by source text.

If it cannot produce a quote-backed extraction, that candidate fact must be dropped.

In this repository, the local model is expected to sit behind an OpenAI-compatible endpoint such as:

```text
LOCAL_BASE_URL=http://localhost:8090/v1
```

### GPT Verifier

The GPT model is the editor-in-chief and verifier.

It is responsible for:

- reviewing already extracted facts
- deciding whether the extracted claim is supportable
- writing the final briefing copy from already verified facts

It must not invent facts.

It must not operate directly on raw source material as a substitute for extraction provenance.

It must only work from facts that were already extracted and already quote-backed.

### Human Review

Human review remains in the loop by default.

`REQUIRE_HUMAN_REVIEW=true` is the safe default.

That means the pipeline is designed to pause before delivery unless a human has reviewed the generated briefing.

## 7. Fail-Closed Rules

These rules are hard requirements.

They are not aspirational.

They should shape every later implementation.

Rule 1:

- No quote -> no fact.

Rule 2:

- No verified fact -> no claim in the briefing.

Rule 3:

- LLM error -> stage fails and pipeline stops.

Rule 4:

- Verifier disagrees -> claim is dropped, not softened, not hedged, not half-kept.

Rule 5:

- Missing provenance -> downstream stage should not infer or reconstruct it.

Rule 6:

- Dry-run mode may skip writes, but it must never pretend an unverified claim is real output.

Operationally, fail-closed means:

- prefer stopping to guessing
- prefer dropping a weak claim to publishing it
- preserve evidence paths for every accepted fact

## 8. Public-Source-Only Scraping Rules (Hard)

The project is restricted to public sources.

That boundary is deliberate.

Allowed sources are things like:

- public agency websites
- public RSS feeds
- public HTML pages
- public PDFs
- public macroeconomic feeds such as FRED

Disallowed collection behavior includes:

- MLS scraping
- paywalled content scraping
- gated APIs without license or permission
- CAPTCHA bypass
- scraping private or login-required pages

Operational rules for scrapers:

- user-agent must clearly identify the project and include contact information
- robots.txt must be respected
- access patterns must be conservative
- provenance must be preserved in stored raw documents

If a source becomes gated later, the correct behavior is to remove or disable it.

The correct behavior is not to work around the gate.

## 9. Demo Definition

The demo target for this project is intentionally concrete.

The definition is:

- `run_daily.py --dry-run` produces a briefing markdown using fixture data
- a full run produces a real briefing from public sources
- delivery remains gated by human review before email send

Important phase note:

This scaffold phase does not add fixture data.

Fixture-backed demo behavior belongs to a later ticket.

In this phase, `--dry-run` is still required and implemented, but it prints the planned stages and cleanly exercises the orchestration path without writing database rows.

That is the correct scaffold behavior for now.

## 10. Troubleshooting

### Missing API keys

If required values are missing, `check_pipeline.py` reports which environment keys are absent.

Use `.env.example` as the source of truth for the required set.

### Local LLM unreachable

If the local model endpoint cannot be reached, verify:

```bash
curl "$LOCAL_BASE_URL/models"
```

If that fails:

- confirm the local server is running
- confirm the base URL is correct
- confirm the port is exposed

For offline development only, you may temporarily set:

```text
FAIL_CLOSED_ON_LLM_ERROR=false
```

That is not a production setting.

Production should fail closed.

### Postgres connection fails

If Postgres is not reachable:

```bash
docker compose ps
```

Then confirm:

- the `db` container is healthy
- port `5432` is available
- `DATABASE_URL` matches the running service

### Schema check fails

If the DB is reachable but `check_pipeline.py` reports missing tables:

```bash
python -m app.db.init_db
```

Then rerun:

```bash
python check_pipeline.py
```

### Logs are missing

The logger writes to both:

- stderr
- `data/logs/<name>-YYYY-MM-DD.log`

If no log files appear, verify that `LOG_DIR` points to a writable directory.

## Repository Layout

The scaffold created in this phase is:

```text
.
├── README.md
├── .env.example
├── .gitignore
├── docker-compose.yml
├── requirements.txt
├── run_daily.py
├── run_scrapers.py
├── check_pipeline.py
├── config/
├── app/
│   ├── db/
│   ├── scrapers/
│   ├── extractors/
│   ├── briefing/
│   ├── delivery/
│   └── utils/
└── data/
    ├── raw/
    ├── html/
    ├── pdfs/
    ├── logs/
    ├── briefings/
    └── verification/
```

The project intentionally separates:

- database code
- scraping code
- extraction code
- briefing code
- delivery code
- shared utilities

That keeps provenance, pipeline state, and operational concerns legible as the system grows.

## Current Phase Scope

This phase implements the foundation only.

Implemented now:

- repository scaffold
- environment template
- Postgres compose service
- idempotent schema
- DB init script
- logging utility
- timezone utility
- pipeline runner skeleton
- scraper runner wrapper
- health-check script

Explicitly not implemented now:

- real scrapers
- local LLM client code
- GPT verifier client code
- fixture data
- final briefing generation logic
- delivery integration

Those are later tickets.

The current stubs are expected to log TODO markers and skip cleanly rather than pretending the pipeline is fully live.

## Development Notes

`pipeline_runs` is the operational spine of orchestration.

Every non-dry-run stage should:

- open a run row with `started`
- finish with `success`, `failed`, or `skipped`
- stop the pipeline on `failed`

This creates a traceable execution history that later tickets can extend without changing the contract.

`raw_documents.content_hash` is unique by design.

That gives later ingestion code a safe deduplication primitive.

`briefings.briefing_date` is unique by design.

That supports one canonical briefing per day.

The logging utility writes both to file and stderr so local execution remains readable while preserving daily run artifacts.

The timezone utility uses `TIMEZONE` from the environment so scheduled runs behave according to Ann Arbor local time rather than machine default time.

## Safety Summary

This repository is not just an ETL scaffold.

It is a controlled publishing system.

The architecture and schema are set up to support a conservative editorial workflow:

- public inputs only
- evidence stored
- extraction constrained by quotes
- verification separated from extraction
- human review before delivery by default

If a later implementation weakens any of those guarantees, it is out of spec.
