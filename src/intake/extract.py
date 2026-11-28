"""Turning a document into fields.

Errors say what should happen next, because the worker's response to Pub/Sub depends on it:
`UnreadableDocument` will never succeed (reject it, don't retry), while `TryLater` (model
quota, an outage) will (redeliver with backoff).
"""

from __future__ import annotations

import io
import re
from typing import Protocol

from pypdf import PdfReader
from pypdf.errors import PdfReadError

from intake.model import Extraction

PDF, TEXT = "application/pdf", "text/plain"
IMAGES = ("image/png", "image/jpeg", "image/tiff")


class UnreadableDocument(Exception):  # noqa: N818 - names the outcome, not the mechanism
    """Permanent: the bytes cannot be turned into a claim, however often we try."""


class TryLater(Exception):  # noqa: N818
    """Transient: quota, an outage, a timeout. Redeliver later."""

    def __init__(self, message: str, retry_after_s: int = 30) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class Extractor(Protocol):
    def extract(self, data: bytes, content_type: str) -> Extraction: ...


LABELS = {
    "policy_number": r"policy\s*(?:number|no\.?|#)",
    "claimant_name": r"(?:claimant|insured|policyholder)(?:'s)?\s*name|name\s*of\s*claimant",
    "loss_date": r"date\s*of\s*(?:loss|incident)|loss\s*date|incident\s*date",
    "amount": r"(?:estimated\s*)?(?:amount|cost|damage)(?:\s*claimed)?",
    "description": r"(?:description|what\s*happened|details)",
}


def pdf_text(data: bytes) -> str:
    try:
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    except (PdfReadError, ValueError, OSError) as exc:
        raise UnreadableDocument(f"not a readable PDF: {exc}") from exc


def text_of(data: bytes, content_type: str) -> str:
    if content_type == PDF or data[:5] == b"%PDF-":
        return pdf_text(data)
    if content_type.startswith("text/"):
        return data.decode("utf-8", errors="replace")
    raise UnreadableDocument(f"no text layer in {content_type or 'unknown type'}")


class RuleExtractor:
    """Finds `Label: value` lines. Free, deterministic, and the baseline a model must beat.
    Scanned images have no text layer, so they need a model or a person."""

    method = "rules"

    def extract(self, data: bytes, content_type: str) -> Extraction:
        if content_type in IMAGES:
            raise UnreadableDocument("an image needs a model to read it; none is configured")
        text = text_of(data, content_type)
        if not text.strip():
            raise UnreadableDocument("the document has no extractable text (a scan?)")
        fields: dict[str, str] = {}
        for name, label in LABELS.items():
            # [ \t], not \s: a blank field must not swallow the next line as its value.
            m = re.search(rf"(?im)^[ \t]*(?:{label})[ \t]*[:\-][ \t]*(\S.*?)[ \t]*$", text)
            if m:
                fields[name] = m.group(1).strip()
        return Extraction(fields=fields, method=self.method, confidence={k: 1.0 for k in fields})
