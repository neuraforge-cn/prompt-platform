-- 提示词平台初始结构。仅追加，不删除、不改名。
CREATE TABLE IF NOT EXISTS domains (
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,
  description TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS prompts (
  id SERIAL PRIMARY KEY,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL DEFAULT '',
  license_note TEXT NOT NULL DEFAULT '',
  tags TEXT NOT NULL DEFAULT '',
  domain_id INTEGER REFERENCES domains(id),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  current_version INTEGER NOT NULL DEFAULT 1,
  usage_count INTEGER NOT NULL DEFAULT 0,
  rating_sum INTEGER NOT NULL DEFAULT 0,
  rating_count INTEGER NOT NULL DEFAULT 0,
  content_hash TEXT NOT NULL,
  origin TEXT NOT NULL DEFAULT 'manual',
  user_modified INTEGER NOT NULL DEFAULT 0,
  source_quality REAL NOT NULL DEFAULT 0.7
);

CREATE TABLE IF NOT EXISTS prompt_versions (
  id SERIAL PRIMARY KEY,
  prompt_id INTEGER NOT NULL REFERENCES prompts(id),
  version INTEGER NOT NULL,
  title TEXT NOT NULL,
  content TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE (prompt_id, version)
);

CREATE TABLE IF NOT EXISTS sources (
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL,
  url TEXT NOT NULL UNIQUE,
  source_type TEXT NOT NULL,
  license_note TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  quality REAL NOT NULL DEFAULT 0.7,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS collection_runs (
  id SERIAL PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  trigger TEXT NOT NULL,
  status TEXT NOT NULL,
  added INTEGER NOT NULL DEFAULT 0,
  updated INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0,
  failed_sources INTEGER NOT NULL DEFAULT 0,
  log_text TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS test_cases (
  id SERIAL PRIMARY KEY,
  prompt_id INTEGER REFERENCES prompts(id),
  domain_id INTEGER REFERENCES domains(id),
  name TEXT NOT NULL,
  input_text TEXT NOT NULL DEFAULT '',
  expected_notes TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evaluations (
  id SERIAL PRIMARY KEY,
  prompt_id INTEGER NOT NULL REFERENCES prompts(id),
  version INTEGER NOT NULL,
  method TEXT NOT NULL,
  relevance REAL NOT NULL,
  accuracy REAL NOT NULL,
  completeness REAL NOT NULL,
  clarity REAL NOT NULL,
  format_compliance REAL NOT NULL,
  overall REAL NOT NULL,
  rationale TEXT NOT NULL DEFAULT '',
  test_case_id INTEGER REFERENCES test_cases(id),
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_prompts_hash ON prompts(content_hash);
CREATE INDEX IF NOT EXISTS idx_prompts_domain ON prompts(domain_id);
CREATE INDEX IF NOT EXISTS idx_prompts_source_url ON prompts(source_url);
CREATE INDEX IF NOT EXISTS idx_versions_prompt ON prompt_versions(prompt_id);
CREATE INDEX IF NOT EXISTS idx_eval_prompt ON evaluations(prompt_id, version);
