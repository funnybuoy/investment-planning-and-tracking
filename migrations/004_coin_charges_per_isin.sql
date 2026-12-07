-- Existing rows are already missing data (multi-fund emails silently
-- overwrote each other under the old per-document-only PK) and will be
-- fully rewritten by a pipeline re-run, so clear them rather than trying
-- to backfill a NULL isin.
TRUNCATE coin_transaction_charges;

ALTER TABLE coin_transaction_charges DROP CONSTRAINT coin_transaction_charges_pkey;
ALTER TABLE coin_transaction_charges ADD COLUMN isin TEXT NOT NULL;
ALTER TABLE coin_transaction_charges ADD PRIMARY KEY (user_id, source_document_id, isin);
