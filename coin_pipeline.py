from datetime import datetime

import psycopg2

from investplan import cdsl_events as cdsl_events_mod
from investplan import db, gmail_client
from investplan.timing import timed_phase
from ledger_parsers.coin.parser import (
    build_fund_resolver,
    parse_allotment_report,
    parse_redemption_report,
    resolve_unresolved_by_folio,
    resolve_unresolved_by_quantity,
)
from ledger_parsers.models import Transaction

# CDSL_QUERY itself now lives only in investplan/cdsl_events.py — this
# file's own CDSL fetching always delegates there (see _fetch_cdsl_mf_events)
# rather than keeping a second copy of the same query string that could
# drift out of sync with it.
#
# Sender filters below are domain-level, not pinned to one exact subdomain —
# confirmed real that Zerodha has used at least two different Coin-sending
# subdomains (coinmailer.zerodha.net, then noreply-coin@qmailer.zerodha.net)
# for the same report type; a subdomain-pinned query silently stops
# matching the moment they switch, with no error. subject: stays the exact
# phrase match — that's the real discriminator between email types, not
# the sender subdomain.
# Allotment Report also arrives from alerts@mailer.zerodha.com — a
# different top-level domain, not just another .zerodha.net subdomain
# (confirmed real: 5 real allotments, Jan-Apr 2025, found only this way —
# every one of them was sitting as a price-unknown cdsl_only placeholder
# until this was added). Needs an explicit OR since .net and .com aren't
# the same domain for Gmail's from: matching the way subdomains are.
ALLOTMENT_QUERY = '(from:zerodha.net OR from:zerodha.com) subject:"Allotment Report"'
REDEMPTION_QUERY = 'from:zerodha.net subject:"Redemption report"'

# Hardcoded to you for now — same stage-1 scoping as pipeline.py.
USER_ID = 1

# CDSL's settlement date lags a Coin order's own trade date by a few days —
# same class of tolerance already proven necessary for equities (and for a
# weekend-spanning settlement specifically).
MATCH_WINDOW_DAYS = 5


def _write_result(message_id, document_type, status, error_message, transactions, charges_list):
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
                    if charges is not None:
                        db.insert_coin_charges(conn, USER_ID, message_id, row_index, t.isin, charges)
            conn.commit()
            conn.close()
            return
        except psycopg2.OperationalError:
            if attempt == 1:
                raise


def _fetch_cdsl_mf_events(service):
    """
    Standalone fallback (used only when run() isn't given a pre-fetched
    cdsl_events list) — delegates to the one shared fetch+parse+dedupe+
    record implementation instead of keeping its own duplicate copy, so
    there's exactly one place that writes the per-message source_documents
    completeness record.
    """
    deduped = cdsl_events_mod.fetch_cdsl_events(service, USER_ID)
    mf_events = [e for e in deduped if e["isin"].startswith("INF")]
    print(f"  {len(deduped)} CDSL events loaded; {len(mf_events)} are mutual-fund (INF-prefixed)")
    return mf_events, deduped  # deduped (all, unfiltered) needed to build the fund-name resolver


def _coin_net_by_isin(*per_docs):
    """
    BUY-minus-SELL net per isin, from Coin's own already-resolved
    allotment/redemption transactions only — deliberately not CDSL. CDSL
    turned out to have no DEBIT record at all for at least one real
    redemption in this account (mutual fund units aren't always tracked in
    demat form), so a CDSL-only net can't be trusted as a general
    completeness signal the way it is for equities. Coin's own records are
    self-contained: a redemption that sells more than Coin's own allotments
    ever bought for that isin is an internal contradiction regardless of
    what CDSL does or doesn't show — see resolve_unresolved_by_folio's
    negative-balance fallback.
    """
    net = {}
    for per_doc in per_docs:
        for _mid, (transactions, _charges) in per_doc.items():
            for t in transactions:
                delta = t.quantity if t.side == "BUY" else -t.quantity
                net[t.isin] = net.get(t.isin, 0.0) + delta
    return net


