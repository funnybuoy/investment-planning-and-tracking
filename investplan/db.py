import os

import psycopg2
import psycopg2.extras
from cryptography.fernet import Fernet


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_env():
    # A .env file is a local-dev convenience, not a hard requirement — in
    # Docker (e.g. the track-wealthcompass webapp/worker), env vars already
    # come from the container's own environment (docker-compose's env_file),
    # and there's no .env file on disk at all. setdefault() already makes
    # existing env vars win over the file when both are present; a missing
    # file should be the same as an empty one, not a crash.
    env_path = os.path.join(PROJECT_ROOT, ".env")
    if not os.path.exists(env_path):
        return
    with open(env_path) as f:
        for line in f:
            if "=" in line:
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k, v)


def _fernet() -> Fernet:
    # Encrypts gmail_credentials.refresh_token at rest — fine to skip while
    # the only row in that table is the account owner's own token, but a
    # real requirement the moment a second (real, non-owner) person's Gmail
    # refresh token lands in this database.
    _load_env()
    return Fernet(os.environ["GMAIL_TOKEN_ENCRYPTION_KEY"].encode())


def connect():
    _load_env()
    return psycopg2.connect(
        host=os.environ["INVESTPLAN_DB_HOST"],
        port=os.environ["INVESTPLAN_DB_PORT"],
        dbname=os.environ["INVESTPLAN_DB_NAME"],
        user=os.environ["INVESTPLAN_DB_APP_USER"],
        password=os.environ["INVESTPLAN_DB_APP_PASS"],
    )


def get_kite_client_code(conn, user_id: int) -> str:
    """
    Returns the user's Zerodha client code (UCC, e.g. "TD4969") as stored from
    their Kite login. This is account-specific — callers use it to build
    per-user Gmail search queries instead of hardcoding one account's code.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT provider_identifier FROM auth_identities WHERE user_id = %s AND provider = 'kite'",
            (user_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise ValueError(
                f"No Kite identity linked for user_id={user_id} — provide it via the web "
                "onboarding flow or run kite_auth.login_and_sync() (local CLI, your own account only)"
            )
        return row[0]


def upsert_kite_client_code(conn, user_id: int, client_code: str):
    """
    Links a self-reported Zerodha client code (UCC) to this user — not
    OAuth-verified the way upsert_identity's callers are (real Kite
    Connect login needs a paid developer subscription and, unlike
    Google's `state` parameter, has no way to pass back which of our
    users initiated it); just typed in by the user themselves, same trust
    level as PAN. Deliberately not ON CONFLICT on auth_identities'
    (provider, provider_identifier) unique constraint alone — that
    constraint has nothing to do with (user_id, provider), so if a user
    corrects an earlier typo, the stale row needs to be removed first, or
    get_kite_client_code could keep returning the old, wrong code.
    """
    with conn.cursor() as cur:
        cur.execute("DELETE FROM auth_identities WHERE user_id = %s AND provider = 'kite'", (user_id,))
        cur.execute(
            """INSERT INTO auth_identities (user_id, provider, provider_identifier, verified)
               VALUES (%s, 'kite', %s, false)
               ON CONFLICT (provider, provider_identifier) DO UPDATE SET user_id = EXCLUDED.user_id, linked_at = now()""",
            (user_id, client_code),
        )
        conn.commit()


def upsert_identity(conn, provider: str, provider_identifier: str, email: str, display_name: str):
    """
    Resolves a login from any provider to an internal user, handling account
    linking:
    - If this (provider, provider_identifier) is already linked, return its user.
    - Else if a user with this email already exists (e.g. signed up via a
      different provider first), link this identity to that existing user.
    - Else create a brand new user.

    Returns (user_id, created: bool, linked_existing: bool).
    """
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute(
            "SELECT user_id FROM auth_identities WHERE provider = %s AND provider_identifier = %s",
            (provider, provider_identifier),
        )
        row = cur.fetchone()
        if row:
            return row["user_id"], False, False

        cur.execute("SELECT id FROM users WHERE primary_email = %s", (email,))
        existing_user = cur.fetchone()

        if existing_user:
            user_id = existing_user["id"]
            linked_existing = True
        else:
            cur.execute(
                "INSERT INTO users (primary_email, display_name) VALUES (%s, %s) RETURNING id",
                (email, display_name),
            )
            user_id = cur.fetchone()["id"]
            linked_existing = False

        cur.execute(
            """INSERT INTO auth_identities (user_id, provider, provider_identifier, verified)
               VALUES (%s, %s, %s, true)""",
            (user_id, provider, provider_identifier),
        )
        conn.commit()
        return user_id, not linked_existing, linked_existing


def upsert_gmail_credentials(conn, user_id: int, refresh_token: str):
    encrypted = _fernet().encrypt(refresh_token.encode()).decode()
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO gmail_credentials (user_id, refresh_token)
               VALUES (%s, %s)
               ON CONFLICT (user_id) DO UPDATE SET refresh_token = EXCLUDED.refresh_token, granted_at = now()""",
            (user_id, encrypted),
        )
        conn.commit()


