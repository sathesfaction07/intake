"""Reading documents with Gemini: typed PDFs, scans and photos, into the claim's fields.

The model gets the document itself (PDF or image bytes, no separate OCR step) and returns
structured output against a fixed schema: each field's value exactly as written, or an empty
string when the form leaves it blank, and a confidence. Values are never inferred: a blank
field must come back blank, because a made-up policy number routed automatically is worse
than a field a person fills in.

Failures map onto what the worker should do next:
* quota (429), server errors (5xx) and network failures raise `TryLater`, so Pub/Sub
  redelivers with backoff;
* a document the model rejects as invalid (400) raises `UnreadableDocument`: retrying the
  same bytes cannot help.

On Cloud Run the client uses Vertex AI with the service's own identity (no key). Locally and
in the evaluation it uses a Gemini API key from the environment, on the free tier.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

from intake.extract import IMAGES, PDF, TryLater, UnreadableDocument
from intake.model import FIELDS, Extraction

DEFAULT_MODEL = "gemini-3.1-flash-lite"

CLAIM_PROMPT = """You are reading an insurance claim document (a typed form, a scan or a photo).
Extract these fields exactly as written on the document:
- policy_number: the policy number
- claimant_name: the name of the person making the claim
- loss_date: the date the loss or incident happened
- amount: the amount claimed or the estimated cost
- description: what happened, in the document's own words
Copy values exactly, including formatting. If a field is not on the document or is left
blank, return an empty string for it. Never guess or infer a value that is not written.
For each field also give your confidence from 0 to 1 that the value is exactly right
(for an empty value: that the field really is blank or absent)."""


def _schema(names: list[str]) -> dict[str, Any]:
    field = {
        "type": "object",
        "properties": {"value": {"type": "string"}, "confidence": {"type": "number"}},
        "required": ["value", "confidence"],
    }
    return {
        "type": "object",
        "properties": {n: field for n in names},
        "required": list(names),
    }


def client_from_env() -> Any:
    from google import genai

    if os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"):
        return genai.Client()
    return genai.Client(
        vertexai=True,
        project=os.environ["GOOGLE_CLOUD_PROJECT"],
        location=os.environ.get("INTAKE_VERTEX_LOCATION", "europe-west1"),
    )


def _retry_after(text: str, default: int = 30) -> int:
    m = re.search(r"retry in (\d+(?:\.\d+)?)s|retryDelay'?: '?(\d+)", text)
    if not m:
        return default
    return int(float(m.group(1) or m.group(2))) + 1


NETWORK_ERRORS = {
    "ConnectError",
    "ConnectTimeout",
    "ReadTimeout",
    "ReadError",
    "WriteError",
    "PoolTimeout",
    "RemoteProtocolError",
    "TimeoutError",
    "ConnectionError",
}


def _network_failure(e: BaseException) -> bool:
    return isinstance(e, OSError) or any(c.__name__ in NETWORK_ERRORS for c in type(e).__mro__)


def generate_json(
    client: Any, model: str, data: bytes, mime: str, prompt: str, schema: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, int]]:
    """One structured call on one document. Returns the parsed JSON and token usage."""
    from google.genai import errors, types

    try:
        r = client.models.generate_content(
            model=model,
            contents=[types.Part.from_bytes(data=data, mime_type=mime), prompt],
            config=types.GenerateContentConfig(
                temperature=0,
                response_mime_type="application/json",
                response_json_schema=schema,
            ),
        )
    except errors.ClientError as e:
        if e.code == 429:
            raise TryLater(f"model quota: {e.message}", _retry_after(str(e))) from e
        if e.code == 400:
            raise UnreadableDocument(f"the model cannot read this document: {e.message}") from e
        raise
    except errors.ServerError as e:
        raise TryLater(f"model unavailable ({e.code})") from e
    except Exception as e:
        if _network_failure(e):  # DNS, connect, timeouts: the model was never reached
            raise TryLater(f"cannot reach the model: {type(e).__name__}") from e
        raise
    try:
        parsed = json.loads(r.text or "")
    except json.JSONDecodeError as e:
        raise TryLater("the model returned malformed JSON") from e
    u = r.usage_metadata
    usage = {
        "input_tokens": int(getattr(u, "prompt_token_count", 0) or 0),
        "output_tokens": int(getattr(u, "candidates_token_count", 0) or 0),
    }
    return parsed, usage


def _mime(data: bytes, content_type: str) -> str:
    if content_type == PDF or data[:5] == b"%PDF-":
        return PDF
    if content_type in IMAGES:
        return content_type
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    raise UnreadableDocument(f"cannot send {content_type or 'unknown type'} to the model")


class GeminiExtractor:
    """The claim's fields from any document, with a confidence for each."""

    def __init__(self, client: Any = None, model: str = DEFAULT_MODEL) -> None:
        self.client = client if client is not None else client_from_env()
        self.model = model
        self.method = model

    def extract(self, data: bytes, content_type: str) -> Extraction:
        mime = _mime(data, content_type)
        parsed, usage = generate_json(
            self.client, self.model, data, mime, CLAIM_PROMPT, _schema(list(FIELDS))
        )
        fields, confidence = {}, {}
        for name in FIELDS:
            item = parsed.get(name) or {}
            value = str(item.get("value", "")).strip()
            if value:
                fields[name] = value
                confidence[name] = max(0.0, min(1.0, float(item.get("confidence", 0) or 0)))
        medium = "text" if mime == PDF else "image"
        return Extraction(
            fields=fields, method=self.method, confidence=confidence, usage=usage, medium=medium
        )


FORM_PROMPT = """This is a scanned form. For each of the field labels below, find the label on
the form and return the value filled in for it, copied exactly as written (keep the original
spelling, punctuation and capitalisation; join a value that spans several lines with single
spaces). If the field is left blank on the form, return an empty string. Never guess.
Also give your confidence from 0 to 1 that each value is exactly right.

The labels, by key:
{labels}"""


def read_form(
    client: Any, model: str, image: bytes, labels: list[str], mime: str = "image/png"
) -> tuple[list[tuple[str, float]], dict[str, int]]:
    """The value and confidence for each label on a form, in the order given."""
    keys = [f"f{i}" for i in range(len(labels))]
    listing = "\n".join(f"{k}: {label}" for k, label in zip(keys, labels, strict=True))
    parsed, usage = generate_json(
        client, model, image, mime, FORM_PROMPT.format(labels=listing), _schema(keys)
    )
    out = []
    for k in keys:
        item = parsed.get(k) or {}
        conf = max(0.0, min(1.0, float(item.get("confidence", 0) or 0)))
        out.append((str(item.get("value", "")).strip(), conf))
    return out, usage