def _fetch_coin_allotments(service, resolve_isin, isin_tokens, date_range_by_isin, redemption_per_doc,
                            cdsl_credit_lots_by_isin):
    """Three-pass: resolve by fund name first, then retry failures via
    folio_no, then by exact CDSL quantity match (see
    resolve_unresolved_by_quantity — catches an AMC being inconsistent
    about a qualifier word across its own emails, which no amount of
    name/folio tuning can fix since the problem is the input text itself)."""
    ids = gmail_client.search_all(service, ALLOTMENT_QUERY)
    print(f"\nFound {len(ids)} Allotment Report emails")
    bodies, fetch_errors = gmail_client.get_message_bodies_parallel(service, ids, max_workers=10)

    per_doc = {}  # message_id -> (transactions, charges_list)
    folio_to_isins = {}  # folio_no -> set of isins seen under it (can be >1 — see parser docstring)
    pending_unresolved = []  # (message_id, unresolved_row)
    failures = []

    for i, mid in enumerate(ids, 1):
        if mid in fetch_errors:
            failures.append((mid, str(fetch_errors[mid])))
            print(f"[allotment {i}/{len(ids)}] {mid}: ERROR — {fetch_errors[mid]}")
            continue
        try:
            headers, plain, html = bodies[mid]
            transactions, charges_list, unresolved, resolved_folios = parse_allotment_report(
                html or plain or "", mid, resolve_isin
            )
            per_doc[mid] = (transactions, charges_list)
            for folio_no, isin in resolved_folios:
                folio_to_isins.setdefault(folio_no, set()).add(isin)
            for row in unresolved:
                pending_unresolved.append((mid, row))
            print(f"[allotment {i}/{len(ids)}] {mid}: {len(transactions)} resolved, {len(unresolved)} pending")
        except Exception as e:
            failures.append((mid, str(e)))
            print(f"[allotment {i}/{len(ids)}] {mid}: ERROR — {e}")

    # Built from everything resolved so far (this pass's own allotments plus
    # the already-fetched redemptions) — used only as a last-resort tiebreak
    # below, after token+date disambiguation has already failed.
    coin_net_by_isin = _coin_net_by_isin(per_doc, redemption_per_doc)

    after_folio = []
    for mid, row in pending_unresolved:
        t, charges = resolve_unresolved_by_folio(
            row, mid, folio_to_isins, isin_tokens, date_range_by_isin, coin_net_by_isin,
        )
        if t is None:
            after_folio.append((mid, row))
            continue
        txns, charges_list = per_doc.setdefault(mid, ([], []))
        txns.append(t)
        charges_list.append(charges)
    if pending_unresolved:
        print(f"\nFolio-based second pass: resolved {len(pending_unresolved) - len(after_folio)}"
              f" of {len(pending_unresolved)} previously-unresolved allotment rows")

    still_unresolved = []
    for mid, row in after_folio:
        isin = resolve_unresolved_by_quantity(row["units"], row["date"], cdsl_credit_lots_by_isin)
        if isin is None:
            still_unresolved.append(row["fund_name"])
            continue
        t = Transaction(
            date=row["date"], isin=isin, symbol=row["fund_name"], side="BUY",
            quantity=row["units"], price=row["nav"], net_amount=-row["amount"],
            source_format="coin_allotment", contract_note_id=mid,
        )
        charges = {"stamp_duty": row["stamp_duty"], "exit_load": None, "stt": None}
        txns, charges_list = per_doc.setdefault(mid, ([], []))
        txns.append(t)
        charges_list.append(charges)
    if after_folio:
        print(f"Quantity-based third pass: resolved {len(after_folio) - len(still_unresolved)}"
              f" of {len(after_folio)} still-unresolved allotment rows")

    return per_doc, still_unresolved, failures


