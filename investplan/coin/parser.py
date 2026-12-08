import re
from datetime import datetime, timedelta

from investplan.html_text import strip_html
from investplan.models import Transaction

# CDSL's settlement date lags a Coin trade date by a few days (same class of
# lag already handled with this exact tolerance when merging CDSL and Coin
# rows in coin_pipeline.py) — confirmed this breaks the tiebreak below for a
# fund's very first-ever purchase: the trade date can fall one+ day BEFORE
# that fund's own earliest CDSL event, so strict containment excludes the
# correct isin from "contained" and a wrong, wider-ranged candidate wins by
# default.
_DATE_TOLERANCE_DAYS = 5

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
    # Separators (-, #, /) must become word boundaries, not get silently
    # stripped — confirmed this actually breaks resolution: "MF-PPFAS" was
    # fusing into the meaningless token "MFPPFAS" (never matching anything),
    # and "Plan-Growth" into "PLANGROWTH" (a false-overlap artifact across
    # unrelated funds that both happen to say "Plan Growth" in their name).
    name = re.sub(r"[-#/]", " ", name.upper())
    words = re.sub(r"[^A-Z0-9 ]", "", name).split()
    return {w for w in words if w not in _STOPWORDS and len(w) > 2}


def _tied_at_best_score(query_tokens: set, isin_tokens: dict, restrict_to=None) -> list:
    """
    The isins scoring highest on token overlap with `query_tokens` (ties
    included) — the shared first step of _best_match, exposed separately so
    a caller can apply its OWN tiebreak over just this tied set rather than
    the single-isin-or-None result (see resolve_unresolved_by_folio's
    balance-based fallback).
    """
    if not query_tokens:
        return []
    universe = restrict_to if restrict_to is not None else isin_tokens.keys()
    scores = {isin: len(query_tokens & isin_tokens.get(isin, set())) for isin in universe}
    scores = {isin: s for isin, s in scores.items() if s > 0}
    if not scores:
        return []
    best_score = max(scores.values())
    return [isin for isin, s in scores.items() if s == best_score]


def _best_match(query_tokens: set, trade_date: str, isin_tokens: dict, date_range_by_isin: dict,
                 restrict_to=None) -> str | None:
    """
    Shared scoring+tiebreak core for both the main name-based resolver and
    the folio-scoped fallback: highest token overlap wins outright; a tie
    only resolves when the trade date falls inside exactly one tied
    candidate's own observed CDSL date range. `restrict_to`, when given,
    limits consideration to that set of isins (used by the folio fallback to
    disambiguate within just the few schemes sharing one folio, rather than
    the whole account's fund universe).
    """
    best = _tied_at_best_score(query_tokens, isin_tokens, restrict_to)
    if not best:
        return None
    if len(best) == 1:
        return best[0]
    trade_dt = datetime.strptime(trade_date, "%Y-%m-%d").date()
    tolerance = timedelta(days=_DATE_TOLERANCE_DAYS)
    contained = []
    for isin in best:
        lo, hi = date_range_by_isin[isin]
        lo_dt = datetime.strptime(lo, "%Y-%m-%d").date() - tolerance
        hi_dt = datetime.strptime(hi, "%Y-%m-%d").date() + tolerance
        if lo_dt <= trade_dt <= hi_dt:
            contained.append(isin)
    return contained[0] if len(contained) == 1 else None


