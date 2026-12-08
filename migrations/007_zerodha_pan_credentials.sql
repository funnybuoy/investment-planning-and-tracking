-- Stores each user's own PAN, needed as the decryption password for their
-- Zerodha contract-note PDF attachments (pipeline.py). Collected once in the
-- web onboarding flow (right after Gmail OAuth) instead of a single shared
-- ZERODHA_PAN env var, which only ever worked for one hardcoded user.
-- Mirrors gmail_credentials' encrypted-at-rest + per-user pattern exactly.
CREATE TABLE zerodha_pan_credentials (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    pan_encrypted TEXT NOT NULL,
    provided_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

GRANT ALL ON zerodha_pan_credentials TO investplan_app;
