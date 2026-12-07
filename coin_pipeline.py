import psycopg2

from investplan import db, gmail_client
from investplan.coin.parser import build_fund_resolver, parse_allotment_report, parse_redemption_report
from investplan.corporate_actions.cdsl import parse_demat_transactions_email

CDSL_QUERY = 'from:services@cdslindia.co.in subject:"Transactions In Your Demat Account"'
ALLOTMENT_QUERY = 'from:coinmailer.zerodha.net subject:"Allotment Report"'
REDEMPTION_QUERY = 'from:coinmailer.zerodha.net subject:"Redemption report"'

# Hardcoded to you for now — same stage-1 scoping as pipeline.py.
USER_ID = 1


def _write_result(message_id, document_type, status, error_message, transactions, charges_list):
    """
    One source document can carry several transactions (an Allotment/
    Redemption email can have more than one fund row) — all of a document's
    rows are written together, keyed by the same source_document_id.
    """
    for attempt in range(2):
        try:
            conn = db.connect()
            trade_date = transactions[0].date if transactions else None
            db.record_source_document(
                conn, USER_ID, message_id, document_type, document_type,
                trade_date, trade_date, status, error_message,
            )
            if status == "parsed":
                db.delete_transactions_for_document(conn, USER_ID, message_id)
                db.insert_transactions(conn, USER_ID, transactions)
                for row_index, (t, charges) in enumerate(zip(transactions, charges_list)):
                    db.insert_coin_charges(conn, USER_ID, message_id, row_index, t.isin, charges)
            conn.commit()
            conn.close()
            return
        except psycopg2.OperationalError:
            if attempt == 1:
                raise


def run():
    service = gmail_client.get_service()

    cdsl_ids = gmail_client.search_all(service, CDSL_QUERY)
    print(f"Fetching {len(cdsl_ids)} CDSL emails to build the fund resolver...")
    cdsl_events = []
    for i, mid in enumerate(cdsl_ids, 1):
        headers, plain, html = gmail_client.get_message_body(service, mid)
        cdsl_events.extend(parse_demat_transactions_email(html or plain or ""))
        if i % 50 == 0:
            print(f"  ...{i}/{len(cdsl_ids)}")
    print(f"  {len(cdsl_events)} CDSL events loaded")

    resolve_isin = build_fund_resolver(cdsl_events)

    total_transactions = 0
    failures = []
    unresolved_funds = {}  # fund name -> set of message_ids

    allotment_ids = gmail_client.search_all(service, ALLOTMENT_QUERY)
    print(f"\nFound {len(allotment_ids)} Allotment Report emails")
    for i, mid in enumerate(allotment_ids, 1):
        try:
            headers, plain, html = gmail_client.get_message_body(service, mid)
            transactions, charges_list, unresolved = parse_allotment_report(html or plain or "", mid, resolve_isin)
            _write_result(mid, "coin_allotment", "parsed", None, transactions, charges_list)
            total_transactions += len(transactions)
            for fund in unresolved:
                unresolved_funds.setdefault(fund, set()).add(mid)
            print(f"[allotment {i}/{len(allotment_ids)}] {mid}: {len(transactions)} txns, {len(unresolved)} unresolved")
        except Exception as e:
            _write_result(mid, "coin_allotment", "error", str(e), [], [])
            failures.append((mid, str(e)))
            print(f"[allotment {i}/{len(allotment_ids)}] {mid}: ERROR — {e}")

    redemption_ids = gmail_client.search_all(service, REDEMPTION_QUERY)
    print(f"\nFound {len(redemption_ids)} Redemption report emails")
    for i, mid in enumerate(redemption_ids, 1):
        try:
            headers, plain, html = gmail_client.get_message_body(service, mid)
            subject = headers.get("Subject", "")
            transactions, charges_list, unresolved = parse_redemption_report(
                subject, html or plain or "", mid, resolve_isin
            )
            _write_result(mid, "coin_redemption", "parsed", None, transactions, charges_list)
            total_transactions += len(transactions)
            for fund in unresolved:
                unresolved_funds.setdefault(fund, set()).add(mid)
            print(f"[redemption {i}/{len(redemption_ids)}] {mid}: {len(transactions)} txns, {len(unresolved)} unresolved")
        except Exception as e:
            _write_result(mid, "coin_redemption", "error", str(e), [], [])
            failures.append((mid, str(e)))
            print(f"[redemption {i}/{len(redemption_ids)}] {mid}: ERROR — {e}")

    print("\n=== SUMMARY ===")
    print(f"Allotment emails: {len(allotment_ids)}, Redemption emails: {len(redemption_ids)}")
    print(f"Total transactions extracted: {total_transactions}")
    print(f"Failures: {len(failures)}")
    for mid, reason in failures:
        print(f"  - {mid}: {reason}")

    print(f"\nUnresolved funds (no ISIN found — not written, needs manual lookup): {len(unresolved_funds)}")
    for fund, mids in sorted(unresolved_funds.items()):
        print(f"  - {fund} (appears in {len(mids)} email(s))")

    print(f"\nWritten to investplan Postgres DB (user_id={USER_ID})")


if __name__ == "__main__":
    run()
