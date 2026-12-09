import os

import pdfplumber
import psycopg2

from investplan import db, gmail_client
from investplan.timing import timed_phase
from ledger_parsers.parsers.base import UnknownFormatError
from ledger_parsers.parsers.charges import parse_document_charges
from ledger_parsers.parsers.registry import parse_contract_note


def _build_query(client_code: str) -> str:
    # Domain-level sender filter, not an OR of the two specific subdomains
    # seen so far (reportsmailer.zerodha.net, then qmailer.zerodha.net) —
    # Zerodha has already changed this sending subdomain once; pinning to
    # any fixed list of subdomains just repeats that same failure mode the
    # next time it changes again, with no error.
    return f'subject:"Combined Equity Contract Note for {client_code}" from:zerodha.net'


RAW_DIR = "data/raw"
DEC_DIR = "data/decrypted"

# Hardcoded to you for now — Stage 1 is "master it on my own portfolio" before
# multi-user. This becomes a parameter once the pipeline runs per-user.
USER_ID = 1


def _load_env():
    # A .env file is a local-dev convenience, not a hard requirement — in
    # Docker (the track-wealthcompass worker), env vars come from the
    # container's own environment, and there's no .env file on disk at all.
    # Same fix as investplan/db.py's _load_env; this one is a separate copy
    # since pipeline.py predates that module. If ZERODHA_PAN genuinely isn't
    # set either way, os.environ["ZERODHA_PAN"] below raises a clear KeyError
    # instead of this masking it with a confusing FileNotFoundError.
    if not os.path.exists(".env"):
        return
    with open(".env") as f:
        for line in f:
            if "=" in line:
                k, v = line.strip().split("=", 1)
                os.environ.setdefault(k, v)


def _write_result(message_id, format_name, trade_date, status, error_message, transactions, charges):
    """
    Opens its own short-lived connection for this single document's write —
    deliberately not one shared connection for the whole run, since that
    proved fragile over a 67-document run against a remote VPS (hit a
    mid-run SSL/connection timeout). One retry on a dropped connection.
    """
    for attempt in range(2):
        try:
            conn = db.connect()
            db.record_source_document(
                conn, USER_ID, message_id, "contract_note", format_name,
                trade_date, trade_date, status, error_message,
            )
            if status == "parsed":
                db.delete_transactions_for_document(conn, USER_ID, message_id)
                db.insert_transactions(conn, USER_ID, transactions)
                if charges is not None:
                    db.insert_document_charges(conn, USER_ID, message_id, charges)
            conn.commit()
            conn.close()
            return
        except psycopg2.OperationalError:
            if attempt == 1:
                raise
            # one retry with a fresh connection


def run(user_id=None, service=None):
    global USER_ID
    if user_id is not None:
        USER_ID = user_id
    os.makedirs(RAW_DIR, exist_ok=True)
    os.makedirs(DEC_DIR, exist_ok=True)
    os.makedirs("unknown_formats", exist_ok=True)

    conn = db.connect()
    pan = db.get_zerodha_pan(conn, USER_ID)
    client_code = db.get_kite_client_code(conn, USER_ID)
    conn.close()
    if pan is None:
        # Local-dev fallback only — the real multi-user path is the DB row
        # above, collected once in the web onboarding flow right after
        # Gmail OAuth. Kept so existing local .env-based runs don't break.
        _load_env()
        pan = os.environ.get("ZERODHA_PAN")
    if pan is None:
        raise ValueError(
            f"No PAN on file for user_id={USER_ID} — contract notes can't be decrypted until "
            "the user provides it (web onboarding flow) or ZERODHA_PAN is set in .env (local dev)"
        )
    query = _build_query(client_code)

    service = service or gmail_client.get_service()
    message_ids = gmail_client.search_all(service, query)
    print(f"Found {len(message_ids)} contract note emails for client code {client_code}")

    total_transactions = 0
    format_counts = {}
    failures = []
    charges_missing = []

    with timed_phase(f"fetch + decrypt + parse {len(message_ids)} contract notes"):
        for i, message_id in enumerate(message_ids, 1):
            try:
                raw_path = gmail_client.download_pdf_attachment(service, message_id, RAW_DIR)
                dec_path = gmail_client.decrypt_pdf(raw_path, pan, DEC_DIR)

                with pdfplumber.open(dec_path) as pdf:
                    transactions, format_name = parse_contract_note(pdf, message_id, raw_path)
                    charges = parse_document_charges(pdf)

                trade_date = transactions[0].date if transactions else None
                _write_result(message_id, format_name, trade_date, "parsed", None, transactions, charges)
                if charges is None:
                    charges_missing.append(message_id)

                total_transactions += len(transactions)
                format_counts[format_name] = format_counts.get(format_name, 0) + 1
                print(f"[{i}/{len(message_ids)}] {message_id}: {len(transactions)} txns ({format_name})"
                      f"{' [no charges table found]' if charges is None else ''}")

            except UnknownFormatError:
                _write_result(message_id, None, None, "unknown_format", None, [], None)
                failures.append((message_id, "unknown_format"))
                print(f"[{i}/{len(message_ids)}] {message_id}: UNKNOWN FORMAT — saved to unknown_formats/")
            except Exception as e:
                _write_result(message_id, None, None, "error", str(e), [], None)
                failures.append((message_id, str(e)))
                print(f"[{i}/{len(message_ids)}] {message_id}: ERROR — {e}")

    print(f"\n=== SUMMARY ===")
    print(f"Total emails: {len(message_ids)}")
    print(f"Total transactions extracted: {total_transactions}")
    print(f"By format: {format_counts}")
    print(f"Failures: {len(failures)}")
    for mid, reason in failures:
        print(f"  - {mid}: {reason}")

    print(f"Documents with no charges table found: {len(charges_missing)}")
    for mid in charges_missing:
        print(f"  - {mid}")

    print(f"\nWritten to investplan Postgres DB (user_id={USER_ID})")


if __name__ == "__main__":
    run()
