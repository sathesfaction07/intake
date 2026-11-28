"""What flows through the pipeline."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

FIELDS = ("policy_number", "claimant_name", "loss_date", "amount", "description")


@dataclass(frozen=True)
class ObjectRef:
    """One version of one uploaded file. A re-upload under the same name is a new
    generation, and so a new document."""

    bucket: str
    name: str
    generation: str
    content_type: str = ""
    size: int = 0

    @property
    def key(self) -> str:
        return f"{self.bucket}/{self.name}#{self.generation}"

    @property
    def doc_id(self) -> str:  # safe as a Firestore document id
        return self.key.replace("/", "|")

    @classmethod
    def from_event(cls, data: dict[str, Any]) -> ObjectRef:
        """From a Cloud Storage `object.finalized` CloudEvent payload."""
        return cls(
            bucket=str(data["bucket"]),
            name=str(data["name"]),
            generation=str(data["generation"]),
            content_type=str(data.get("contentType", "")),
            size=int(data.get("size", 0) or 0),
        )


@dataclass
class Extraction:
    fields: dict[str, str]
    method: str  # "rules" or a model name
    confidence: dict[str, float] = field(default_factory=dict)
    usage: dict[str, int] = field(default_factory=dict)
    medium: str = "text"  # "text" (a PDF's text layer or a typed PDF) or "image" (a scan)


@dataclass
class Decision:
    route: str  # auto | review | rejected
    reasons: list[str]
    normalised: dict[str, Any] = field(default_factory=dict)


@dataclass
class Outcome:
    key: str
    extraction: Extraction | None
    decision: Decision

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Outcome:
        ex = d.get("extraction")
        return cls(
            key=d["key"],
            extraction=Extraction(**ex) if ex else None,
            decision=Decision(**d["decision"]),
        )
