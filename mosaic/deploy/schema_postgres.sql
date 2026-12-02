-- PostgreSQL schema, hand-translated from app/schema.sql + migration 1. UNTESTED against a live server (none available when written).
-- Timestamps stay BIGINT epoch seconds and flags stay INTEGER so application SQL needs no semantic change.
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  email TEXT NOT NULL UNIQUE,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'user' CHECK (role IN ('user','admin')),
  plan TEXT NOT NULL DEFAULT 'free',
  plan_expires_at BIGINT,
  credits BIGINT NOT NULL DEFAULT 0 CHECK (credits >= 0),
  email_verified INTEGER NOT NULL DEFAULT 0,
  disabled INTEGER NOT NULL DEFAULT 0,
  credits_period_start BIGINT NOT NULL,
  created_at BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  csrf TEXT NOT NULL,
  expires_at BIGINT NOT NULL,
  created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS reset_tokens (
  token_hash TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires_at BIGINT NOT NULL,
  used INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projects_user ON projects(user_id);

CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
  title TEXT NOT NULL,
  starred INTEGER NOT NULL DEFAULT 0,
  created_at BIGINT NOT NULL,
  updated_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conv_user_updated ON conversations(user_id, updated_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL CHECK (role IN ('user','assistant','synthesis')),
  model TEXT,
  content TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'complete',
  group_id TEXT,
  selected INTEGER NOT NULL DEFAULT 0,
  created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id, created_at);

CREATE TABLE IF NOT EXISTS files (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  project_id TEXT REFERENCES projects(id) ON DELETE SET NULL,
  original_name TEXT NOT NULL,
  kind TEXT NOT NULL,
  storage_key TEXT NOT NULL UNIQUE,
  size BIGINT NOT NULL,
  created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_files_user ON files(user_id);

CREATE TABLE IF NOT EXISTS chunks (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  file_id TEXT NOT NULL REFERENCES files(id) ON DELETE CASCADE,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  idx BIGINT NOT NULL,
  text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks(file_id);

-- Append-only credit ledger. request_id + kind is unique => idempotent.
CREATE TABLE IF NOT EXISTS ledger (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  request_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('reserve','refund','grant','admin_adjust','period_reset')),
  amount BIGINT NOT NULL,
  model TEXT,
  status TEXT,
  note TEXT,
  created_at BIGINT NOT NULL,
  UNIQUE (request_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_ledger_user ON ledger(user_id, id DESC);

CREATE TABLE IF NOT EXISTS usage_events (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  request_id TEXT NOT NULL UNIQUE,
  model TEXT NOT NULL,
  credits BIGINT NOT NULL,
  status TEXT NOT NULL,
  input_tokens BIGINT,
  output_tokens BIGINT,
  error_code TEXT,
  latency_ms BIGINT,
  created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_user ON usage_events(user_id, id DESC);

CREATE TABLE IF NOT EXISTS model_settings (
  model_id TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS webhook_events (
  event_id TEXT PRIMARY KEY,
  received_at BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  actor_id TEXT,
  action TEXT NOT NULL,
  target TEXT,
  detail TEXT,
  created_at BIGINT NOT NULL
);

CREATE TABLE IF NOT EXISTS rate_hits (
  key TEXT NOT NULL,
  ts BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rate ON rate_hits(key, ts);

-- from migration 1
ALTER TABLE users ADD COLUMN IF NOT EXISTS email_canonical TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_canonical ON users(email_canonical);
CREATE TABLE IF NOT EXISTS email_tokens (
  token_hash TEXT PRIMARY KEY,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  purpose TEXT NOT NULL CHECK (purpose IN ('verify')),
  expires_at BIGINT NOT NULL,
  used INTEGER NOT NULL DEFAULT 0,
  created_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_tokens_user ON email_tokens(user_id, purpose);

-- from migration 2
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS archived INTEGER NOT NULL DEFAULT 0;

-- from migration 3
CREATE TABLE IF NOT EXISTS provider_calls (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  request_id TEXT NOT NULL, attempt INTEGER NOT NULL,
  user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  model TEXT NOT NULL, provider TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('ok','partial','failed','cancelled','timeout')),
  error_code TEXT,
  input_tokens BIGINT, cached_tokens BIGINT, output_tokens BIGINT, reasoning_tokens BIGINT,
  cost_micros BIGINT NOT NULL DEFAULT 0, cost_estimated INTEGER NOT NULL DEFAULT 0,
  pricing_version TEXT, price_tier TEXT, peak INTEGER NOT NULL DEFAULT 0,
  latency_ms INTEGER, created_at BIGINT NOT NULL,
  UNIQUE (request_id, attempt));
CREATE INDEX IF NOT EXISTS idx_calls_created ON provider_calls(created_at);
CREATE INDEX IF NOT EXISTS idx_calls_user ON provider_calls(user_id, created_at);
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS cached_tokens BIGINT;
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS reasoning_tokens BIGINT;
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS cost_micros BIGINT;
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS api_calls INTEGER;
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS cost_estimated INTEGER;

-- from migration 4
ALTER TABLE users ADD COLUMN IF NOT EXISTS plan_source TEXT;

-- migration 5: prompt-cache write tokens (billed above the plain input rate); NULL = unknown
ALTER TABLE provider_calls ADD COLUMN IF NOT EXISTS cache_write_tokens BIGINT;
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS cache_write_tokens BIGINT;

ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS credits_reserved BIGINT;
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS credits_needed BIGINT;
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS uncovered_micros BIGINT;
ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS est_input_tokens BIGINT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS prompt_cache INTEGER NOT NULL DEFAULT 1;
CREATE TABLE IF NOT EXISTS admin_mfa (user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, secret_enc TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0, recovery_hashes TEXT NOT NULL DEFAULT '[]', last_counter BIGINT NOT NULL DEFAULT -1, created_at BIGINT NOT NULL);

-- Deferred deletion of uploaded objects (mirrors app/schema.sql; PostgreSQL is not a supported production path, kept in sync for the schema test).
CREATE TABLE IF NOT EXISTS storage_tombstones (
  storage_key TEXT PRIMARY KEY,
  reason TEXT NOT NULL,
  created_at BIGINT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_tombstones_created ON storage_tombstones(created_at);

-- Profile data kept out of users (mirrors app/schema.sql; kept in sync for the schema test).
CREATE TABLE IF NOT EXISTS user_profiles (
  user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  full_name TEXT,
  google_sub TEXT UNIQUE,
  auth_provider TEXT NOT NULL DEFAULT 'password' CHECK (auth_provider IN ('password','google')),
  created_at BIGINT NOT NULL,
  updated_at BIGINT NOT NULL
);