def build_fund_resolver(cdsl_events: list[dict]):
    """
    Returns (resolve, isin_tokens, date_range_by_isin):
      - resolve(fund_name, trade_date) -> isin|None, matched by scheme-
        specific token overlap (see _STOPWORDS) rather than a simple
        substring/first-word check. A tie on overlap score only resolves
        when the trade date falls inside exactly one tied candidate's own
        observed CDSL date range — confirmed necessary against real data:
        two different AMCs' own "ELSS Tax Saver" funds (Mirae Asset's and
        PPFAS's, after PPFAS's 2024 rename) tie on every scheme-word once
        the AMC name is lost, so a plain "nearest date" guess here could
        silently pick the wrong AMC. Zero overlap, or an unresolvable tie,
        returns None rather than guessing.
      - isin_tokens and date_range_by_isin are exposed so a caller can run
        the SAME scoring logic scoped to a narrowed candidate set (see
        resolve_within_candidates) — needed for folio-based fallback, since
        an AMC can reuse one folio across several of its own distinct
        schemes (confirmed: Mirae Asset's ELSS Tax Saver and Large Cap funds
        share a folio), so "same folio -> same isin" isn't safe on its own.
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
        return _best_match(_tokens(fund_name), trade_date, isin_tokens, date_range_by_isin)

    return resolve, isin_tokens, date_range_by_isin


def resolve_within_candidates(fund_name: str, trade_date: str, candidate_isins: set,
                               isin_tokens: dict, date_range_by_isin: dict) -> str | None:
    """
    Same token+date disambiguation as build_fund_resolver's resolve(), but
    restricted to `candidate_isins` — used for folio-based fallback, where
    the folio alone narrows things to a small set (e.g. just one AMC's own
    schemes) and token matching then picks the right one within that set
    without risking a cross-AMC collision.
    """
    return _best_match(_tokens(fund_name), trade_date, isin_tokens, date_range_by_isin, restrict_to=candidate_isins)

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
    `search`). Returns (transactions, charges_by_message_row, unresolved,
    resolved_folios):
      - `charges_by_message_row` is a list aligned with `transactions`.
      - `unresolved` is a list of dicts with enough raw data to build a
        Transaction later, for a second resolution pass keyed by folio
        number (see resolve_unresolved_by_folio) — needed because a fund's
        consumer-facing name here can share no token at all with the AMC's
        legal name CDSL uses (e.g. "Parag Parikh" vs "PPFAS"), which no
        amount of name-matching alone can bridge.
      - `resolved_folios` is a list of (folio_no, isin) pairs for rows that
        DID resolve by name, feeding that same second pass.
    """
    text = strip_html(body)
    rows = []  # (date_str, fund_name, folio_no, amount, stamp_duty, nav, units)
    for m in _ALLOTMENT_RE.finditer(text):
        date_str, fund_name, folio_no, amount_str, stamp_duty_str, nav_str, units_str = m.groups()
        rows.append((date_str, fund_name, folio_no, _money(amount_str), _money(stamp_duty_str), float(nav_str), float(units_str)))
    if not rows:
        for m in _ALLOTMENT_OLD_RE.finditer(text):
            date_str, fund_name, folio_no, amount_str, units_str = m.groups()
            amount, units = _money(amount_str), float(units_str)
            rows.append((date_str, fund_name, folio_no, amount, None, amount / units, units))
    if not rows:
        raise ValueError("Allotment Report row not found in expected format")

    transactions, charges_list, unresolved, resolved_folios = [], [], [], []
    for date_str, fund_name, folio_no, amount, stamp_duty, nav, units in rows:
        fund_name = _clean_fund_name(fund_name)
        isin = resolve_isin(fund_name, date_str)
        if isin is not None and folio_no:
            resolved_folios.append((folio_no, isin))
        if isin is None:
            # folio_no included so the pipeline can retry resolution via a
            # folio->isin map built from this same account's OTHER allotments
            # — confirmed necessary: "Parag Parikh ELSS Tax Saver Fund" (the
            # consumer-facing marketing name used here) shares no token at
            # all with "PPFAS" (the AMC's legal name CDSL uses), so pure
            # name-matching can never resolve it, but the folio number is the
            # same RTA-assigned identifier either way.
            unresolved.append({
                "fund_name": fund_name, "folio_no": folio_no, "date": date_str,
                "amount": amount, "stamp_duty": stamp_duty, "nav": nav, "units": units,
            })
            continue

        transactions.append(Transaction(
            date=date_str, isin=isin, symbol=fund_name, side="BUY",
            quantity=units, price=nav, net_amount=-amount,
            source_format="coin_allotment", contract_note_id=message_id,
        ))
        charges_list.append({"stamp_duty": stamp_duty, "exit_load": None, "stt": None})

    return transactions, charges_list, unresolved, resolved_folios


