"""From extracted fields to a route: auto, review, or rejected.

Only documents where every field is present, parses, and passes the business rules go to
`auto`. Everything else goes to a person with the reasons attached, so reviewers start from
what is wrong rather than re-reading the whole document.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from intake.model import FIELDS, Decision, Extraction

POLICY_NO = re.compile(r"^[A-Z]{2}\d{8}$")
AUTO_LIMIT = Decimal("5000.00")  # above this, an adjuster looks regardless
MIN_CONFIDENCE = 0.8
DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%d %B %Y", "%B %d, %Y", "%d %b %Y", "%b %d, %Y")


def parse_date(value: str) -> date | None:
    value = " ".join(value.replace(",", ", ").split()).replace(" ,", ",")
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    return None


def parse_amount(value: str) -> Decimal | None:
    cleaned = re.sub(r"(?i)usd|\$|,|\s", "", value)
    try:
        amount = Decimal(cleaned)
    except InvalidOperation:
        return None
    return amount.quantize(Decimal("0.01")) if amount > 0 else None


def decide(extraction: Extraction, today: date) -> Decision:
    f = extraction.fields
    reasons: list[str] = []
    norm: dict[str, Any] = {}

    missing = [k for k in FIELDS if not f.get(k)]
    reasons += [f"missing {k}" for k in missing]

    if f.get("policy_number"):
        pn = f["policy_number"].replace(" ", "").upper()
        if POLICY_NO.match(pn):
            norm["policy_number"] = pn
        else:
            reasons.append("policy number is not two letters and eight digits")
    if f.get("loss_date"):
        d = parse_date(f["loss_date"])
        if d is None:
            reasons.append(f"cannot read the loss date {f['loss_date']!r}")
        elif d > today:
            reasons.append("loss date is in the future")
        else:
            norm["loss_date"] = d.isoformat()
    if f.get("amount"):
        a = parse_amount(f["amount"])
        if a is None:
            reasons.append(f"cannot read the amount {f['amount']!r}")
        else:
            norm["amount"] = f"{a:.2f}"
            if a > AUTO_LIMIT:
                reasons.append(f"amount over the automatic limit of {AUTO_LIMIT}")
    for k in ("claimant_name", "description"):
        if f.get(k):
            norm[k] = " ".join(f[k].split())
    low = [k for k, c in extraction.confidence.items() if c < MIN_CONFIDENCE]
    reasons += [f"low confidence in {k}" for k in sorted(low)]
    # Measured (reports/extraction.md): on real scans the model reads 78% of fields exactly
    # and rates almost all of them 0.99 or higher, so its confidence cannot tell a reviewer
    # which ones are wrong. A scan's fields are a pre-filled draft, never routed alone.
    if extraction.medium == "image":
        reasons.append("read from a scanned image: a reviewer confirms the fields")

    return Decision(route="review" if reasons else "auto", reasons=reasons, normalised=norm)


def rejected(reason: str) -> Decision:
    return Decision(route="rejected", reasons=[reason])
