import re

from investplan.html_text import strip_html

# Matches rows flattened out of the RTA's "Name of Entity / % of Total Cost of
# Acquisition" table, e.g. "1.Hindustan Unilever Limited98.09" — only present
# in demerger/merger "Update on Cost of Acquisition" emails, not the far more
# common KFintech noise (TDS notices, portfolio disclosures, birthday emails).
_ROW_RE = re.compile(r"\d+\.([A-Za-z][A-Za-z\s'().]+?)(\d{1,3}\.\d{2})")


def parse_cost_basis_email(body_text: str) -> list[dict]:
    """
    Parses a "Scheme of Arrangement ... Update on Cost of Acquisition" email
    body into [{company_name, pct}, ...] — the percentage of the original
    holding's cost basis apportioned to each resulting entity. `body_text` may
    be plain text or HTML (passed through strip_html either way).
    """
    text = strip_html(body_text)
    if "Cost of Acquisition" not in text and "cost of acquisition" not in text.lower():
        return []

    results = []
    for m in _ROW_RE.finditer(text):
        company_name, pct = m.groups()
        results.append({"company_name": company_name.strip(), "pct": float(pct)})
    return results
