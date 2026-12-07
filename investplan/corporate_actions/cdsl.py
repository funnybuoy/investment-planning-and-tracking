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
