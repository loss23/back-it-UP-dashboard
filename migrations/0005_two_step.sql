ALTER TABLE users ADD COLUMN totp TEXT NOT NULL DEFAULT '';            -- authenticator secret; empty means off
ALTER TABLE users ADD COLUMN totp_new TEXT NOT NULL DEFAULT '';        -- being set up, not confirmed yet
ALTER TABLE users ADD COLUMN totp_last INTEGER NOT NULL DEFAULT 0;     -- so a code cannot be used twice
ALTER TABLE users ADD COLUMN recovery TEXT NOT NULL DEFAULT '[]';      -- hashes of the unused recovery codes
