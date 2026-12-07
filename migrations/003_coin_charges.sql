CREATE TABLE coin_transaction_charges (
    user_id INTEGER NOT NULL,
    source_document_id TEXT NOT NULL,
    stamp_duty NUMERIC,
    exit_load NUMERIC,
    stt NUMERIC,
    PRIMARY KEY (user_id, source_document_id),
    FOREIGN KEY (user_id, source_document_id) REFERENCES source_documents(user_id, id)
);
