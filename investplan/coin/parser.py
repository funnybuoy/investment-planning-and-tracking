import re
from datetime import datetime

from investplan.html_text import strip_html
from investplan.models import Transaction

# Generic AMC/scheme boilerplate words — excluded so matching rests on the
# scheme-specific tokens (e.g. "BLUECHIP", "LIQUID", "ELSS"). Needed because,
# unlike equity company names, fund names repeat their AMC prefix heavily
# across many distinct schemes an account can hold at once (e.g. "SBI
# Liquid Fund" vs "SBI Small Cap Fund" both start with "SBI") — first-word
# matching alone (as used for BSE alerts) would be ambiguous here.
_STOPWORDS = {
    "FUND", "FUNDS", "DIRECT", "PLAN", "GROWTH", "LTD", "LIMITED", "PVT",
    "AMC", "MF", "MGNT", "MANAGEMENT", "ASSET", "ASSETS", "SCHEME", "OPTION",
    "GR", "DIR", "PL", "IM", "I", "AM", "INDIA",
}


def _tokens(name: str) -> set:
    words = re.sub(r"[^A-Z0-9 ]", "", name.upper()).split()
    return {w for w in words if w not in _STOPWORDS and len(w) > 2}


def build_fund_resolver(cdsl_events: list[dict]):
    """
    Returns a resolve(fund_name, trade_date) -> isin|None function, matched
    by scheme-specific token overlap (see _STOPWORDS) rather than a simple
    substring/first-word check. A tie on overlap score only resolves when
    the trade date falls inside exactly one tied candidate's own observed
    CDSL date range — confirmed necessary against real data: two different
    AMCs' own "ELSS Tax Saver" funds (Mirae Asset's and PPFAS's, after
    PPFAS's 2024 rename) tie on every scheme-word once the AMC name is lost,
    so a plain "nearest date" guess here could silently pick the wrong AMC.
    Zero overlap, or an unresolvable tie, returns None rather than guessing.
    """
    tokens_by_isin_date = []  # (isin, tokens, date) for every CDSL MF event
    for e in cdsl_events:
        tokens_by_isin_date.append((e["isin"], _tokens(e["company_name"]), e["event_datetime"].date().isoformat()))

    date_range_by_isin = {}
    for isin, _tok, date in tokens_by_isin_date:
        lo, hi = date_range_by_isin.get(isin, (date, date))
        date_range_by_isin[isin] = (min(lo, date), max(hi, date))

    isin_tokens = {}
    for isin, tok, _date in tokens_by_isin_date:
        isin_tokens.setdefault(isin, set()).update(tok)

    def resolve(fund_name: str, trade_date: str) -> str | None:
        query_tokens = _tokens(fund_name)
        if not query_tokens:
            return None
        scores = {isin: len(query_tokens & tok) for isin, tok in isin_tokens.items()}
        scores = {isin: s for isin, s in scores.items() if s > 0}
        if not scores:
            return None
        best_score = max(scores.values())
        best = [isin for isin, s in scores.items() if s == best_score]
        if len(best) == 1:
            return best[0]
        # Tie on token overlap — confirmed this really happens between
        # genuinely different AMCs, not just a same-company ISIN change (e.g.
        # Mirae Asset's and PPFAS's own ELSS Tax Saver funds tie on {ELSS,
        # TAX, SAVER} once a stray artifact drops the AMC-identifying word).
        # So only break the tie when the trade date falls inside exactly one
        # candidate's own observed CDSL date range — a "nearest distance"
        # guess here could silently pick the wrong AMC's fund entirely.
        contained = [isin for isin in best if date_range_by_isin[isin][0] <= trade_date <= date_range_by_isin[isin][1]]
        return contained[0] if len(contained) == 1 else None

    return resolve

# "2022-03-10 Axis Bluechip Fund - Direct Plan -Idcw Payout 910147322603
#  Rs. 4999.75 Rs. 0.25 22.3200 224.0030" — Date, Fund, Folio no. (anchors
# the end of the fund-name capture — usually pure digits, but confirmed some
# are "22460981/47", a sub-account suffix), Amount, Stamp Duty, NAV, Units.
_ALLOTMENT_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})\s+(.+?)\s+(\d{5,}(?:/\d+)?)\s+"
    r"Rs\.\s*([\d,]+\.?\d*)\s+Rs\.\s*([\d,]+\.?\d*)\s+([\d.]+)\s+([\d.]+)"
)

# The 2019-2020 era omits Stamp Duty and NAV entirely — just
# "2020-05-11 Mirae Asset Emerging Bluechip Fund - Direct Plan - Growth
#  78816607175 Rs. 1000.0 20.3700" (Date, Fund, Folio, Amount, Units). Tried
# as a fallback only — the full-featured regex structurally can't match this
# (it requires two "Rs." occurrences; this format has one), so there's no
# ambiguity between the two.
_ALLOTMENT_OLD_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})\s+(.+?)\s+(\d{5,}(?:/\d+)?)\s+Rs\.\s*([\d,]+\.?\d*)\s+([\d.]+)"
)

# "Mirae Asset Elss Tax Saver Fund - Direct Growth T2 1000.0000 44.4450
#  Rs. 44444.56 Rs. 0.00 Rs. 0.4400" — Fund, Settl. type (anchors the end of
# the fund-name capture), Units, Nav, Amount, Exit Load, STT.
_REDEMPTION_RE = re.compile(
    r"(.+?)\s+(T\d+)\s+([\d.]+)\s+([\d.]+)\s+"
    r"Rs\.\s*([\d,]+\.?\d*)\s+Rs\.\s*([\d,]+\.?\d*)\s+Rs\.\s*([\d,]+\.?\d*)"
)

