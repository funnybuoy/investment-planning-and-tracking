from collections import Counter
from dataclasses import replace

import psycopg2

from investplan import db, gmail_client
from investplan.timing import mark
from ledger_parsers.bse_alerts import build_company_resolver, parse_bse_trade_alert
from ledger_parsers.corporate_actions.cdsl import dedupe_events, parse_demat_transactions_email

# Domain-level sender filters, not pinned to one exact subdomain/address —
# confirmed real that Zerodha has used multiple sending subdomains for the
# same report type (coinmailer.zerodha.net -> qmailer.zerodha.net for Coin
# specifically); a subdomain-pinned query silently stops matching the
# moment they switch again, with no error.
CDSL_QUERY = 'from:cdslindia.co.in subject:"Transactions In Your Demat Account"'
BSE_QUERY = 'from:bseindia.in subject:"Details of your BSE trade"'

# Hardcoded to you for now — same stage-1 scoping as pipeline.py.
USER_ID = 1


def _write_result(message_id, status, error_message, transactions):
    for attempt in range(2):
        try:
            conn = db.connect()
            db.record_source_document(
                conn, USER_ID, message_id, "bse_trade_alert", "bse_trade_alert",
                transactions[0].date if transactions else None,
                transactions[0].date if transactions else None,
                status, error_message,
            )
            if status == "parsed":
                db.delete_transactions_for_document(conn, USER_ID, message_id)
                db.insert_transactions(conn, USER_ID, transactions)
            conn.commit()
            conn.close()
            return
        except psycopg2.OperationalError:
            if attempt == 1:
                raise


def run(user_id=None, service=None, cdsl_events=None):
    global USER_ID
    if user_id is not None:
        USER_ID = user_id
    service = service or gmail_client.get_service()

    conn = db.connect()
    with conn.cursor() as cur:
        # Same aggregate-pool dedup as smallcase_pipeline.py — a BSE-segment
        # trade could in principle also show up in a regular contract note.
        cur.execute(
            "SELECT isin, date, side, quantity FROM transactions "
            "WHERE user_id = %s AND source_format != 'bse_trade_alert'",
            (USER_ID,),
        )
        existing_pool = Counter()
        for isin, date, side, quantity in cur.fetchall():
            existing_pool[(isin, date.isoformat(), side)] += float(quantity)
    conn.close()
    print(f"Loaded {sum(existing_pool.values())} existing contract-note share-units for dedup")

    if cdsl_events is None:
        cdsl_ids = gmail_client.search_all(service, CDSL_QUERY)
        print(f"Fetching {len(cdsl_ids)} CDSL emails to build the company-name resolver...")
        mark(f"START fetch {len(cdsl_ids)} CDSL emails")
        bodies, errors = gmail_client.get_message_bodies_parallel(service, cdsl_ids, max_workers=10)
        if errors:
            raise next(iter(errors.values()))
        cdsl_events = []
        for mid in cdsl_ids:
            _headers, plain, html = bodies[mid]
            cdsl_events.extend(parse_demat_transactions_email(html or plain or ""))
        mark("END   fetch CDSL emails")
        cdsl_events = dedupe_events(cdsl_events)
        print(f"  {len(cdsl_events)} CDSL events loaded (after deduplication)")
    else:
        print(f"Using {len(cdsl_events)} pre-fetched CDSL events (shared across pipelines)")

    resolve_isin = build_company_resolver(cdsl_events)

    alert_ids = gmail_client.search_all(service, BSE_QUERY)
    print(f"\nFound {len(alert_ids)} BSE trade alert emails")
    mark(f"START fetch {len(alert_ids)} BSE trade alert emails")
    bodies, fetch_errors = gmail_client.get_message_bodies_parallel(service, alert_ids, max_workers=10)

    total_transactions = 0
    total_duplicates = 0.0
    failures = []
    unresolved_companies = {}

    for i, mid in enumerate(alert_ids, 1):
        if mid in fetch_errors:
            _write_result(mid, "error", str(fetch_errors[mid]), [])
            failures.append((mid, str(fetch_errors[mid])))
            print(f"[{i}/{len(alert_ids)}] {mid}: ERROR — {fetch_errors[mid]}")
            continue
        try:
            headers, plain, html = bodies[mid]
            parsed, unresolved = parse_bse_trade_alert(html or plain or "", mid, resolve_isin)

            transactions = []
            duplicate_qty = 0.0
            for t in parsed:
                key = (t.isin, t.date, t.side)
                pool = existing_pool[key]
                if pool <= 0:
                    transactions.append(t)
                elif pool >= t.quantity:
                    existing_pool[key] = pool - t.quantity
                    duplicate_qty += t.quantity
                else:
                    existing_pool[key] = 0.0
                    duplicate_qty += pool
                    remainder = t.quantity - pool
                    transactions.append(replace(
                        t, quantity=remainder, net_amount=t.net_amount * (remainder / t.quantity),
                    ))

            _write_result(mid, "parsed", None, transactions)
            total_transactions += len(transactions)
            total_duplicates += duplicate_qty
            for company, date, qty, side, price in unresolved:
                unresolved_companies.setdefault(company, set()).add(mid)

            print(f"[{i}/{len(alert_ids)}] {mid}: {headers.get('Date')} — "
                  f"{len(transactions)} txns, {duplicate_qty:g} duplicate share-units, "
                  f"{len(unresolved)} unresolved")
        except Exception as e:
            _write_result(mid, "error", str(e), [])
            failures.append((mid, str(e)))
            print(f"[{i}/{len(alert_ids)}] {mid}: ERROR — {e}")

    mark("END   fetch BSE trade alert emails")

    print("\n=== SUMMARY ===")
    print(f"Total BSE alert emails: {len(alert_ids)}")
    print(f"Total transactions extracted: {total_transactions}")
    print(f"Duplicate share-units skipped (already had a contract note): {total_duplicates:g}")
    print(f"Failures: {len(failures)}")
    for mid, reason in failures:
        print(f"  - {mid}: {reason}")

    print(f"\nUnresolved companies (no ISIN found — not written, needs manual lookup): {len(unresolved_companies)}")
    for company, mids in sorted(unresolved_companies.items()):
        print(f"  - {company} (appears in {len(mids)} alert(s))")

    print(f"\nWritten to investplan Postgres DB (user_id={USER_ID})")


if __name__ == "__main__":
    run()
