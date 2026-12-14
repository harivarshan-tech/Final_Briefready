-- BriefReady PostgreSQL Schema (Supabase / Neon Ready) — Tejaswini (Database & Hosting)
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS briefs (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  share_slug VARCHAR(24) UNIQUE NOT NULL,
  title VARCHAR(160) NOT NULL DEFAULT 'Untitled Project',
  project_type VARCHAR(48) DEFAULT 'website',
  status VARCHAR(32) NOT NULL DEFAULT 'Draft Audit',
  client_email VARCHAR(160) DEFAULT 'client@startup.in',
  owner_email VARCHAR(160) DEFAULT 'sanjay@briefready.dev',
  raw_text TEXT NOT NULL,
  scrubbed_text TEXT NOT NULL DEFAULT '',
  analysis_json JSONB NOT NULL,
  original_snapshot_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  edited_brief_md TEXT NOT NULL DEFAULT '',
  checklist_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  questions_json JSONB NOT NULL DEFAULT '[]'::jsonb,
  client_signoff_name VARCHAR(160) DEFAULT '',
  approved_at TIMESTAMPTZ NULL,
  created_at TIMESTAMPTZ DEFAULT NOW(),
  updated_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS telemetry_events (
  id BIGSERIAL PRIMARY KEY,
  brief_id UUID NULL REFERENCES briefs(id) ON DELETE SET NULL,
  latency_ms INTEGER NOT NULL,
  confirmed_count SMALLINT NOT NULL,
  unclear_count SMALLINT NOT NULL,
  missing_count SMALLINT NOT NULL,
  downgraded_quotes SMALLINT DEFAULT 0,
  pii_redacted SMALLINT DEFAULT 0,
  extraction_engine VARCHAR(64) DEFAULT 'gemini-2.5-flash',
  ephemeral_mode BOOLEAN DEFAULT TRUE,
  created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS user_sessions (
  session_token VARCHAR(128) PRIMARY KEY,
  email VARCHAR(160) NOT NULL,
  role VARCHAR(24) NOT NULL,
  display_name VARCHAR(120) NOT NULL,
  expires_at TIMESTAMPTZ NOT NULL,
  created_at TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_briefs_share_slug ON briefs(share_slug);
CREATE INDEX IF NOT EXISTS idx_briefs_updated_at ON briefs(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_telemetry_created_at ON telemetry_events(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_expires_at ON user_sessions(expires_at);
