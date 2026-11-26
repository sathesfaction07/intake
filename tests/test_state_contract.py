"""The state-store contract, run against the in-memory store and, when the emulators are
running, against Firestore, Cloud Storage and Pub/Sub. CI starts the emulators."""

import json
import os
import uuid

import pytest

from intake.adapters.memory import MemoryState

EMULATORS = all(
    os.environ.get(v)
    for v in ("FIRESTORE_EMULATOR_HOST", "STORAGE_EMULATOR_HOST", "PUBSUB_EMULATOR_HOST")
)
PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "intake-test")


def _firestore():
    from google.cloud import firestore

    from intake.adapters.gcp import FirestoreState

    return FirestoreState(firestore.Client(project=PROJECT), collection=f"t{uuid.uuid4().hex}")


@pytest.fixture(params=["memory", pytest.param("firestore", marks=pytest.mark.emulator)])
def state(request):
    if request.param == "memory":
        return MemoryState()
    if not EMULATORS:
        pytest.skip("emulators not running (CI runs them)")
    return _firestore()


KEY = "inbox/claim.pdf#17"


def test_first_acquire_wins_and_a_second_is_busy(state):
    a = state.acquire(KEY, "w1", now=100, ttl_s=60)
    b = state.acquire(KEY, "w2", now=101, ttl_s=60)
    assert a.status == "acquired" and a.token
    assert b.status == "busy"


def test_an_expired_lease_is_taken_over_and_the_old_token_fenced(state):
    old = state.acquire(KEY, "w1", now=100, ttl_s=60)
    new = state.acquire(KEY, "w2", now=200, ttl_s=60)
    assert new.status == "acquired"
    assert state.save_outcome(KEY, old.token, {"key": KEY}) is False
    assert state.save_outcome(KEY, new.token, {"key": KEY}) is True
    assert state.get(KEY)["attempts"] == 2


def test_outbox_states(state):
    lease = state.acquire(KEY, "w1", now=100, ttl_s=60)
    state.save_outcome(KEY, lease.token, {"key": KEY, "decision": {"route": "auto"}})
    again = state.acquire(KEY, "w2", now=101, ttl_s=60)
    assert again.status == "extracted" and again.record["outcome"]["decision"]["route"] == "auto"
    state.mark_routed(KEY)
    assert state.acquire(KEY, "w3", now=102, ttl_s=60).status == "done"


def test_failures_release_the_lease_for_an_immediate_retry(state):
    lease = state.acquire(KEY, "w1", now=100, ttl_s=60)
    assert state.record_failure(KEY, lease.token, "boom") == 1
    assert state.acquire(KEY, "w2", now=101, ttl_s=60).status == "acquired"
    assert state.get(KEY)["errors"] == ["boom"]
    assert state.record_failure(KEY, "stale-token", "ignored") == 0


@pytest.mark.emulator
@pytest.mark.skipif(not EMULATORS, reason="emulators not running (CI runs them)")
def test_end_to_end_on_the_emulators():
    """A file in a bucket, through the worker, to a Pub/Sub route, with state in Firestore."""
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import pubsub_v1, storage

    from docs import claim_pdf
    from intake.adapters.gcp import GcsBlobs, PubSubRouter
    from intake.extract import RuleExtractor
    from intake.model import ObjectRef
    from intake.worker import Worker

    gcs = storage.Client(project=PROJECT, credentials=AnonymousCredentials())
    bucket = gcs.create_bucket(f"inbox-{uuid.uuid4().hex[:8]}")
    blob = bucket.blob("claim.pdf")
    blob.upload_from_string(claim_pdf(), content_type="application/pdf")
    blob.reload()

    publisher, subscriber = pubsub_v1.PublisherClient(), pubsub_v1.SubscriberClient()
    prefix = f"t{uuid.uuid4().hex[:6]}"
    subs = {}
    for route in ("auto", "review", "rejected"):
        topic = publisher.create_topic(name=publisher.topic_path(PROJECT, f"{prefix}-{route}"))
        sub = subscriber.subscription_path(PROJECT, f"{prefix}-{route}-sub")
        subscriber.create_subscription(name=sub, topic=topic.name)
        subs[route] = sub

    worker = Worker(
        GcsBlobs(gcs), _firestore(), PubSubRouter(PROJECT, prefix, publisher), RuleExtractor()
    )
    ref = ObjectRef(bucket.name, "claim.pdf", str(blob.generation), "application/pdf")
    assert worker.handle(ref).status == 200
    assert worker.handle(ref).outcome == "duplicate"

    pulled = subscriber.pull(subscription=subs["auto"], max_messages=10, timeout=10)
    assert len(pulled.received_messages) == 1
    msg = pulled.received_messages[0].message
    assert msg.attributes["key"] == ref.key
    assert json.loads(msg.data)["decision"]["normalised"]["policy_number"] == "AU10007919"