def _fetch_coin_redemptions(service, resolve_isin, cdsl_debit_lots_by_isin):
    """Two-pass: resolve by fund name first, then by exact CDSL quantity
    match (see resolve_unresolved_by_quantity) — redemption reports never
    include a folio number, so there's no folio-based second pass here the
    way there is for allotments; this is this format's only fallback."""
    ids = gmail_client.search_all(service, REDEMPTION_QUERY)
    print(f"\nFound {len(ids)} Redemption report emails")
    bodies, fetch_errors = gmail_client.get_message_bodies_parallel(service, ids, max_workers=10)

    per_doc = {}
    pending_unresolved = []  # (message_id, unresolved_row)
    failures = []

    for i, mid in enumerate(ids, 1):
        if mid in fetch_errors:
            failures.append((mid, str(fetch_errors[mid])))
            print(f"[redemption {i}/{len(ids)}] {mid}: ERROR — {fetch_errors[mid]}")
            continue
        try:
            headers, plain, html = bodies[mid]
            subject = headers.get("Subject", "")
            transactions, charges_list, unresolved = parse_redemption_report(
                subject, html or plain or "", mid, resolve_isin
            )
            per_doc[mid] = (transactions, charges_list)
            for row in unresolved:
                pending_unresolved.append((mid, row))
            print(f"[redemption {i}/{len(ids)}] {mid}: {len(transactions)} resolved, {len(unresolved)} unresolved")
        except Exception as e:
            failures.append((mid, str(e)))
            print(f"[redemption {i}/{len(ids)}] {mid}: ERROR — {e}")

    unresolved_funds = []
    for mid, row in pending_unresolved:
        isin = resolve_unresolved_by_quantity(row["units"], row["date"], cdsl_debit_lots_by_isin)
        if isin is None:
            unresolved_funds.append(row["fund_name"])
            continue
        t = Transaction(
            date=row["date"], isin=isin, symbol=row["fund_name"], side="SELL",
            quantity=row["units"], price=row["nav"], net_amount=row["amount"],
            source_format="coin_redemption", contract_note_id=mid,
        )
        charges = {"stamp_duty": None, "exit_load": row["exit_load"], "stt": row["stt"]}
        txns, charges_list = per_doc.setdefault(mid, ([], []))
        txns.append(t)
        charges_list.append(charges)
    if pending_unresolved:
        print(f"\nQuantity-based second pass: resolved {len(pending_unresolved) - len(unresolved_funds)}"
              f" of {len(pending_unresolved)} previously-unresolved redemption rows")

    return per_doc, unresolved_funds, failures


