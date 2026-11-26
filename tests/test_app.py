"""The HTTP entry point: both event shapes, and status codes that steer Pub/Sub."""

import base64
import json
from datetime import date

from starlette.testclient import TestClient

from docs import claim_pdf
from intake.adapters.memory import MemoryBlobs, MemoryRouter, MemoryState
from intake.app import create_app
from intake.extract import RuleExtractor, TryLater
from intake.worker import Worker


def _setup(extractor=None):
    blobs, router = MemoryBlobs(), MemoryRouter()
    blobs.put("inbox", "a.pdf", "5", claim_pdf())
    worker = Worker(
        blobs, MemoryState(), router, extractor or RuleExtractor(), today=lambda: date(2025, 6, 1)
    )
    return TestClient(create_app(worker)), router


OBJECT = {
    "bucket": "inbox",
    "name": "a.pdf",
    "generation": "5",
    "contentType": "application/pdf",
    "size": "1234",
}


def _push(event_type="OBJECT_FINALIZE"):
    return {
        "message": {
            "data": base64.b64encode(json.dumps(OBJECT).encode()).decode(),
            "attributes": {"eventType": event_type},
            "messageId": "1",
        },
        "subscription": "projects/p/subscriptions/s",
    }


def test_pubsub_push_is_processed_and_acknowledged():
    client, router = _setup()
    r = client.post("/", json=_push())
    assert r.status_code == 200 and r.json()["outcome"] == "processed: auto"
    assert router.keys("auto") == ["inbox/a.pdf#5"]


def test_cloudevent_from_eventarc_is_processed():
    client, router = _setup()
    headers = {
        "ce-type": "google.cloud.storage.object.v1.finalized",
        "ce-id": "1",
        "ce-source": "//storage.googleapis.com/projects/_/buckets/inbox",
        "ce-specversion": "1.0",
    }
    assert client.post("/", json=OBJECT, headers=headers).status_code == 200
    assert router.keys("auto") == ["inbox/a.pdf#5"]


def test_deletes_are_ignored_and_acknowledged():
    client, router = _setup()
    r = client.post("/", json=_push("OBJECT_DELETE"))
    assert r.status_code == 200 and "ignored" in r.json()["outcome"]
    assert router.keys("auto") == []


def test_malformed_events_are_acknowledged_so_they_do_not_loop():
    client, _ = _setup()
    assert (
        client.post("/", json={"message": {"data": base64.b64encode(b"{}").decode()}}).status_code
        == 200
    )
    assert client.post("/", content=b"not json").status_code == 400


def test_transient_failures_ask_for_redelivery_with_retry_after():
    class Quota:
        def extract(self, data, content_type):
            raise TryLater("429 from the model", retry_after_s=45)

    client, _ = _setup(Quota())
    r = client.post("/", json=_push())
    assert r.status_code == 503 and r.headers["retry-after"] == "45"


def test_health():
    client, _ = _setup()
    assert client.get("/healthz").json() == {"status": "ok"}