def get_gmail_refresh_token(conn, user_id: int) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT refresh_token FROM gmail_credentials WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
        if row is None:
            return None
        return _fernet().decrypt(row[0].encode()).decode()


def upsert_zerodha_pan(conn, user_id: int, pan: str):
    """
    Stores the PAN pipeline.py needs as the password to decrypt a user's
    Zerodha contract-note PDF attachments. Collected once in the web
    onboarding flow (right after Gmail OAuth) instead of the single shared
    ZERODHA_PAN env var this previously relied on, which only ever worked
    for one hardcoded user — mirrors upsert_gmail_credentials exactly
    (same Fernet-at-rest encryption, same per-user table shape).
    """
    encrypted = _fernet().encrypt(pan.encode()).decode()
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO zerodha_pan_credentials (user_id, pan_encrypted)
               VALUES (%s, %s)
               ON CONFLICT (user_id) DO UPDATE SET pan_encrypted = EXCLUDED.pan_encrypted, provided_at = now()""",
            (user_id, encrypted),
        )
        conn.commit()


def get_zerodha_pan(conn, user_id: int) -> str | None:
    with conn.cursor() as cur:
        cur.execute("SELECT pan_encrypted FROM zerodha_pan_credentials WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
        if row is None:
            return None
        return _fernet().decrypt(row[0].encode()).decode()


def enqueue_ingestion(conn, user_id: int) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO pending_ingestions (user_id) VALUES (%s) RETURNING id",
            (user_id,),
        )
        ingestion_id = cur.fetchone()[0]
        conn.commit()
        return ingestion_id


def claim_next_pending_ingestion(conn):
    """Atomically claims one pending row (FOR UPDATE SKIP LOCKED, so a second
    worker tick started before the first finishes can't double-claim it) and
    marks it running. Returns (ingestion_id, user_id) or None."""
    with conn.cursor() as cur:
        cur.execute(
            """SELECT id, user_id FROM pending_ingestions
               WHERE status = 'pending' ORDER BY requested_at LIMIT 1 FOR UPDATE SKIP LOCKED"""
        )
        row = cur.fetchone()
        if row is None:
            conn.commit()
            return None
        ingestion_id, user_id = row
        cur.execute(
            "UPDATE pending_ingestions SET status = 'running', started_at = now() WHERE id = %s",
            (ingestion_id,),
        )
        conn.commit()
        return ingestion_id, user_id


def finish_ingestion(conn, ingestion_id: int, status: str, error_message: str | None = None):
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE pending_ingestions SET status = %s, error_message = %s, finished_at = now() WHERE id = %s",
            (status, error_message, ingestion_id),
        )
        conn.commit()


def get_ingestion_status(conn, user_id: int) -> dict | None:
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute(
            "SELECT status, error_message, requested_at, finished_at FROM pending_ingestions "
            "WHERE user_id = %s ORDER BY requested_at DESC LIMIT 1",
            (user_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None


def record_source_document(conn, user_id, doc_id, document_type, format_detected, period_start, period_end, status, error_message=None):
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO source_documents
               (id, user_id, document_type, format_detected, period_start, period_end, status, error_message, processed_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now())
               ON CONFLICT (user_id, id) DO UPDATE SET
                   format_detected = EXCLUDED.format_detected,
                   period_start = EXCLUDED.period_start,
                   period_end = EXCLUDED.period_end,
                   status = EXCLUDED.status,
                   error_message = EXCLUDED.error_message,
                   processed_at = now()""",
            (doc_id, user_id, document_type, format_detected, period_start, period_end, status, error_message),
        )


