import re


def normalize_company(name: str) -> str:
    """Drops CDSL's '#...' action-description suffix and non-letter noise."""
    name = name.upper().split("#")[0]
    name = re.sub(r"[^A-Z\s']", " ", name)
    return re.sub(r"\s+", " ", name).strip()


def company_key(name: str, n_words: int = 2) -> str:
    """First couple of significant words — enough to disambiguate without
    being thrown off by suffix differences ('Ltd' vs 'Limited' vs omitted)."""
    return " ".join(normalize_company(name).split()[:n_words])


def build_company_isin_map(cdsl_events: list[dict]) -> dict[str, str]:
    """
    Maps a normalized company-name key -> ISIN, built from the user's own
    CDSL history rather than a hardcoded table — so it generalizes to any
    company the user has ever held, not just the ones seen during development.
    """
    mapping = {}
    for e in cdsl_events:
        mapping.setdefault(company_key(e["company_name"]), e["isin"])
    return mapping


def build_trade_dates_by_isin(transactions: list[dict]) -> dict[str, list]:
    out = {}
    for t in transactions:
        out.setdefault(t["isin"], []).append(t["date"])
    return out


def is_explained_by_trade(isin, event_date, trade_dates_by_isin, window_days=5) -> bool:
    """A CDSL debit/credit that lines up with a contract-note trade on (or
    near) the same date is ordinary settlement, not a corporate action.
    window_days=5 (not 2-3) because settlement lag is counted in calendar
    days — a Friday trade can settle the following Monday/Tuesday, a 4-day
    calendar gap — confirmed against a real BAJFINANCE trade+debit pair."""
    return any(
        abs((event_date - d).days) <= window_days
        for d in trade_dates_by_isin.get(isin, [])
    )


def describe_action(action_type: str, side: str, company: str, ratio: str | None) -> str:
    """
    Builds the stored description from the CDSL event's OWN side — never
    from the matched alert's subject text reused as-is. The alert's subject
    always says "credited" (that's literally the substring _CONFIRMED_PATTERNS
    requires to classify it at all), but one alert can match several CDSL
    legs for the same action (e.g. a split's old-ISIN DEBIT alongside its
    new-ISIN CREDIT), and a debit leg described as "credited" contradicts
    quantity_delta's own sign — confirmed real on Bajaj Finance's 2025
    sub-division (old ISIN debited 16 units, new ISIN credited 32).
    """
    verb = "credited" if side == "CREDIT" else "debited"
    text = f"{company} - {action_type.capitalize()} shares {verb}"
    if ratio:
        text += f" (ratio {ratio})"
    return text


def match_classification(cdsl_event: dict, classifications: list[dict], window_days: int = 120):
    # Wide window deliberately: a demerger's share-allotment CDSL credit can
    # land months before the resulting company's exchange-listing confirmation
    # email (confirmed against real data — HUL->KWIL credited 23 Dec 2025,
    # listing alert not sent until 16 Feb 2026). Company-name matching already
    # keeps this from over-matching unrelated events.
    event_date = cdsl_event["event_datetime"].date()
    candidates = [
        c for c in classifications
        if company_key(c["company_name"]) in normalize_company(cdsl_event["company_name"])
        and abs((c["alert_date"] - event_date).days) <= window_days
    ]
    if not candidates:
        return None
    return min(candidates, key=lambda c: abs((c["alert_date"] - event_date).days))


def build_corporate_actions(cdsl_events, classifications, transactions, cost_basis_entries):
    """
    Three-source join:
      - cdsl_events are the ledger candidates (exact ISIN/quantity/date, but
        include ordinary trades too)
      - classifications (from Zerodha alerts) supply action_type + ratio for
        events not explained by a known trade
      - cost_basis_entries (from KFintech RTA emails) supply the cost-basis
        reallocation percentage for demerger/merger ISIN pairs, resolved to
        ISINs via the same CDSL-derived company map

    Returns (matched, unmatched, cost_basis_rows). `unmatched` events are
    deliberately not guessed at — same "preserve for review" discipline as
    the contract-note parser's UnknownFormatError path.
    """
    isin_map = build_company_isin_map(cdsl_events)
    trade_dates = build_trade_dates_by_isin(transactions)

    matched, unmatched = [], []
    for event in cdsl_events:
        event_date = event["event_datetime"].date()
        if is_explained_by_trade(event["isin"], event_date, trade_dates):
            continue

        classification = match_classification(event, classifications)
        if classification is None:
            unmatched.append(event)
            continue

        signed_qty = event["quantity"] if event["side"] == "CREDIT" else -event["quantity"]
        description = describe_action(
            classification["action_type"], event["side"], classification["company_name"], classification.get("ratio"),
        )

        matched.append({
            "isin": event["isin"],
            "date": event_date,
            "action_type": classification["action_type"],
            "quantity_delta": signed_qty,
            "description": description,
            "source_message_id": event["message_id"],
        })

    cost_basis_rows = []
    for entry in cost_basis_entries:
        isin = isin_map.get(company_key(entry["company_name"]))
        if isin is None:
            continue
        cost_basis_rows.append({
            "isin": isin,
            "pct": entry["pct"],
            "source_message_id": entry["message_id"],
        })

    return matched, unmatched, cost_basis_rows
