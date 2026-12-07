import shutil

from investplan.parsers.base import UnknownFormatError
from investplan.parsers.zerodha.v1_orderlevel import ZerodhaV1OrderLevel
from investplan.parsers.zerodha.v2_isin_summary import ZerodhaV2IsinSummary

# Order matters: more specific/newer formats first. v1's detector can also
# fire on v2 documents (the newer format's Annexure page has an order-level
# table too), so v2 must be tried first and win on match.
_PARSERS = [
    ZerodhaV2IsinSummary(),
    ZerodhaV1OrderLevel(),
    # groww/... parsers get appended here later, same pattern.
    # A future dynamic/LLM-generated parser gets appended here too, once
    # promoted from unknown_formats/ through the (not-yet-built) validation
    # pipeline described in the design doc — same interface, no rework needed.
]


def parse_contract_note(pdf, message_id: str, pdf_path: str):
    for parser in _PARSERS:
        if parser.detect(pdf):
            return parser.parse(pdf, message_id), parser.name

    # No known format matched — this is the seam where the dynamic layer
    # will eventually plug in. For now: don't guess, don't skip silently,
    # just preserve the document for inspection.
    dest = f"unknown_formats/{message_id}.pdf"
    shutil.copy(pdf_path, dest)
    raise UnknownFormatError(message_id)
