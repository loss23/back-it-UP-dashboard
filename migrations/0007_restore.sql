CREATE TABLE restore_tests (
  id TEXT PRIMARY KEY, device_id TEXT NOT NULL, finished INTEGER NOT NULL, ok INTEGER NOT NULL,
  files INTEGER NOT NULL DEFAULT 0, compared INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX restore_tests_by_device ON restore_tests (device_id, finished DESC);
ALTER TABLE commands ADD COLUMN data TEXT NOT NULL DEFAULT '';  -- what a PC answered while someone looked through its backup; kept for an hour
ALTER TABLE devices ADD COLUMN warned TEXT NOT NULL DEFAULT ''; -- early warnings people were already told about, until they are over
