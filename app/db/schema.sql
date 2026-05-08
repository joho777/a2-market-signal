CREATE TABLE IF NOT EXISTS sources (
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  source_type TEXT NOT NULL,
  region TEXT,
  category TEXT,
  cadence TEXT,
  url TEXT NOT NULL,
  enabled BOOLEAN NOT NULL DEFAULT TRUE,
  requires_browser BOOLEAN NOT NULL DEFAULT FALSE,
  notes TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS raw_documents (
  id BIGSERIAL PRIMARY KEY,
  source_id INTEGER NOT NULL REFERENCES sources(id),
  url TEXT NOT NULL,
  title TEXT,
  raw_text TEXT,
  raw_html TEXT,
  raw_file_path TEXT,
  content_hash TEXT NOT NULL UNIQUE,
  status_code INTEGER,
  content_type TEXT,
  fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS document_relevance (
  id BIGSERIAL PRIMARY KEY,
  raw_document_id BIGINT NOT NULL REFERENCES raw_documents(id) ON DELETE CASCADE,
  is_relevant BOOLEAN NOT NULL,
  relevance_score REAL,
  reason TEXT,
  model_name TEXT NOT NULL,
  classified_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS extracted_facts (
  id BIGSERIAL PRIMARY KEY,
  raw_document_id BIGINT REFERENCES raw_documents(id) ON DELETE CASCADE,
  source_id INTEGER NOT NULL REFERENCES sources(id),
  source_url TEXT NOT NULL,
  fact_type TEXT NOT NULL,
  geography TEXT,
  metric_name TEXT,
  metric_value NUMERIC,
  metric_unit TEXT,
  observation_date DATE,
  effective_date DATE,
  source_quote TEXT,
  is_structured BOOLEAN NOT NULL DEFAULT FALSE,
  confidence REAL,
  model_name TEXT NOT NULL,
  extracted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS fact_verifications (
  id BIGSERIAL PRIMARY KEY,
  fact_id BIGINT NOT NULL REFERENCES extracted_facts(id) ON DELETE CASCADE,
  verified BOOLEAN NOT NULL,
  verifier_model TEXT NOT NULL,
  verifier_notes TEXT,
  verified_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS signals (
  id BIGSERIAL PRIMARY KEY,
  signal_type TEXT NOT NULL,
  geography TEXT,
  summary TEXT NOT NULL,
  supporting_fact_ids BIGINT[] NOT NULL,
  model_name TEXT NOT NULL,
  generated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS briefings (
  id BIGSERIAL PRIMARY KEY,
  briefing_date DATE NOT NULL UNIQUE,
  markdown TEXT NOT NULL,
  html TEXT,
  fact_ids BIGINT[] NOT NULL,
  signal_ids BIGINT[] NOT NULL,
  human_reviewed BOOLEAN NOT NULL DEFAULT FALSE,
  delivered BOOLEAN NOT NULL DEFAULT FALSE,
  generated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  delivered_at TIMESTAMPTZ,
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS pipeline_runs (
  id BIGSERIAL PRIMARY KEY,
  run_date DATE NOT NULL,
  stage TEXT NOT NULL,
  status TEXT NOT NULL,
  started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  finished_at TIMESTAMPTZ,
  error_message TEXT,
  metadata JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_raw_documents_source_id
  ON raw_documents(source_id);

CREATE INDEX IF NOT EXISTS idx_extracted_facts_source_id
  ON extracted_facts(source_id);

CREATE INDEX IF NOT EXISTS idx_extracted_facts_observation_date
  ON extracted_facts(observation_date);

CREATE INDEX IF NOT EXISTS idx_pipeline_runs_run_date_stage
  ON pipeline_runs(run_date, stage);
