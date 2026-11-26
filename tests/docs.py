"""Synthetic claim documents for pipeline tests (the extraction evaluation uses real forms)."""

from __future__ import annotations

from fpdf import FPDF

GOOD = {
    "Policy number": "AU10007919",
    "Claimant name": "Maria Garcia",
    "Date of loss": "2025-05-03",
    "Estimated amount": "$1,840.00",
    "Description": "Rear-ended at a stop light on Oak St; rear bumper and trunk damaged.",
}


def claim_pdf(fields: dict[str, str] | None = None, title: str = "Claim form") -> bytes:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=16)
    pdf.cell(0, 10, title, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=11)
    for label, value in (GOOD if fields is None else fields).items():
        pdf.cell(0, 8, f"{label}: {value}", new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def blank_pdf() -> bytes:
    """A scanned page: a PDF with no text layer."""
    pdf = FPDF()
    pdf.add_page()
    pdf.rect(20, 20, 100, 60)
    return bytes(pdf.output())


CORRUPT = b"%PDF-1.4\n this is not really a pdf \x00\x01\x02"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
