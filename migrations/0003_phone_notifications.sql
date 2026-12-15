CREATE TABLE push_subs (
  endpoint TEXT PRIMARY KEY, user_id TEXT NOT NULL, p256dh TEXT NOT NULL, auth TEXT NOT NULL, created INTEGER NOT NULL
);
CREATE INDEX push_by_user ON push_subs (user_id);
