import re


def _parse_amount(s: str) -> float:
    s = (s or "").strip().replace(",", "")
    if not s:
        return 0.0
    if s.startswith("(") and s.endswith(")"):
        return -float(s[1:-1])
    return float(s)


def _normalize(cell) -> str:
    return re.sub(r"\s+", "", cell or "").upper()


# Each contract note era uses a different set of segment columns — the
# oldest (pre-2022) splits NSE-EQ/NSE-F&O/NSE-CFX/BSE-EQ/BSE-F&O separately
# with no "Equity" column at all, while later ones just have "Equity" /
# "Futures and Options". The one column present in every variant, and
# already summing every segment, is "NET TOTAL" — and since this account
# never trades F&O/CFX, that total already equals the equity-only figure.
_FIELD_KEYWORDS = {
    "stt": "SECURITIESTRANSACTIONTAX",
    "exchange_transaction_charges": "EXCHANGETRANSACTIONCHARGES",
    "sebi_turnover_fees": "SEBITURNOVERFEES",
    "stamp_duty": "STAMPDUTY",
    "cgst": "CGST",
    "sgst": "SGST",
    "igst": "IGST",
    "net_settlement_amount": "NETAMOUNTRECEIVABLE",
}


def _find_charges_table(pdf):
    for page in pdf.pages:
        for t in page.extract_tables():
            if t and any(row and row[0] and "SECURITIESTRANSACTIONTAX" in _normalize(row[0]) for row in t):
                return t
    return None


def _find_net_total_column(header_row) -> int:
    for i, cell in enumerate(header_row):
        if "NETTOTAL" in _normalize(cell):
            return i
    return len(header_row) - 1  # fallback: last column is always the total


def parse_document_charges(pdf) -> dict | None:
    """
    Extracts the per-document levies/charges summary (STT, exchange
    transaction charges, SEBI turnover fees, stamp duty, CGST/SGST/IGST, net
    settlement amount) from a decrypted contract note. Returns None if no
    such table is found (rather than guessing at zeros).
    """
    table = _find_charges_table(pdf)
    if table is None:
        return None

    net_total_col = _find_net_total_column(table[0])

    charges = {}
    for field, keyword in _FIELD_KEYWORDS.items():
        value = 0.0
        for row in table[1:]:
            if row and row[0] and keyword in _normalize(row[0]):
                value = _parse_amount(row[net_total_col] if net_total_col < len(row) else "")
                break
        charges[field] = value

    return charges
