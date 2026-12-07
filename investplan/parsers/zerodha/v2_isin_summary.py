import re

from investplan.models import Transaction
from investplan.parsers.base import ContractNoteParser


class ZerodhaV2IsinSummary(ContractNoteParser):
    """
    Newer Zerodha contract note format (confirmed present as of Aug 2026 samples).
    Page 2 has a pre-aggregated per-ISIN table with separate Buy/Sell WAP columns
    already computed by Zerodha — no manual weighted-average calculation needed.
    """

    name = "zerodha_v2_isin_summary"

    def _find_isin_table(self, pdf):
        """Returns the table sliced to start at the real header row.

        The raw table has a two-row header: row 0 is a merged group header
        ('Security Description' / 'Buy' / 'Sell' spanning multiple columns),
        row 1 is the actual per-column header ('ISIN', 'Quantity', ...). The
        'ISIN' cell isn't necessarily at a fixed row index, so scan for it
        rather than assuming row 0.
        """
        for page in pdf.pages:
            for t in page.extract_tables():
                for i, row in enumerate(t):
                    if row and row[0] and row[0].strip() == "ISIN":
                        return t[i:]
        return None

    def detect(self, pdf) -> bool:
        return self._find_isin_table(pdf) is not None

    def _trade_date(self, first_page_text: str) -> str:
        m = re.search(r"Trade Date:\s*(\d{2})/(\d{2})/(\d{4})", first_page_text)
        if not m:
            raise ValueError("Trade date not found in expected v2 format")
        day, month, year = m.groups()
        return f"{year}-{month}-{day}"

    def parse(self, pdf, message_id: str) -> list[Transaction]:
        first_page_text = pdf.pages[0].extract_text() or ""
        date = self._trade_date(first_page_text)

        table = self._find_isin_table(pdf)
        if table is None:
            raise ValueError(f"v2 detected but ISIN summary table not found in {message_id}")

        transactions = []
        for row in table[1:]:
            if not row or not row[0]:
                continue
            isin, symbol = row[0].strip(), row[1].strip().replace("\n", " ")
            buy_qty, buy_wap = float(row[2]), float(row[5])
            sell_qty, sell_wap = float(row[7]), float(row[10])

            if buy_qty > 0:
                transactions.append(Transaction(
                    date=date, isin=isin, symbol=symbol, side="BUY",
                    quantity=buy_qty, price=buy_wap, net_amount=-buy_qty * buy_wap,
                    source_format=self.name, contract_note_id=message_id,
                ))
            if sell_qty > 0:
                transactions.append(Transaction(
                    date=date, isin=isin, symbol=symbol, side="SELL",
                    quantity=sell_qty, price=sell_wap, net_amount=sell_qty * sell_wap,
                    source_format=self.name, contract_note_id=message_id,
                ))

        return transactions
