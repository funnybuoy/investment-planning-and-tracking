from email.utils import parsedate_to_datetime

from investplan import db, gmail_client
from investplan.timing import timed_phase
from ledger_parsers.corporate_actions.cdsl import dedupe_events, parse_demat_transactions_email
from ledger_parsers.corporate_actions.kfintech_cost_basis import parse_cost_basis_email
from ledger_parsers.corporate_actions.matcher import build_corporate_actions
from ledger_parsers.corporate_actions.zerodha_alerts import classify_alert

# Domain-level sender filters, not pinned to one exact subdomain/address —
# confirmed real that Zerodha has used multiple sending subdomains for the
# same report type (coinmailer.zerodha.net -> qmailer.zerodha.net for Coin
# specifically); a subdomain-pinned query silently stops matching the
# moment they switch again, with no error.
CDSL_QUERY = 'from:cdslindia.co.in subject:"Transactions In Your Demat Account"'
ZERODHA_ALERTS_QUERY = "from:zerodha.com"
# Unfiltered "from:kfintech.com" alone matches 578 emails in this account
# (TDS notices, portfolio disclosures, etc.) to find just 1 real cost-basis
# notice — parse_cost_basis_email() itself only produces output when "Cost
# of Acquisition" appears in the body, so adding that phrase here is not a
# narrower heuristic, it's the exact same gate the parser already applies,
# just moved into Gmail's own full-text index instead of 577 wasted fetches
# (confirmed: both this query and a subject-only variant land on the exact
# same single message_id as the unfiltered scan's one real hit).
KFINTECH_QUERY = 'from:kfintech.com "Cost of Acquisition"'

# Hardcoded to you for now — same stage-1 scoping as pipeline.py.
USER_ID = 1


def _email_date(headers):
    return parsedate_to_datetime(headers["Date"]).date()


def _fetch_cdsl_events(service):
    message_ids = gmail_client.search_all(service, CDSL_QUERY)
    print(f"Found {len(message_ids)} CDSL demat-transaction emails")
    bodies, errors = gmail_client.get_message_bodies_parallel(service, message_ids, max_workers=10)
    if errors:
        raise next(iter(errors.values()))
    events = []
    for mid in message_ids:
        _headers, plain, html = bodies[mid]
        for event in parse_demat_transactions_email(html or plain or ""):
            event["message_id"] = mid
            events.append(event)
    deduped = dedupe_events(events)
    print(f"  {len(events)} individual debit/credit rows extracted "
          f"({len(events) - len(deduped)} exact duplicates removed)")
    return deduped


def _fetch_classifications(service):
    """
    Returns (classifications, all_dates) — all_dates is {message_id: date}
    for every email this query fetched, not just the actionable ones. Every
    other pipeline writes a source_documents row for every message it
    touches, success or failure, so an audit can trust "no row anywhere" to
    mean "genuinely never looked at" — this one previously only recorded
    the CDSL-side message_id of a matched corporate action, meaning every
    email this query fetched (actionable or not) left no trace of its own
    at all. Confirmed real: a real Allotment Report confirmation got pulled
    in by this domain-wide query, discarded as non-actionable by
    classify_alert, and was invisible to every audit for months.
    """
    message_ids = gmail_client.search_all(service, ZERODHA_ALERTS_QUERY)
    print(f"Found {len(message_ids)} Zerodha alert emails")
    bodies, errors = gmail_client.get_message_bodies_parallel(service, message_ids, max_workers=10)
    if errors:
        raise next(iter(errors.values()))
    classifications = []
    all_dates = {}
    for mid in message_ids:
        headers, plain, html = bodies[mid]
        all_dates[mid] = _email_date(headers)
        classification = classify_alert(headers.get("Subject", ""), html or plain or "")
        if classification:
            classification["message_id"] = mid
            classification["alert_date"] = all_dates[mid]
            classifications.append(classification)
    print(f"  {len(classifications)} were actionable corporate-action confirmations")
    return classifications, all_dates


