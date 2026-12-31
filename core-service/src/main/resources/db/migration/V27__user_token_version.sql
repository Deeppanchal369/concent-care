-- V27__user_token_version.sql
-- Adds token_version to users so password changes, resets, and deactivations immediately invalidate prior JWTs.

ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version BIGINT NOT NULL DEFAULT 0;
