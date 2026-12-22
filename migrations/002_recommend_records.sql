-- 推荐记录、推荐结果和 agent 回传的最终整合结果。仅追加，不删除、不改名。
CREATE TABLE IF NOT EXISTS recommend_runs (
  id SERIAL PRIMARY KEY,
  scene TEXT NOT NULL,
  domain_id INTEGER REFERENCES domains(id),
  domain_name TEXT NOT NULL DEFAULT '',
  method TEXT NOT NULL DEFAULT '',
  guessed_domain TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT 'web',
  agent_name TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  item_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  submitted_at TEXT
);

CREATE TABLE IF NOT EXISTS recommend_results (
  id SERIAL PRIMARY KEY,
  run_id INTEGER NOT NULL REFERENCES recommend_runs(id),
  prompt_id INTEGER,
  rank INTEGER NOT NULL,
  title TEXT NOT NULL,
  domain_name TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  match INTEGER NOT NULL DEFAULT 0,
  score REAL NOT NULL DEFAULT 0,
  reasons TEXT NOT NULL DEFAULT '[]',
  content TEXT NOT NULL DEFAULT '',
  source TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS recommend_feedback (
  id SERIAL PRIMARY KEY,
  run_id INTEGER NOT NULL UNIQUE REFERENCES recommend_runs(id),
  prompt_id INTEGER,
  agent_name TEXT NOT NULL DEFAULT '',
  integrated_result TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_recommend_runs_created ON recommend_runs(created_at);
CREATE INDEX IF NOT EXISTS idx_recommend_results_run ON recommend_results(run_id, rank);