def _fetch_cost_basis_entries(service):
    """Returns (entries, all_dates) — see _fetch_classifications' docstring
    for why every fetched message_id is returned, not just matched ones."""
    message_ids = gmail_client.search_all(service, KFINTECH_QUERY)
    print(f"Found {len(message_ids)} KFintech emails (scanning for cost-basis notices)")
    bodies, errors = gmail_client.get_message_bodies_parallel(service, message_ids, max_workers=10)
    if errors:
        raise next(iter(errors.values()))
    entries = []
    all_dates = {}
    for mid in message_ids:
        headers, plain, html = bodies[mid]
        all_dates[mid] = _email_date(headers)
        for entry in parse_cost_basis_email(plain or html or ""):
            entry["message_id"] = mid
            entries.append(entry)
    print(f"  {len(entries)} cost-basis allocation rows found")
    return entries, all_dates


def run(user_id=None, service=None, cdsl_events=None):
    global USER_ID
    if user_id is not None:
        USER_ID = user_id
    service = service or gmail_client.get_service()

    with timed_phase("fetch CDSL events"):
        if cdsl_events is None:
            cdsl_events = _fetch_cdsl_events(service)
        else:
            print(f"Using {len(cdsl_events)} pre-fetched CDSL events (shared across pipelines)")
    with timed_phase("fetch Zerodha alert classifications"):
        classifications, alert_dates = _fetch_classifications(service)
    with timed_phase("fetch KFintech cost-basis entries"):
        cost_basis_entries, kfintech_dates = _fetch_cost_basis_entries(service)

    conn = db.connect()
    transactions = db.get_transactions_for_user(conn, USER_ID)

    matched, unmatched, cost_basis_rows = build_corporate_actions(
        cdsl_events, classifications, transactions, cost_basis_entries
    )

    # corporate_actions has a composite FK to source_documents(user_id, id) —
    # record each referenced CDSL email before inserting rows against it.
    seen_docs = set()
    for row in matched:
        mid = row["source_message_id"]
        if mid not in seen_docs:
            db.record_source_document(
                conn, USER_ID, mid, "cdsl_demat_alert", None, row["date"], row["date"], "parsed",
            )
            seen_docs.add(mid)

    # Record every zerodha-alert and KFintech email fetched this run, not
    # just the ones that turned out actionable — the gap this closes is
    # real, not hypothetical: an Allotment Report confirmation pulled in by
    # ZERODHA_ALERTS_QUERY's domain-wide match, discarded as non-actionable
    # by classify_alert, left no trace anywhere before this. "non_actionable"
    # is a legitimate, expected outcome (most alerts/KFintech mail isn't a
    # corporate action or cost-basis notice) — distinct from "error", which
    # still means something unexpected went wrong.
    classified_mids = {c["message_id"] for c in classifications}
    for mid, alert_date in alert_dates.items():
        status = "parsed" if mid in classified_mids else "non_actionable"
        db.record_source_document(conn, USER_ID, mid, "zerodha_alert", None, alert_date, alert_date, status)

    cost_basis_mids = {e["message_id"] for e in cost_basis_entries}
    for mid, kfintech_date in kfintech_dates.items():
        status = "parsed" if mid in cost_basis_mids else "non_actionable"
        db.record_source_document(conn, USER_ID, mid, "kfintech_notice", None, kfintech_date, kfintech_date, status)

    db.insert_corporate_actions(conn, USER_ID, matched)
    db.insert_cost_basis(conn, cost_basis_rows)
    conn.commit()
    conn.close()

    print("\n=== SUMMARY ===")
    print(f"Matched corporate actions: {len(matched)}")
    for m in sorted(matched, key=lambda r: r["date"]):
        print(f"  {m['date']} {m['isin']} {m['action_type']:10s} {m['quantity_delta']:>8.1f}  {m['description']}")

    print(f"\nCost-basis allocations recorded: {len(cost_basis_rows)}")
    for c in cost_basis_rows:
        print(f"  {c['isin']}: {c['pct']}%")

    print(f"\nUnmatched CDSL events (flagged for manual review, not inserted): {len(unmatched)}")
    for u in sorted(unmatched, key=lambda e: e["event_datetime"]):
        print(f"  {u['event_datetime'].date()} {u['isin']} {u['side']:6s} {u['quantity']:>8.1f}  {u['company_name']}")


if __name__ == "__main__":
    run()
