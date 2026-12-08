-- Queue for the web onboarding flow: a row is inserted right after a new
-- user's OAuth callback completes, and a cron-polled worker (separate from
-- the CLI pipeline scripts) picks up 'pending' rows and runs all 5
-- pipelines for that user_id, moving the row through running -> done/error.
CREATE TABLE pending_ingestions (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'done', 'error')),
    error_message TEXT,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);

CREATE INDEX idx_pending_ingestions_status ON pending_ingestions (status);

-- Every other table grants these two roles explicitly; a new table doesn't
-- inherit that automatically and silently denies the app at runtime
-- otherwise (hit exactly this running the worker for the first time).
GRANT ALL ON pending_ingestions TO investplan_app, investplan_service;
GRANT ALL ON pending_ingestions_id_seq TO investplan_app, investplan_service;
