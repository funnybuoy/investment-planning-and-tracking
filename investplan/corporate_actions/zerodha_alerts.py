import re

from investplan.html_text import strip_html

# Only "confirmed" patterns correspond to an actual ledger event (shares already
# credited/listed) — "announcement"/pre-record-date subjects are informational
# only and are intentionally not classified here, since there's no quantity or
# ISIN yet to attach them to.
_CONFIRMED_PATTERNS = [
    (re.compile(r"^(?P<company>.+?)\s*-\s*Bonus shares credited", re.IGNORECASE), "BONUS"),
    (re.compile(r"^(?P<company>.+?)\s*-\s*Split shares credited", re.IGNORECASE), "SPLIT"),
    (re.compile(r"^Listing of shares of\s+(?P<company>.+?)\s+after demerger", re.IGNORECASE), "DEMERGER"),
]

_RATIO_RE = re.compile(r"ratio\s+(?:of\s+)?(\d+)\s*:\s*(\d+)", re.IGNORECASE)
_PROPORTION_RE = re.compile(r"proportion of\s+(\d+)\s*:\s*(\d+)", re.IGNORECASE)
_FACE_VALUE_RE = re.compile(
    r"face value of[^\d]*?(\d+(?:\.\d+)?)\s*to[^\d]*?(\d+(?:\.\d+)?)", re.IGNORECASE
)


def classify_alert(subject: str, html_body: str) -> dict | None:
    """
    Classifies a Zerodha alerts@mailer.zerodha.com email. Returns None for
    anything that isn't a confirmed corporate-action credit (OTP emails,
    promos, AMC reminders, Coin notifications, pre-record-date announcements,
    etc. all return None) — callers should not insert a row for a None result.
    """
    for pattern, action_type in _CONFIRMED_PATTERNS:
        m = pattern.match(subject.strip())
        if not m:
            continue
        company = m.group("company").strip()
        body_text = strip_html(html_body)
        ratio = None
        ratio_m = _RATIO_RE.search(body_text) or _PROPORTION_RE.search(body_text)
        if ratio_m:
            ratio = f"{ratio_m.group(1)}:{ratio_m.group(2)}"
        elif action_type == "SPLIT":
            fv_m = _FACE_VALUE_RE.search(body_text)
            if fv_m:
                old_fv, new_fv = float(fv_m.group(1)), float(fv_m.group(2))
                if new_fv:
                    ratio = f"{old_fv / new_fv:g}:1"
        return {
            "action_type": action_type,
            "company_name": company,
            "ratio": ratio,
            "description": subject.strip(),
        }
    return None
