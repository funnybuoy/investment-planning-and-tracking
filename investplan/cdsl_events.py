from ledger_parsers.corporate_actions.cdsl import dedupe_events, parse_demat_transactions_email

from investplan import gmail_client

# Domain-level, not pinned to the exact services@ address — same
# defensive reasoning as every other pipeline's queries (see their own
# comments): a sender-pinned query silently stops matching the moment the
# exact address changes, with no error.
CDSL_QUERY = 'from:cdslindia.co.in subject:"Transactions In Your Demat Account"'


def fetch_cdsl_events(service):
    """
    Fetches, parses, and dedupes every CDSL demat-transaction email once.

    coin_pipeline, corporate_actions_pipeline, smallcase_pipeline, and
    bse_alerts_pipeline each independently run this exact same query through
    this exact same parse+dedupe step (confirmed by inspection) to build
    their own resolver or event list. Run back-to-back for one user as the
    worker does, that's ~314 CDSL emails fetched and reparsed 4 separate
    times instead of once. Calling this here and passing the result into
    each pipeline's run(cdsl_events=...) turns 4x redundant work into 1x;
    each pipeline still knows how to fetch this itself (for standalone/
    direct invocation) when no pre-fetched list is passed in.
    """
    message_ids = gmail_client.search_all(service, CDSL_QUERY)
    bodies, errors = gmail_client.get_message_bodies_parallel(service, message_ids, max_workers=10)
    if errors:
        raise next(iter(errors.values()))
    events = []
    for mid in message_ids:
        _headers, plain, html = bodies[mid]
        for event in parse_demat_transactions_email(html or plain or ""):
            event["message_id"] = mid
            events.append(event)
    return dedupe_events(events)
