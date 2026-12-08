import re
from datetime import datetime

from investplan.html_text import strip_html

ROW_RE = re.compile(
    r'<td[^>]*>\s*\d+\s*</td>\s*'
    r'<td[^>]*>([^<]+)</td>\s*'
    r'<td[^>]*>([A-Z0-9]{12})</td>\s*'
    r'<td[^>]*>\s*([\d.]+)\s*</td>\s*'
    r'<td[^>]*>\s*(Debit|Credit)\s*</td>\s*'
    r'<td[^>]*>\s*(\d{2}/\d{2}/\d{4})\s+(\d{2}:\d{2}:\d{2})\s*</td>',
    re.IGNORECASE,
)


def parse_demat_transactions_email(html_body: str) -> list[dict]:
    """
    Parses a CDSL "Transactions In Your Demat Account" email into one dict per
    row: {company_name, isin, quantity, side, event_datetime}. This channel
    fires for every demat debit/credit — ordinary trade settlements included,
    not just corporate actions — so callers must filter against known trades
    (e.g. the `transactions` table) to isolate the corporate-action subset.
    """
    events = []
    for m in ROW_RE.finditer(html_body):
        company_name, isin, qty, side, date_str, time_str = m.groups()
        company_name = strip_html(company_name).strip(" -#")
        events.append({
            "company_name": company_name,
            "isin": isin,
            "quantity": float(qty),
            "side": side.upper(),
            "event_datetime": datetime.strptime(f"{date_str} {time_str}", "%d/%m/%Y %H:%M:%S"),
        })
    return events


def dedupe_events(events: list[dict]) -> list[dict]:
    """
    Removes exact duplicate CDSL events (same isin, timestamp, side, and
    quantity) — confirmed CDSL really does resend the identical notification
    more than once (found twice independently: a 2020-10-12 ICICI Prudential
    Liquid Fund credit and a 2022-01-20 Mirae ELSS Tax Saver credit, both
    appearing verbatim-duplicated across the fetched emails). Only an EXACT
    match on all four fields is treated as a duplicate — two genuinely
    separate real transactions happening to share isin+side+quantity on
    different timestamps are kept as-is.
    """
    seen = set()
    deduped = []
    for e in events:
        key = (e["isin"], e["event_datetime"], e["side"], e["quantity"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(e)
    return deduped
