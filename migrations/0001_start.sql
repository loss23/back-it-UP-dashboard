CREATE TABLE devices (
  id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, name TEXT NOT NULL, client TEXT NOT NULL,
  os TEXT NOT NULL DEFAULT '', version TEXT NOT NULL DEFAULT '', info TEXT NOT NULL DEFAULT '{}',
  state TEXT NOT NULL DEFAULT 'idle', progress INTEGER NOT NULL DEFAULT 0,
  created INTEGER NOT NULL, last_seen INTEGER NOT NULL, overdue_alerted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE jobs (
  id TEXT PRIMARY KEY, device_id TEXT NOT NULL, finished INTEGER NOT NULL, status TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '', copied INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0, online_only INTEGER NOT NULL DEFAULT 0, seconds INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX jobs_by_device ON jobs (device_id, finished DESC);
CREATE INDEX jobs_by_time ON jobs (finished);
CREATE TABLE commands (
  id TEXT PRIMARY KEY, device_id TEXT NOT NULL, kind TEXT NOT NULL, args TEXT NOT NULL DEFAULT '{}',
  created INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending', message TEXT NOT NULL DEFAULT '',
  who TEXT NOT NULL DEFAULT ''
);
CREATE INDEX commands_by_device ON commands (device_id, status, created);
CREATE TABLE codes (
  id TEXT PRIMARY KEY, code_hash TEXT NOT NULL UNIQUE, client TEXT NOT NULL,
  created INTEGER NOT NULL, expires INTEGER NOT NULL, uses INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE users (
  id TEXT PRIMARY KEY, email TEXT NOT NULL UNIQUE COLLATE NOCASE, name TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('admin', 'tech', 'viewer')),
  client TEXT NOT NULL DEFAULT '',     -- empty means every client
  password TEXT NOT NULL DEFAULT '',   -- empty until the invite link is used
  disabled INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL, last_login INTEGER
);
CREATE TABLE invites (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE attempts (who TEXT NOT NULL, at INTEGER NOT NULL);
CREATE INDEX attempts_by_who ON attempts (who, at);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
