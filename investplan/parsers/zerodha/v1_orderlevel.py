import re

from investplan.models import Transaction
from investplan.parsers.base import ContractNoteParser

ISIN_RE = re.compile(r"(IN[A-Z0-9]{10})")


def _parse_amount(s: str) -> float:
    s = (s or "").strip().replace(",", "")
    if not s:
        return 0.0
    if s.startswith("(") and s.endswith(")"):
        return -float(s[1:-1])
    return float(s)


def _split_security_description(desc: str):
    m = ISIN_RE.search(desc)
    if not m:
        raise ValueError(f"No ISIN found in security description: {desc!r}")
    isin = m.group(1)
    symbol = desc[: m.start()].replace("\n", " ")
    symbol = re.sub(r"[-/\s]*EQ[-/\s]*$", "", symbol, flags=re.IGNORECASE)
    return isin, symbol.strip(" -/")


class ZerodhaV1OrderLevel(ContractNoteParser):
    """
    Older Zerodha contract note format (confirmed present in 2022-2023 samples).
    Transactions are listed as individual order-level rows directly in the
    main body (no pre-aggregated per-ISIN WAP table) — this parser emits one
    Transaction per trade row rather than one per ISIN-per-day.
    """

    name = "zerodha_v1_orderlevel"

    def _find_order_table(self, pdf):
        # Some periods' PDFs render header text with no spaces between words
        # (e.g. "OrderNo." instead of "Order No.") — normalize before matching.
        for page in pdf.pages:
            for t in page.extract_tables():
                if t and t[0] and t[0][0]:
                    normalized = re.sub(r"\s+", "", t[0][0]).lower()
                    if normalized.startswith("orderno"):
                        return t
        return None

    def detect(self, pdf) -> bool:
        return self._find_order_table(pdf) is not None

    def _find_column(self, header_row, include, exclude=()):
        # Column order in the order-level table has shifted across at least
        # three real layouts found (qmailer.zerodha.net era, 2019-2022): some
        # have an "Exchange" column, some have a "(in foreign currency)" price
        # column, some have both, some have neither — so every needed column
        # is located by its header text rather than a fixed index.
        for i, cell in enumerate(header_row):
            norm = re.sub(r"\s+", "", cell or "").lower()
            if all(k in norm for k in include) and not any(k in norm for k in exclude):
                return i
        raise ValueError(f"No column matching {include} (excluding {exclude}) in header: {header_row}")

    def _trade_date(self, first_page_text: str) -> str:
        # The oldest contract notes (2019-2021 era, qmailer.zerodha.net sender)
        # write "TRADE DATE 2019-03-01 01/03/2019" — no colon, with an ISO date
        # inserted before the DD/MM/YYYY one — so both the colon and the ISO
        # prefix are optional here, not assumed present.
        m = re.search(
            r"trade\s*date:?\s*(?:\d{4}-\d{2}-\d{2}\s+)?(\d{2})/(\d{2})/(\d{4})",
            first_page_text,
            re.IGNORECASE,
        )
        if not m:
            raise ValueError("Trade date not found in expected v1 format")
        day, month, year = m.groups()
        return f"{year}-{month}-{day}"

    def parse(self, pdf, message_id: str) -> list[Transaction]:
        first_page_text = pdf.pages[0].extract_text() or ""
        date = self._trade_date(first_page_text)

        table = self._find_order_table(pdf)
        if table is None:
            raise ValueError(f"v1 detected but order-level table not found in {message_id}")

        header = table[0]
        quantity_col = self._find_column(header, include=("quantity",))
        gross_rate_col = self._find_column(header, include=("gross", "rate"), exclude=("foreign",))
        net_rate_col = self._find_column(header, include=("net", "rate"))
        net_total_col = self._find_column(header, include=("net", "total"))

        transactions = []
        for row in table[1:]:
            if not row or not row[0]:
                continue
            order_no = row[0].strip()
            # Real trade rows have a long numeric Order No.; Sub Total / Net
            # Total rows don't, regardless of which column they land in.
            if not order_no.isdigit() or len(order_no) < 8:
                continue

            isin, symbol = _split_security_description(row[4])
            side = "BUY" if row[5].strip().upper().startswith("B") else "SELL"
            quantity = float(row[quantity_col])
            price = float(row[net_rate_col]) if row[net_rate_col] and row[net_rate_col].strip() else float(row[gross_rate_col])
            net_amount = _parse_amount(row[net_total_col])

            transactions.append(Transaction(
                date=date, isin=isin, symbol=symbol, side=side,
                quantity=quantity, price=price, net_amount=net_amount,
                source_format=self.name, contract_note_id=message_id,
            ))

        return transactions