def _load_existing_pool(conn, user_id):
    """
    Every transaction already on file from a pipeline OTHER than this one
    (contract notes, smallcase orders, BSE alerts) or from Coin's own prior
    runs — explicitly excluding this function's own 'cdsl_only' output,
    which is exactly the artifact _merge_cdsl_and_coin needs to avoid
    recreating. Needed because some exchange-traded ETFs (GOLDBEES,
    JUNIORBEES, LIQUIDCASE — confirmed real in this account) carry an
    INF-prefixed ISIN under India's "ETFs are structured as mutual-fund
    schemes" convention, the same prefix _fetch_cdsl_mf_events uses to
    decide a CDSL event is a genuine Coin-purchased fund. Their real trades
    go through a normal contract note, never Coin, so without this pool
    their CDSL demat event finds no Coin match and gets written AGAIN as a
    separate cdsl_only row — double-counting a trade already correctly
    recorded elsewhere (confirmed real: all three net to exactly 0 once
    their duplicate cdsl_only rows are excluded).
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT isin, date, side, quantity FROM transactions "
            "WHERE user_id = %s AND source_format NOT IN ('coin_allotment', 'coin_redemption', 'cdsl_only')",
            (user_id,),
        )
        pool = {}
        for isin, date, side, quantity in cur.fetchall():
            pool.setdefault((isin, side), []).append([date, float(quantity)])
    for lots in pool.values():
        lots.sort(key=lambda lot: lot[0])
    return pool


def _merge_cdsl_and_coin(cdsl_mf_events, coin_per_doc, existing_pool):
    """
    CDSL is the primary quantity ledger (fires for every unit movement
    regardless of channel); Coin's Allotment/Redemption emails supply price
    and charges. For each Coin transaction, look for a CDSL event at the same
    (isin, side) within MATCH_WINDOW_DAYS whose quantity still has enough
    remaining in its pool — if found, that Coin row's price/charges attach to
    it and the CDSL quantity is consumed; if not, a second pass tries the
    SUM of every still-unmatched same-day (isin, side) Coin row against one
    CDSL lot (see below) before concluding the Coin row represents units
    CDSL has no record of at all (confirmed real: an account's very
    earliest purchases can predate reliable CDSL coverage) and keeping it
    as its own ledger entry. CDSL quantity left unconsumed at the end is
    first offered to `existing_pool` (see _load_existing_pool) — a trade
    some other pipeline already recorded — before becoming its own
    price-unknown entry (source_format='cdsl_only') rather than being
    dropped or guessed at.
    """
    # pool: (isin, side) -> list of [date, quantity_remaining, message_id], oldest first.
    # Normalize CDSL's CREDIT/DEBIT to Coin's BUY/SELL so the two line up.
    side_map = {"CREDIT": "BUY", "DEBIT": "SELL"}
    pool = {}
    for e in cdsl_mf_events:
        key = (e["isin"], side_map[e["side"]])
        pool.setdefault(key, []).append([e["event_datetime"].date(), e["quantity"], e["message_id"]])
    for lots in pool.values():
        lots.sort(key=lambda lot: lot[0])

    # Flattened [message_id, transaction, charges, date, matched] rows, not
    # grouped by document yet — a second pass below needs to regroup these
    # by (isin, side, date) across documents, not just match one at a time
    # within each.
    all_coin = []
    for mid, (transactions, charges_list) in coin_per_doc.items():
        for t, charges in zip(transactions, charges_list):
            all_coin.append([mid, t, charges, datetime.strptime(t.date, "%Y-%m-%d").date(), False])

    # Pass 1: exact 1:1 match, as before.
    for row in all_coin:
        _mid, t, _charges, t_date, _matched = row
        for lot in pool.get((t.isin, t.side), []):
            lot_date, remaining, _cdsl_mid = lot
            if remaining <= 0:
                continue
            if abs((lot_date - t_date).days) <= MATCH_WINDOW_DAYS and abs(remaining - t.quantity) < 0.01:
                lot[1] = 0.0  # fully consumed by this Coin row
                row[4] = True
                break

    # Pass 2: an Allotment Report sometimes splits one real purchase across
    # several same-day rows (e.g. two separate orders settling together),
    # which CDSL reports as a single combined credit — no individual row's
    # quantity then matches any CDSL lot 1:1, even though their SUM does.
    # Confirmed real: Mirae Asset Emerging Bluechip Fund's entire reported
    # holding (687.609 units, across 10 separate dates) turned out to be
    # exactly this — every group's rows summed to precisely the one CDSL
    # lot neither row alone could match, each wrongly treated as "CDSL has
    # no record of this" and duplicated as its own cdsl_only entry for the
    # group's full total. Only tried for groups with more than one
    # still-unmatched row — a lone unmatched row is already covered by
    # pass 1 and a group of 1 can't be a split-row case by definition.
    groups = {}
    for row in all_coin:
        if row[4]:
            continue
        _mid, t, _charges, t_date, _matched = row
        groups.setdefault((t.isin, t.side, t_date), []).append(row)
    for (isin, side, t_date), rows in groups.items():
        if len(rows) < 2:
            continue
        group_qty = sum(row[1].quantity for row in rows)
        for lot in pool.get((isin, side), []):
            lot_date, remaining, _cdsl_mid = lot
            if remaining <= 0:
                continue
            if abs((lot_date - t_date).days) <= MATCH_WINDOW_DAYS and abs(remaining - group_qty) < 0.01:
                lot[1] = 0.0
                for row in rows:
                    row[4] = True
                break

    final_by_doc = {}  # message_id -> (transactions, charges_list), coin-sourced rows
    unmatched_coin_gap_count = 0
    for mid, t, charges, _t_date, matched in all_coin:
        txns, chgs = final_by_doc.setdefault(mid, ([], []))
        txns.append(t)
        chgs.append(charges)
        if not matched:
            unmatched_coin_gap_count += 1

    # Whatever's left in the CDSL pool had no matching Coin email at all —
    # price/charges are genuinely unknown, flagged via source_format. Every
    # lot's cdsl_mid gets a final_by_doc entry regardless of whether it's
    # still unconsumed — confirmed necessary: a lot that was unmatched (and
    # written as its own cdsl_only row) on an earlier run but now matches a
    # Coin row (e.g. after a resolver fix) must still be *visited* this run
    # so the write loop's delete-then-insert fires for its message_id;
    # otherwise that now-stale cdsl_only row from the earlier run is never
    # touched again and silently double-counts forever.
    cdsl_only_count = 0
    deduped_against_other_pipeline = 0.0
    for (isin, side), lots in pool.items():
        other_lots = existing_pool.get((isin, side), [])
        for lot in lots:
            lot_date, remaining, cdsl_mid = lot
            txns, chgs = final_by_doc.setdefault(cdsl_mid, ([], []))
            if remaining <= 0.001:
                continue
            # Same settlement-lag tolerance as the Coin match above — offer
            # this leftover quantity to whatever another pipeline already
            # recorded for this isin/side before assuming CDSL alone knows
            # about it.
            for other_lot in other_lots:
                other_date, other_remaining = other_lot
                if other_remaining <= 0:
                    continue
                if abs((other_date - lot_date).days) <= MATCH_WINDOW_DAYS:
                    consumed = min(other_remaining, remaining)
                    other_lot[1] -= consumed
                    remaining -= consumed
                    deduped_against_other_pipeline += consumed
                    if remaining <= 0.001:
                        break
            if remaining <= 0.001:
                continue
            cdsl_only_count += 1
            t = Transaction(
                date=lot_date.isoformat(), isin=isin, symbol="", side=side,
                quantity=remaining, price=0.0, net_amount=0.0,
                source_format="cdsl_only", contract_note_id=cdsl_mid,
            )
            txns.append(t)
            chgs.append(None)

    print(f"\nMerge summary: {unmatched_coin_gap_count} Coin rows had no CDSL match (CDSL gap, kept as-is), "
          f"{deduped_against_other_pipeline:g} leftover CDSL share-units matched an existing contract-note/"
          f"smallcase/BSE trade (deduped, not double-counted), "
          f"{cdsl_only_count} CDSL rows had no Coin or other-pipeline match (price unknown, flagged 'cdsl_only')")
    return final_by_doc


def run(user_id=None, service=None, cdsl_events=None):
    global USER_ID
    if user_id is not None:
        USER_ID = user_id
    service = service or gmail_client.get_service()

    with timed_phase("fetch CDSL MF events"):
        if cdsl_events is None:
            cdsl_mf_events, all_cdsl_events = _fetch_cdsl_mf_events(service)
        else:
            all_cdsl_events = cdsl_events
            cdsl_mf_events = [e for e in all_cdsl_events if e["isin"].startswith("INF")]
            print(f"Using {len(all_cdsl_events)} pre-fetched CDSL events (shared across pipelines); "
                  f"{len(cdsl_mf_events)} are mutual-fund (INF-prefixed)")
    resolve_isin, isin_tokens, date_range_by_isin = build_fund_resolver(all_cdsl_events)

    # Quantity-based last-resort resolution pool (see
    # resolve_unresolved_by_quantity) — every CDSL MF event's own (date,
    # quantity), keyed by isin and CREDIT/DEBIT side, independent of fund
    # name or folio entirely.
    cdsl_credit_lots_by_isin: dict[str, list] = {}
    cdsl_debit_lots_by_isin: dict[str, list] = {}
    for e in cdsl_mf_events:
        pool = cdsl_credit_lots_by_isin if e["side"] == "CREDIT" else cdsl_debit_lots_by_isin
        pool.setdefault(e["isin"], []).append((e["event_datetime"].date(), e["quantity"]))

    # Redemptions fetched first — they don't depend on allotment-built folio
    # data, and the allotment pass's negative-balance fallback needs their
    # SELL quantities already in hand (see _coin_net_by_isin).
    with timed_phase("fetch Coin redemptions"):
        redemption_per_doc, unresolved_redemption_funds, redemption_failures = _fetch_coin_redemptions(
            service, resolve_isin, cdsl_debit_lots_by_isin
        )

    with timed_phase("fetch Coin allotments"):
        allotment_per_doc, unresolved_allotment_funds, allotment_failures = _fetch_coin_allotments(
            service, resolve_isin, isin_tokens, date_range_by_isin, redemption_per_doc, cdsl_credit_lots_by_isin
        )

    coin_per_doc = {**allotment_per_doc, **redemption_per_doc}
    conn = db.connect()
    existing_pool = _load_existing_pool(conn, USER_ID)
    conn.close()
    final_by_doc = _merge_cdsl_and_coin(cdsl_mf_events, coin_per_doc, existing_pool)

    total_transactions = 0
    for mid, (transactions, charges_list) in final_by_doc.items():
        document_type = "coin_allotment" if mid in allotment_per_doc else (
            "coin_redemption" if mid in redemption_per_doc else "cdsl_only"
        )
        _write_result(mid, document_type, "parsed", None, transactions, charges_list)
        total_transactions += len(transactions)

    for mid, reason in allotment_failures + redemption_failures:
        _write_result(mid, "coin_allotment", "error", reason, [], [])

    print("\n=== SUMMARY ===")
    print(f"Total transactions written: {total_transactions}")
    print(f"Failures: {len(allotment_failures) + len(redemption_failures)}")
    for mid, reason in allotment_failures + redemption_failures:
        print(f"  - {mid}: {reason}")

    all_unresolved = unresolved_allotment_funds + unresolved_redemption_funds
    print(f"\nStill unresolved (no ISIN, needs manual lookup): {len(all_unresolved)}")
    for fund in sorted(set(all_unresolved)):
        print(f"  - {fund}")

    print(f"\nWritten to investplan Postgres DB (user_id={USER_ID})")


if __name__ == "__main__":
    run()
