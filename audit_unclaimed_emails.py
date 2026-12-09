"""
Finds any email from a known partner domain with no row at all in
source_documents — the backstop for the "a sender renamed their sending
subdomain/address, or a broad query's fetch got silently discarded as
non-actionable, with no error and no trace" failure mode. Confirmed real,
twice in one session: Zerodha's contract-note/Coin sender changing
subdomains (fixed by widening every query to domain level — see each
query's own comment), and separately, corporate_actions_pipeline's
zerodha-alerts/KFintech queries fetching real Allotment Report
confirmations and genuinely discarding them with zero record anywhere,
not even an error (fixed by making that pipeline record a source_documents
row for every message it touches, same as every other pipeline already did).

"Claimed" here means "has a source_documents row for this user" — not
"was matched by some pipeline's search query." The two used to be treated
as equivalent, but confirmed real that they aren't: a query can match a
message and then its result still gets silently discarded downstream,
same end effect as never finding it at all. Checking source_documents
instead reflects whether anything was actually *done* with the message —
the only two things that can prove a document was looked at are a 'parsed'
or 'error' status, or 'non_actionable' from the alert/KFintech pipeline
now — and it can't drift out of sync with the real pipelines the way a
copy of their queries could.

Run periodically (e.g. monthly) as a standalone check, not as part of
every ingestion — its own domain-wide queries are intentionally broader
(and noisier/slower) than anything a pipeline should run every time.

    python3 audit_unclaimed_emails.py [user_id]
"""
import sys

from investplan import db, gmail_client

USER_ID = 1
PARTNER_DOMAINS = ["zerodha.net", "zerodha.com", "cdslindia.co.in", "kfintech.com", "bseindia.in", "smallcase.com"]


def _claimed_ids(user_id) -> set[str]:
    conn = db.connect()
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM source_documents WHERE user_id = %s", (user_id,))
        ids = {row[0] for row in cur.fetchall()}
    conn.close()
    return ids


def run(user_id=None, service=None):
    global USER_ID
    if user_id is not None:
        USER_ID = user_id
    service = service or gmail_client.get_service()

    claimed_ids = _claimed_ids(USER_ID)
    print(f"{len(claimed_ids)} message ids have a source_documents row for user_id={USER_ID}\n")

    any_unclaimed = False
    for domain in PARTNER_DOMAINS:
        broad_ids = set(gmail_client.search_all(service, f"from:{domain}"))
        unclaimed = sorted(broad_ids - claimed_ids)
        print(f"{domain}: {len(broad_ids)} total, {len(unclaimed)} unclaimed")
        if not unclaimed:
            continue
        any_unclaimed = True
        bodies, errors = gmail_client.get_message_bodies_parallel(service, unclaimed, max_workers=10)
        for mid in unclaimed:
            if mid in errors:
                print(f"  {mid}: ERROR fetching — {errors[mid]}")
                continue
            headers, _plain, _html = bodies[mid]
            print(f"  {mid}: {headers.get('Date')} | {headers.get('From')} | {headers.get('Subject')}")
        print()

    if not any_unclaimed:
        print("\nNothing unclaimed — every email from a known partner domain has a source_documents row.")


if __name__ == "__main__":
    run(user_id=int(sys.argv[1]) if len(sys.argv) > 1 else None)
