import os

import psycopg2
import psycopg2.extras


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_env():
    with open(os.path.join(PROJECT_ROOT, ".env")) as f:
        for line in f:
            if "=" in line:
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k, v)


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
            raise ValueError(f"No Kite identity linked for user_id={user_id} — run kite_auth.login_and_sync() first")
        return row[0]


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
    with conn.cursor() as cur:
        cur.execute(
            """INSERT INTO gmail_credentials (user_id, refresh_token)
               VALUES (%s, %s)
               ON CONFLICT (user_id) DO UPDATE SET refresh_token = EXCLUDED.refresh_token, granted_at = now()""",
            (user_id, refresh_token),
        )
        conn.commit()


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