# The 2019-2020 era omits NAV, Exit Load and STT — just "Aditya Birla Sun
# Life Liquid Fund Direct Plan - Growth T1 34.7810 Rs. 11076.0000" (Fund,
# Settl. type, Units, Amount). Tried as a fallback only, same no-ambiguity
# reasoning as _ALLOTMENT_OLD_RE (this format has one "Rs.", not three).
_REDEMPTION_OLD_RE = re.compile(
    r"(.+?)\s+(T\d+)\s+([\d.]+)\s+Rs\.\s*([\d,]+\.?\d*)"
)


def _clean_fund_name(name: str) -> str:
    # A stray leading single-letter-plus-quote artifact (e.g.
    # "B'Mirae Asset...'") shows up on some redemption rows — confirmed to
    # matter beyond cosmetics: left in place, it fuses into the next word
    # during tokenization ("B'Mirae" -> "BMIRAE"), destroying the very
    # AMC-identifying token that disambiguates near-duplicate fund names
    # across different AMCs (see build_fund_resolver).
    name = name.strip()
    name = re.sub(r"^[A-Za-z]'", "", name)
    return name.strip(" '\"")


def _money(s: str) -> float:
    return float(s.replace(",", ""))


def parse_allotment_report(body: str, message_id: str, resolve_isin):
    """
    Parses a "Coin by Zerodha - Allotment Report" email into BUY
    Transactions plus their stamp-duty charges — handles any number of fund
    rows in one email (seen as 1 in every sample checked so far, but nothing
    in the format guarantees that, so `finditer` is used rather than
    `search`). Returns (transactions, charges_by_message_row, unresolved) —
    `charges_by_message_row` is a list aligned with `transactions`;
    `unresolved` is a list of fund names that didn't resolve to an ISIN.
    """
    text = strip_html(body)
    rows = []  # (date_str, fund_name, amount, stamp_duty, nav, units)
    for m in _ALLOTMENT_RE.finditer(text):
        date_str, fund_name, folio_no, amount_str, stamp_duty_str, nav_str, units_str = m.groups()
        rows.append((date_str, fund_name, _money(amount_str), _money(stamp_duty_str), float(nav_str), float(units_str)))
    if not rows:
        for m in _ALLOTMENT_OLD_RE.finditer(text):
            date_str, fund_name, folio_no, amount_str, units_str = m.groups()
            amount, units = _money(amount_str), float(units_str)
            rows.append((date_str, fund_name, amount, None, amount / units, units))
    if not rows:
        raise ValueError("Allotment Report row not found in expected format")

    transactions, charges_list, unresolved = [], [], []
    for date_str, fund_name, amount, stamp_duty, nav, units in rows:
        fund_name = _clean_fund_name(fund_name)
        isin = resolve_isin(fund_name, date_str)
        if isin is None:
            unresolved.append(fund_name)
            continue

        transactions.append(Transaction(
            date=date_str, isin=isin, symbol=fund_name, side="BUY",
            quantity=units, price=nav, net_amount=-amount,
            source_format="coin_allotment", contract_note_id=message_id,
        ))
        charges_list.append({"stamp_duty": stamp_duty, "exit_load": None, "stt": None})

    return transactions, charges_list, unresolved


def parse_redemption_report(subject: str, body: str, message_id: str, resolve_isin):
    """
    Parses a "Coin by Zerodha - Redemption report" email into SELL
    Transactions plus their exit-load/STT charges — same any-number-of-rows
    handling as parse_allotment_report. The email gives no explicit date
    outside the subject line ("Redemption report -  DD-MM-YYYY"), which is
    the processing date, not necessarily the trade date — used as a
    reasonable proxy since Coin doesn't expose the underlying NAV date here.
    Returns (transactions, charges_by_message_row, unresolved), same shape
    as parse_allotment_report.
    """
    text = strip_html(body)
    subject_date_m = re.search(r"Redemption report\s*-\s*(\d{2})-(\d{2})-(\d{4})", subject)
    if not subject_date_m:
        raise ValueError("Redemption report processing date not found in subject")
    day, month, year = subject_date_m.groups()
    date_str = f"{year}-{month}-{day}"

    rows = []  # (fund_name, units, nav, amount, exit_load, stt)
    for m in _REDEMPTION_RE.finditer(text):
        fund_name, _settl_type, units_str, nav_str, amount_str, exit_load_str, stt_str = m.groups()
        rows.append((fund_name, float(units_str), float(nav_str), _money(amount_str),
                     _money(exit_load_str), _money(stt_str)))
    if not rows:
        for m in _REDEMPTION_OLD_RE.finditer(text):
            fund_name, _settl_type, units_str, amount_str = m.groups()
            units, amount = float(units_str), _money(amount_str)
            rows.append((fund_name, units, amount / units, amount, None, None))
    if not rows:
        raise ValueError("Redemption report row not found in expected format")

    transactions, charges_list, unresolved = [], [], []
    for fund_name, units, nav, amount, exit_load, stt in rows:
        fund_name = _clean_fund_name(fund_name)
        isin = resolve_isin(fund_name, date_str)
        if isin is None:
            unresolved.append(fund_name)
            continue

        transactions.append(Transaction(
            date=date_str, isin=isin, symbol=fund_name, side="SELL",
            quantity=units, price=nav, net_amount=amount,
            source_format="coin_redemption", contract_note_id=message_id,
        ))
        charges_list.append({"stamp_duty": None, "exit_load": exit_load, "stt": stt})

    return transactions, charges_list, unresolved
