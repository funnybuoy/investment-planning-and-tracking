from ledger_parsers.corporate_actions.cdsl import dedupe_events, parse_demat_transactions_email

from investplan import db, gmail_client

# Domain-level, not pinned to the exact services@ address — same
# defensive reasoning as every other pipeline's queries (see their own
# comments): a sender-pinned query silently stops matching the moment the
# exact address changes, with no error.
CDSL_QUERY = 'from:cdslindia.co.in subject:"Transactions In Your Demat Account"'


def fetch_cdsl_events(service, user_id: int):
    """
    Fetches, parses, and dedupes every CDSL demat-transaction email once,
    and records a source_documents row for every one of them.

    coin_pipeline, corporate_actions_pipeline, smallcase_pipeline, and
    bse_alerts_pipeline all need this same query's results; this is the
    one place that actually does it, called once per real ingestion
    (worker.py) or independently whenever a pipeline runs standalone with
    no pre-fetched cdsl_events — same function either way, not 4 separate
    copies of the same fetch+parse+dedupe logic.

    The source_documents row is the completeness fix: confirmed real via a
    Dec 2026 audit that a pure-equity CDSL event (already fully explained
    by its own contract note) is genuinely *used* here — it feeds the
    resolver-building and corporate-action cross-matching in every
    consuming pipeline — but, unlike every other document type, never got
    its own record unless it later happened to match a corporate action or
    get merged into a Coin document. That's not the same as being silently
    discarded (the zerodha.com alerts gap fixed earlier), but it meant an
    audit scanning for "was this email ever looked at" couldn't tell the
    two apart. status='parsed' when the email actually contained at least
    one transaction row; 'non_actionable' when the subject matched but
    nothing could be extracted (the subject match itself already makes
    this vanishingly rare, but it shouldn't look identical to never having
    been looked at).
    """
    message_ids = gmail_client.search_all(service, CDSL_QUERY)
    bodies, errors = gmail_client.get_message_bodies_parallel(service, message_ids, max_workers=10)
    if errors:
        raise next(iter(errors.values()))

    events = []
    rows_by_message = {}
    for mid in message_ids:
        _headers, plain, html = bodies[mid]
        parsed = parse_demat_transactions_email(html or plain or "")
        for event in parsed:
            event["message_id"] = mid
            events.append(event)
        rows_by_message[mid] = parsed

    conn = db.connect()
    for mid in message_ids:
        rows = rows_by_message[mid]
        if rows:
            dates = [e["event_datetime"].date() for e in rows]
            status = "parsed"
        else:
            dates = [None]
            status = "non_actionable"
        db.record_source_document(
            conn, user_id, mid, "cdsl_demat_transaction", None, min(dates), max(dates), status,
        )
    conn.commit()
    conn.close()

    return dedupe_events(events)
