from abc import ABC, abstractmethod

from investplan.models import Transaction


class ContractNoteParser(ABC):
    """
    Interface every format-specific parser must satisfy — both the fixed
    parsers built now and any dynamically-generated parser added later by
    the (future) unknown-format pipeline. Nothing outside this file should
    know or care which category a given parser belongs to.
    """

    name: str  # unique id, e.g. "zerodha_v1_orderlevel"

    @abstractmethod
    def detect(self, pdf) -> bool:
        """Return True if this parser's format signature is present in the document.

        Receives the open pdfplumber.PDF so each parser can check whatever's
        actually distinctive for its format (table headers are far more
        reliable than boilerplate text, which is often shared across format
        versions from the same broker).
        """
        raise NotImplementedError

    @abstractmethod
    def parse(self, pdf, message_id: str) -> list[Transaction]:
        """Given an open, decrypted pdfplumber.PDF object, return structured transactions."""
        raise NotImplementedError


class UnknownFormatError(Exception):
    """Raised when no registered parser's detect() matches a document.

    This is the seam the future dynamic/LLM-based parser-generation layer
    plugs into: today it just means "save to unknown_formats/ and stop,"
    later it means "hand off to the code-gen + validation pipeline."
    """

    def __init__(self, message_id: str):
        self.message_id = message_id
        super().__init__(f"No known parser matched contract note {message_id}")
