ALTER TABLE corporate_actions DROP COLUMN isin_from;
ALTER TABLE corporate_actions RENAME COLUMN isin_to TO isin;
ALTER TABLE corporate_actions ADD CONSTRAINT corporate_actions_unique UNIQUE (user_id, source_document_id, isin);

CREATE TABLE corporate_action_cost_basis (
    isin TEXT PRIMARY KEY,
    pct NUMERIC NOT NULL,
    source_message_id TEXT NOT NULL
);
