import re
from datetime import datetime

from investplan.html_text import strip_html
from investplan.models import Transaction


def _date_distance(a: str, b: str) -> int:
    return abs((datetime.fromisoformat(a) - datetime.fromisoformat(b)).days)


def build_company_resolver(cdsl_events: list[dict]):
    """
    Returns a resolve(company_name, trade_date) -> isin|None function, keyed
    by the company name's first significant word (BSE alerts give names like
    "GRANULES INDIA LTD.", CDSL gives "GRANULES INDIA LIMITED # NEW EQUITY
    SHARE..." — first-word matching bridges the two).

    Date-aware for the same reason as the smallcase ticker resolver: a
    company whose ISIN changed over time (e.g. BAJAJ FINANCE's 2025 split)
    would otherwise resolve ambiguously — confirmed empirically ("BAJAJ
    FINANCE LIMITED" matches both its ISINs in CDSL history). Each ISIN's own
    observed date range from CDSL is used to disambiguate by the alert's own
    trade date.
    """
    date_ranges_by_key_isin = {}
    for e in cdsl_events:
        words = re.sub(r"[^A-Z0-9 ]", "", e["company_name"].upper()).split()
        if not words:
            continue
        key = words[0]
        date = e["event_datetime"].date().isoformat()
        kisin = (key, e["isin"])
        lo, hi = date_ranges_by_key_isin.get(kisin, (date, date))
        date_ranges_by_key_isin[kisin] = (min(lo, date), max(hi, date))

    ranges_by_key = {}
    for (key, isin), (lo, hi) in date_ranges_by_key_isin.items():
        ranges_by_key.setdefault(key, []).append((isin, lo, hi))

    def resolve(company_name: str, trade_date: str) -> str | None:
        words = re.sub(r"[^A-Z0-9 ]", "", company_name.upper()).split()
        if not words:
            return None
        candidates = ranges_by_key.get(words[0])
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0][0]
        contained = [c for c in candidates if c[1] <= trade_date <= c[2]]
        if contained:
            return contained[0][0]
        nearest = min(
            candidates,
            key=lambda c: min(_date_distance(trade_date, c[1]), _date_distance(trade_date, c[2])),
        )
        return nearest[0]

    return resolve

# "532482 GRANULES INDIA LTD. 02/06/2021 TD4969 1622604600007044660 6498
#  560300 09:26:32 12 316.50 3798.00 S" — ScripCode, ScripName, TradeDate,
# ClientCode, OrderNo, MemberNo, TradeNo, TradeTime, Qty, Price, TradeValue, B/S
_ROW_RE = re.compile(
    r"5\d{5}\s+(.+?)\s+(\d{2}/\d{2}/\d{4})\s+\w+\s+\d+\s+\d+\s+\d+\s+"
    r"\d{2}:\d{2}:\d{2}\s+(\d+)\s+([\d.]+)\s+[\d.]+\s+(B|S)"
)


def parse_bse_trade_alert(body: str, message_id: str, resolve_isin):
    """
    Parses a BSE Ltd. "Details of your BSE trade" email (mgrpt@bseindia.in) —
    a direct exchange trade confirmation, independent of both Zerodha's own
    contract notes and smallcase's order emails. Found necessary because at
    least one real trade (a 2021-06-02 GRANULES sell) exists only here —
    Zerodha's contract note for that date covered other exchange segments'
    trades but not this BSE-segment one.

    `resolve_isin(company_name_fragment, trade_date)` should be date-aware
    (see build_company_resolver) and do fuzzy matching against the user's own
    CDSL history, since this email gives a company name fragment (e.g.
    "GRANULES INDIA LTD."), not a ticker or ISIN.

    Returns (transactions, unresolved) — unresolved is a list of
    (company_name, date, quantity, side, price) left out rather than guessed
    at, same discipline as the other parsers.
    """
    text = strip_html(body)

    transactions = []
    unresolved = []
    for company_name, date_str, qty_str, price_str, side_code in _ROW_RE.findall(text):
        day, month, year = date_str.split("/")
        date = f"{year}-{month}-{day}"
        quantity = float(qty_str)
        price = float(price_str)
        side = "BUY" if side_code == "B" else "SELL"

        isin = resolve_isin(company_name, date)
        if isin is None:
            unresolved.append((company_name, date, quantity, side, price))
            continue

        net_amount = -quantity * price if side == "BUY" else quantity * price
        transactions.append(Transaction(
            date=date, isin=isin, symbol=company_name, side=side,
            quantity=quantity, price=price, net_amount=net_amount,
            source_format="bse_trade_alert", contract_note_id=message_id,
        ))

    return transactions, unresolved
