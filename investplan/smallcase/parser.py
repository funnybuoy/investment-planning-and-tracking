import re
from datetime import datetime

from investplan.html_text import strip_html
from investplan.models import Transaction

# A row looks like "BALRAMCHIN 9 of 9 BUY 342.95" once the table is flattened
# to plain text — ticker, filled-of-requested quantity, side, avg price.
# Ticker is matched as all-caps (vs. the mixed-case "Stock"/"Qty"/"Type"
# header cells) so it never accidentally captures the table header itself.
_ROW_RE = re.compile(
    r"([A-Z][A-Z0-9\-]*)\s+(\d+)\s+of\s+\d+\s+(BUY|SELL)\s+([\d,]+(?:\.\d+)?)"
)
_DATE_RE = re.compile(r"order placed on\s+(\d{1,2}\s+\w+,?\s+\d{4})", re.IGNORECASE)
_SMALLCASE_NAME_RE = re.compile(r"Your smallcase order for\s+(.+)", re.IGNORECASE)


def _parse_order_date(body_text: str) -> str:
    m = _DATE_RE.search(body_text)
    if not m:
        raise ValueError("Order date not found in smallcase order email")
    cleaned = m.group(1).replace(",", "")
    dt = datetime.strptime(cleaned, "%d %B %Y")
    return dt.strftime("%Y-%m-%d")


def smallcase_name(subject: str) -> str | None:
    m = _SMALLCASE_NAME_RE.search(subject or "")
    return m.group(1).strip() if m else None


def _date_distance(a: str, b: str) -> int:
    return abs((datetime.fromisoformat(a) - datetime.fromisoformat(b)).days)


def build_ticker_resolver(symbol_date_isin_rows, cdsl_events: list[dict]):
    """
    Returns a resolve(ticker, order_date) -> isin|None function.

    Primary source is the user's own `transactions` table — but kept as full
    (symbol, date, isin) rows rather than a deduped symbol->isin dict, since
    a ticker can legitimately map to *different* ISINs at different times
    (e.g. BAJFINANCE pre/post its 2025 stock split). Verified this matters:
    a plain `SELECT DISTINCT symbol, isin` non-deterministically picked
    BAJFINANCE's *post-split* ISIN even for 2023-era smallcase trades, since
    Postgres doesn't guarantee which duplicate row "wins" with no ORDER BY.
    Each (symbol, isin) pair's own observed date range is used to pick the
    one actually valid on the order's date; when only one ISIN was ever seen
    for a ticker, that's used directly (the common case, unaffected by this).

    Fallback is substring-matching the ticker against the user's own CDSL
    company-name history (NOT a static/current-day NSE master list — verified
    that approach gives a *different* ISIN for at least one renamed/resplit
    company). Checked as a substring of the WHOLE company-name text (not just
    the part before '#'), since CDSL puts the real fund/ETF identity *after*
    the '#' for AMC-sourced holdings (e.g. "NIPPON LIFE INDIA AM LTD#...LIQUID
    BeES") — the opposite convention from corporate-action descriptions,
    where '#' precedes the action text. Only resolves when exactly one
    distinct ISIN matches — ambiguous or zero matches are left unresolved
    rather than guessed.
    """
    date_ranges_by_symbol_isin = {}
    for symbol, date, isin in symbol_date_isin_rows:
        key = (symbol, isin)
        lo, hi = date_ranges_by_symbol_isin.get(key, (date, date))
        date_ranges_by_symbol_isin[key] = (min(lo, date), max(hi, date))

    ranges_by_symbol = {}
    for (symbol, isin), (lo, hi) in date_ranges_by_symbol_isin.items():
        ranges_by_symbol.setdefault(symbol, []).append((isin, lo, hi))

    cdsl_pairs = [
        (re.sub(r"[^A-Z0-9]", "", e["company_name"].upper()), e["isin"])
        for e in cdsl_events
    ]

    def resolve(ticker: str, order_date: str) -> str | None:
        candidates = ranges_by_symbol.get(ticker)
        if candidates:
            if len(candidates) == 1:
                return candidates[0][0]
            contained = [c for c in candidates if c[1] <= order_date <= c[2]]
            if contained:
                return contained[0][0]
            nearest = min(
                candidates,
                key=lambda c: min(_date_distance(order_date, c[1]), _date_distance(order_date, c[2])),
            )
            return nearest[0]
        matches = {isin for name, isin in cdsl_pairs if ticker in name}
        return matches.pop() if len(matches) == 1 else None

    return resolve


def parse_order_email(subject: str, body: str, message_id: str, resolve_isin):
    """
    Parses a "Your smallcase order for {name}" confirmation email (Invest,
    Invest More, Rebalance, Repair, or Exit — all share the same table shape)
    into Transactions. Needs a symbol->ISIN map (built from the user's own
    contract-note history, not hardcoded) since these emails only give the
    NSE/BSE trading symbol, never the ISIN.

    Returns (transactions, unresolved) — unresolved is a list of
    (symbol, quantity, side, price) tuples for symbols with no known ISIN,
    left out rather than guessed at, same discipline as the other parsers.
    """
    text = strip_html(body)
    date = _parse_order_date(text)

    transactions = []
    unresolved = []
    for symbol, qty_str, side, price_str in _ROW_RE.findall(text):
        quantity = int(qty_str)
        if quantity == 0:
            continue  # unfilled leg of a partially-filled order

        price = float(price_str.replace(",", ""))
        isin = resolve_isin(symbol, date)
        if isin is None:
            unresolved.append((symbol, quantity, side, price))
            continue

        net_amount = -quantity * price if side == "BUY" else quantity * price
        transactions.append(Transaction(
            date=date, isin=isin, symbol=symbol, side=side,
            quantity=float(quantity), price=price, net_amount=net_amount,
            source_format="smallcase_order", contract_note_id=message_id,
        ))

    return transactions, unresolved
