"""Exactly-once under the failures Pub/Sub and Cloud Run actually produce."""

from datetime import date

import pytest

from docs import CORRUPT, GOOD, PNG, blank_pdf, claim_pdf
from intake import config
from intake.adapters.memory import MemoryBlobs, MemoryRouter, MemoryState
from intake.extract import RuleExtractor, TryLater
from intake.model import ObjectRef
from intake.simulate import Subscription, WorkerCrashed
from intake.worker import Worker

TODAY = date(2025, 6, 1)


class Harness:
    def __init__(self, extractor=None, **worker_options):
        self.clock = [1_000_000.0]
        self.blobs, self.state, self.router = MemoryBlobs(), MemoryState(), MemoryRouter()
        self.worker = Worker(
            self.blobs,
            self.state,
            self.router,
            extractor or RuleExtractor(),
            clock=lambda: self.clock[0],
            today=lambda: TODAY,
            **worker_options,
        )
        self.sub = Subscription(self.worker, self.clock)
        self.generation = 0

    def upload(self, name, data, content_type="application/pdf"):
        self.generation += 1
        ref = ObjectRef("inbox", name, str(self.generation), content_type, len(data))
        self.blobs.put(ref.bucket, ref.name, ref.generation, data)
        return ref

    def routed(self):
        return {r: self.router.keys(r) for r in ("auto", "review", "rejected")}


class Flaky:
    """An extractor that fails in a chosen way on chosen calls, then behaves."""

    def __init__(self, failures):
        self.inner, self.failures, self.calls = RuleExtractor(), list(failures), 0

    def extract(self, data, content_type):
        self.calls += 1
        if self.failures:
            failure = self.failures.pop(0)
            if failure is not None:
                raise failure
        return self.inner.extract(data, content_type)


def test_a_clean_claim_is_routed_automatically_with_normalised_fields():
    h = Harness()
    ref = h.upload("a.pdf", claim_pdf())
    h.sub.publish(ref)
    h.sub.run()
    assert h.router.keys("auto") == [ref.key]
    payload = h.router.messages["auto"][0][1]
    assert payload["decision"]["normalised"] == {
        "policy_number": "AU10007919",
        "loss_date": "2025-05-03",
        "amount": "1840.00",
        "claimant_name": "Maria Garcia",
        "description": GOOD["Description"],
    }


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"Policy number": "AU1000"}, "policy number"),
        ({"Date of loss": "2026-01-01"}, "future"),
        ({"Estimated amount": "$12,000"}, "automatic limit"),
        ({"Date of loss": "sometime in May"}, "cannot read the loss date"),
    ],
)
def test_problems_go_to_review_with_the_reason(change, reason):
    h = Harness()
    h.sub.publish(h.upload("b.pdf", claim_pdf({**GOOD, **change})))
    h.sub.run()
    ((_key, payload),) = h.router.messages["review"]
    assert any(reason in r for r in payload["decision"]["reasons"])


def test_a_missing_field_goes_to_review():
    h = Harness()
    fields = {k: v for k, v in GOOD.items() if k != "Claimant name"}
    h.sub.publish(h.upload("c.pdf", claim_pdf(fields)))
    h.sub.run()
    assert "missing claimant_name" in h.router.messages["review"][0][1]["decision"]["reasons"]


@pytest.mark.parametrize(
    ("data", "content_type", "why"),
    [
        (CORRUPT, "application/pdf", "not a readable PDF"),
        (blank_pdf(), "application/pdf", "no extractable text"),
        (PNG, "image/png", "needs a model"),
    ],
)
def test_unreadable_files_are_rejected_once_not_retried(data, content_type, why):
    h = Harness()
    h.sub.publish(h.upload("x", data, content_type))
    h.sub.run()
    assert len(h.sub.log) == 1 and h.sub.dead_letter == []
    assert why in h.router.messages["rejected"][0][1]["decision"]["reasons"][0]


def test_duplicate_deliveries_produce_one_outcome():
    h = Harness()
    ref = h.upload("d.pdf", claim_pdf())
    for _ in range(3):
        h.sub.publish(ref)
    h.sub.run()
    assert h.routed()["auto"] == [ref.key]
    assert h.worker.extractions == 1


def test_a_worker_dying_mid_document_loses_nothing_and_duplicates_nothing():
    h = Harness(extractor=Flaky([WorkerCrashed()]), lease_ttl_s=30)
    ref = h.upload("e.pdf", claim_pdf())
    h.sub.publish(ref)
    h.sub.run()
    results = [d.result.outcome if d.result else "crashed" for d in h.sub.log]
    assert results[0] == "crashed" and results[-1].startswith("processed")
    assert h.routed()["auto"] == [ref.key]


def test_a_redelivery_before_the_dead_workers_lease_expires_waits():
    h = Harness(extractor=Flaky([WorkerCrashed()]))
    h.sub.ack_deadline_s = 30  # redelivered while the dead worker's lease is still live
    ref = h.upload("f.pdf", claim_pdf())
    h.sub.publish(ref)
    h.sub.run()
    outcomes = [d.result.outcome if d.result else "crashed" for d in h.sub.log]
    assert "another worker holds this document" in outcomes
    assert h.routed()["auto"] == [ref.key]