def _resolve_by_negative_balance(tied_isins: list, units: float, coin_net_by_isin: dict,
                                  tolerance: float = 0.5) -> str | None:
    """
    Last-resort tiebreak for a tie that survives even date-range containment
    — which happens when the trade predates every tied candidate's own CDSL
    coverage entirely (confirmed real: an AMC fund rename from before this
    account's earliest CDSL record, e.g. "Mirae Asset India Equity Fund" ->
    "Mirae Asset Large Cap Fund" — the two names share no token but the
    same real position, and CDSL has no record under either name at that
    date — in fact CDSL turned out to have no DEBIT record at all for this
    fund's later redemption either, so a CDSL-only net isn't reliable here
    the way it is for the equity side; this fallback uses Coin's OWN
    allotment+redemption records instead).

    Coin's own records for a given isin can't be self-consistent if a
    redemption sells more units than Coin's own allotments ever bought —
    that's not a guess, it's an arithmetic contradiction in Coin's data. If
    assigning this row's quantity would bring exactly ONE tied candidate's
    own Coin-only net from negative to non-negative, that candidate is
    missing precisely this BUY and nothing else does — computed fresh from
    Coin's already-resolved transactions each time this runs, never a
    known/expected value looked up anywhere. Zero or more than one
    qualifying candidate still returns None rather than guessing.
    """
    fixed = [
        isin for isin in tied_isins
        if coin_net_by_isin.get(isin, 0.0) < -tolerance
        and abs(coin_net_by_isin.get(isin, 0.0) + units) <= tolerance
    ]
    return fixed[0] if len(fixed) == 1 else None


def resolve_unresolved_by_folio(unresolved_row: dict, message_id: str, folio_to_isins: dict,
                                 isin_tokens: dict, date_range_by_isin: dict,
                                 coin_net_by_isin: dict | None = None):
    """
    Second-pass resolution for an allotment row that didn't resolve by fund
    name, using a folio_no -> {candidate isins} map built from this account's
    OTHER allotments that DID resolve by name. The folio only narrows
    candidates — it does NOT resolve on its own, since an AMC can reuse one
    folio across several of its own distinct schemes (confirmed: Mirae
    Asset's ELSS Tax Saver and Large Cap funds share a folio, and PPFAS's
    Flexi Cap and ELSS Tax Saver funds share one too); the fund name's own
    tokens then disambiguate within that narrowed set via the same logic as
    the primary resolver.

    The candidate set is expanded one hop beyond the folio's directly-known
    isins: any OTHER isin sharing a token with a known candidate is added too
    — confirmed necessary, since a scheme that always ties against an
    unrelated same-named fund at a different AMC (PPFAS's own ELSS Tax Saver
    vs. Mirae's) never resolves independently on the first pass, so it would
    otherwise never even enter its own folio's candidate set, leaving a
    single wrong candidate to win by default.

    If the token+date tiebreak still can't resolve, `coin_net_by_isin` (if
    given) feeds one more fallback — see _resolve_by_negative_balance.

    Returns (transaction, charges) or (None, None) if the folio is unknown
    or its candidates still tie (left unresolved rather than guessed, same
    as every other parser here).
    """
    folio_no = unresolved_row["folio_no"]
    known = folio_to_isins.get(folio_no) if folio_no else None
    if not known:
        return None, None

    known_tokens = set()
    for isin in known:
        known_tokens |= isin_tokens.get(isin, set())
    candidates = set(known)
    for isin, tok in isin_tokens.items():
        if tok & known_tokens:
            candidates.add(isin)

    isin = resolve_within_candidates(
        unresolved_row["fund_name"], unresolved_row["date"], candidates, isin_tokens, date_range_by_isin,
    )
    if isin is None and coin_net_by_isin:
        tied = _tied_at_best_score(_tokens(unresolved_row["fund_name"]), isin_tokens, restrict_to=candidates)
        if len(tied) > 1:
            isin = _resolve_by_negative_balance(tied, unresolved_row["units"], coin_net_by_isin)
    if isin is None:
        return None, None

    transaction = Transaction(
        date=unresolved_row["date"], isin=isin, symbol=unresolved_row["fund_name"], side="BUY",
        quantity=unresolved_row["units"], price=unresolved_row["nav"],
        net_amount=-unresolved_row["amount"],
        source_format="coin_allotment", contract_note_id=message_id,
    )
    charges = {"stamp_duty": unresolved_row["stamp_duty"], "exit_load": None, "stt": None}
    return transaction, charges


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
