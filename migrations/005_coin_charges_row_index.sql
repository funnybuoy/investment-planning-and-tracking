TRUNCATE coin_transaction_charges;

ALTER TABLE coin_transaction_charges DROP CONSTRAINT coin_transaction_charges_pkey;
ALTER TABLE coin_transaction_charges ADD COLUMN row_index INTEGER NOT NULL;
ALTER TABLE coin_transaction_charges ADD PRIMARY KEY (user_id, source_document_id, row_index);