def test_a_lease_longer_than_the_retry_window_strands_documents():
    # The trap the timing rule in intake.config exists to avoid.
    h = Harness(extractor=Flaky([WorkerCrashed()]), lease_ttl_s=3_000)
    h.sub.max_attempts = 5
    ref = h.upload("f2.pdf", claim_pdf())
    h.sub.publish(ref)
    h.sub.run()
    assert h.sub.dead_letter == [ref] and h.routed()["auto"] == []
    assert not config.lease_fits(3_000, max_attempts=5)


def test_the_configured_timings_satisfy_the_rule():
    assert config.lease_fits()
    assert config.ACK_DEADLINE_S > config.PROCESSING_TIMEOUT_S


def test_a_routing_failure_reuses_the_stored_outcome():
    h = Harness()
    h.router.fail_next = 1
    ref = h.upload("g.pdf", claim_pdf())
    h.sub.publish(ref)
    h.sub.run()
    assert [d.result.status for d in h.sub.log] == [503, 200]
    assert h.sub.log[-1].result.outcome.startswith("rerouted")
    assert h.worker.extractions == 1  # the model is never called twice for one document
    assert h.routed()["auto"] == [ref.key]


def test_quota_errors_are_retried_with_backoff_then_succeed():
    h = Harness(extractor=Flaky([TryLater("429", 60), TryLater("429", 60)]))
    ref = h.upload("h.pdf", claim_pdf())
    h.sub.publish(ref)
    start = h.clock[0]
    h.sub.run()
    assert [d.result.status for d in h.sub.log] == [503, 503, 200]
    assert h.clock[0] - start >= 10 + 20  # the subscription's own exponential backoff
    assert h.routed()["auto"] == [ref.key]


def test_persistent_failures_end_in_the_dead_letter_queue():
    h = Harness(extractor=Flaky([RuntimeError("bug")] * config.MAX_DELIVERY_ATTEMPTS))
    ref = h.upload("i.pdf", claim_pdf())
    h.sub.publish(ref)
    h.sub.run()
    assert h.sub.dead_letter == [ref] and len(h.sub.log) == config.MAX_DELIVERY_ATTEMPTS
    assert h.state.get(ref.key)["errors"][-1] == "RuntimeError: bug"
    assert h.routed() == {"auto": [], "review": [], "rejected": []}


def test_a_reupload_is_a_new_document():
    h = Harness()
    first = h.upload("same.pdf", claim_pdf())
    second = h.upload("same.pdf", claim_pdf({**GOOD, "Estimated amount": "$9,999"}))
    h.sub.publish(first)
    h.sub.publish(second)
    h.sub.run()
    assert h.routed()["auto"] == [first.key] and h.routed()["review"] == [second.key]


def test_a_fenced_worker_cannot_overwrite_the_new_owner():
    h = Harness()
    ref = h.upload("j.pdf", claim_pdf())
    old = h.state.acquire(ref.key, "old", now=0, ttl_s=10)
    new = h.state.acquire(ref.key, "new", now=100, ttl_s=10)  # old lease expired
    assert old.status == new.status == "acquired"
    assert not h.state.save_outcome(ref.key, old.token, {"key": ref.key})
    assert h.state.save_outcome(ref.key, new.token, {"key": ref.key})


def test_capacity_limit_answers_429_instead_of_queueing():
    h = Harness(max_in_flight=1)
    ref = h.upload("k.pdf", claim_pdf())
    assert h.worker._slots.acquire(blocking=False)  # one document already in flight
    result = h.worker.handle(ref)
    assert result.status == 429 and result.retry_after_s
    h.worker._slots.release()
    assert h.worker.handle(ref).status == 200


def test_a_hundred_documents_with_chaos_each_settle_exactly_once():
    import random

    rng = random.Random(7)
    failures = [
        rng.choice([None, None, None, WorkerCrashed(), TryLater("429", 30)]) for _ in range(400)
    ]
    h = Harness(extractor=Flaky(failures), lease_ttl_s=45)
    h.router.fail_next = 5
    refs = []
    for i in range(100):
        amount = "$900" if i % 3 else "$7,500"
        ref = h.upload(f"doc{i}.pdf", claim_pdf({**GOOD, "Estimated amount": amount}))
        refs.append(ref)
        h.sub.publish(ref)
        if i % 4 == 0:
            h.sub.publish(ref)  # duplicate delivery
    h.sub.run()
    routed = h.routed()
    all_keys = routed["auto"] + routed["review"] + routed["rejected"]
    settled = set(all_keys) | {r.key for r in h.sub.dead_letter}
    assert settled == {r.key for r in refs}
    assert len(all_keys) == len(set(all_keys))  # never routed twice
    dead = {r.key for r in h.sub.dead_letter}
    big = {r.key for i, r in enumerate(refs) if i % 3 == 0}
    assert set(routed["review"]) == big - dead  # every live $7,500 claim reached a person
    assert set(routed["auto"]) == {r.key for r in refs} - big - dead
