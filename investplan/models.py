from dataclasses import dataclass, asdict


@dataclass
class Transaction:
    date: str  # YYYY-MM-DD
    isin: str
    symbol: str
    side: str  # "BUY" or "SELL"
    quantity: float
    price: float  # per-unit, after brokerage
    net_amount: float  # signed: negative = cash out (buy), positive = cash in (sell)
    source_format: str  # which parser produced this, e.g. "zerodha_v1_orderlevel"
    contract_note_id: str  # gmail message id, for traceability

    def to_dict(self):
        return asdict(self)
