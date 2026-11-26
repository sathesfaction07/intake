"""The Cloud Run HTTP entry point.

Accepts the two shapes a storage event arrives in:

* a **Pub/Sub push** envelope from the subscription on the bucket's notification topic (the
  deployed path: the subscription owns retries and the dead-letter topic), and
* a **CloudEvent** in binary mode from an Eventarc trigger.

The response code is the instruction to the sender: 2xx acknowledges, anything else asks for
redelivery, honouring Retry-After where the sender supports it.
"""

from __future__ import annotations

import base64
import json
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from intake.model import ObjectRef
from intake.worker import Worker


def parse(headers: dict[str, str], body: dict[str, Any]) -> ObjectRef | None:
    if "message" in body:  # Pub/Sub push envelope
        msg = body["message"]
        attrs = msg.get("attributes", {})
        if attrs.get("eventType") not in (None, "OBJECT_FINALIZE"):
            return None  # deletes and metadata updates are not new documents
        data = json.loads(base64.b64decode(msg.get("data", "")) or b"{}")
        return ObjectRef.from_event(data)
    if headers.get("ce-type") == "google.cloud.storage.object.v1.finalized":
        return ObjectRef.from_event(body)
    return None


def create_app(worker: Worker) -> Starlette:
    async def receive(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"outcome": "not JSON"}, status_code=400)
        try:
            ref = parse({k.lower(): v for k, v in request.headers.items()}, body)
        except (KeyError, ValueError) as exc:
            # A malformed event will never parse; acknowledge it so it is not redelivered.
            return JSONResponse({"outcome": f"ignored malformed event: {exc}"}, status_code=200)
        if ref is None:
            return JSONResponse({"outcome": "ignored: not a new object"}, status_code=200)
        result = worker.handle(ref)
        headers = {"Retry-After": str(result.retry_after_s)} if result.retry_after_s else {}
        return JSONResponse(
            {"key": ref.key, "outcome": result.outcome}, status_code=result.status, headers=headers
        )

    async def healthz(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    return Starlette(routes=[Route("/", receive, methods=["POST"]), Route("/healthz", healthz)])