def delete_transactions_for_document(conn, user_id, doc_id):
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM transactions WHERE user_id = %s AND source_document_id = %s",
            (user_id, doc_id),
        )


def insert_transactions(conn, user_id, transactions):
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO transactions
               (user_id, date, isin, symbol, side, quantity, price, net_amount, source_format, source_document_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            [(user_id, t.date, t.isin, t.symbol, t.side, t.quantity, t.price, t.net_amount, t.source_format, t.contract_note_id)
             for t in transactions],
        )


def insert_document_charges(conn, user_id, source_document_id, charges):
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO document_charges
               (user_id, source_document_id, stt, exchange_transaction_charges,
                sebi_turnover_fees, stamp_duty, cgst, sgst, igst, net_settlement_amount)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (user_id, source_document_id) DO UPDATE SET
                   stt = EXCLUDED.stt,
                   exchange_transaction_charges = EXCLUDED.exchange_transaction_charges,
                   sebi_turnover_fees = EXCLUDED.sebi_turnover_fees,
                   stamp_duty = EXCLUDED.stamp_duty,
                   cgst = EXCLUDED.cgst,
                   sgst = EXCLUDED.sgst,
                   igst = EXCLUDED.igst,
                   net_settlement_amount = EXCLUDED.net_settlement_amount""",
            (user_id, source_document_id, charges["stt"], charges["exchange_transaction_charges"],
             charges["sebi_turnover_fees"], charges["stamp_duty"], charges["cgst"], charges["sgst"],
             charges["igst"], charges["net_settlement_amount"]),
        )


def insert_coin_charges(conn, user_id, source_document_id, row_index, isin, charges):
    # Keyed per (document, row_index), not isin — confirmed necessary: a
    # single Allotment/Redemption email can carry several funds (isin alone
    # would suffice) but can also carry *two separate purchases of the same
    # fund* on the same day (e.g. a SIP plus a top-up), where isin repeats
    # and only row position disambiguates. A document-only key separately
    # confirmed to silently lose rows the same way.
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO coin_transaction_charges
               (user_id, source_document_id, row_index, isin, stamp_duty, exit_load, stt)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (user_id, source_document_id, row_index) DO UPDATE SET
                   isin = EXCLUDED.isin,
                   stamp_duty = EXCLUDED.stamp_duty,
                   exit_load = EXCLUDED.exit_load,
                   stt = EXCLUDED.stt""",
            (user_id, source_document_id, row_index, isin,
             charges["stamp_duty"], charges["exit_load"], charges["stt"]),
        )


def get_transactions_for_user(conn, user_id):
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("SELECT isin, date FROM transactions WHERE user_id = %s", (user_id,))
        return [dict(row) for row in cur.fetchall()]


def get_corporate_actions_for_user(conn, user_id):
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute(
            "SELECT isin, action_type, quantity_delta, description FROM corporate_actions WHERE user_id = %s",
            (user_id,),
        )
        return [dict(row) for row in cur.fetchall()]


def insert_corporate_actions(conn, user_id, rows):
    if not rows:
        return
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO corporate_actions
               (user_id, date, isin, action_type, quantity_delta, description, source_document_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (user_id, source_document_id, isin) DO UPDATE SET
                   date = EXCLUDED.date,
                   action_type = EXCLUDED.action_type,
                   quantity_delta = EXCLUDED.quantity_delta,
                   description = EXCLUDED.description""",
            [(user_id, r["date"], r["isin"], r["action_type"], r["quantity_delta"], r["description"], r["source_message_id"])
             for r in rows],
        )


def insert_cost_basis(conn, rows):
    if not rows:
        return
    with conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO corporate_action_cost_basis (isin, pct, source_message_id)
               VALUES (%s, %s, %s)
               ON CONFLICT (isin) DO UPDATE SET
                   pct = EXCLUDED.pct,
                   source_message_id = EXCLUDED.source_message_id""",
            [(r["isin"], r["pct"], r["source_message_id"]) for r in rows],
        )
