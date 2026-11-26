"""Process one delivery of one document, exactly once.

Pub/Sub delivers at least once, and a Cloud Run instance can die mid-document. The worker
makes the overall effect exactly once with three pieces:

1. **A lease per document version.** `acquire` is atomic: a duplicate delivery finds the
   document busy or done. A dead worker's lease expires and the next delivery takes over; its
   token fences the dead worker out if it comes back.
2. **An outbox.** The outcome is saved before it is routed. A crash between the two is
   repaired by the next delivery, which re-sends the stored outcome without calling the model
   again (the expensive, non-deterministic step happens once).
3. **Errors that say what to do.** Unreadable files are rejected, not retried; quota and
   outages get 503 and are redelivered; anything unexpected gets 500 and, after the
   subscription's maximum attempts, lands in the dead-letter queue.

Backpressure: past `max_in_flight` concurrent documents the worker answers 429 at once, so
Pub/Sub slows down instead of the instance queueing work it cannot finish.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from intake.config import LEASE_TTL_S
from intake.extract import Extractor, TryLater, UnreadableDocument
from intake.model import ObjectRef, Outcome
from intake.ports import BlobStore, Router, StateStore
from intake.validate import decide, rejected


@dataclass
class Result:
    status: int
    outcome: str
    retry_after_s: int | None = None


class Worker:
    def __init__(
        self,
        blobs: BlobStore,
        state: StateStore,
        router: Router,
        extractor: Extractor,
        clock: Callable[[], float] = time.time,
        today: Callable[[], date] = date.today,
        lease_ttl_s: float = LEASE_TTL_S,
        max_in_flight: int = 4,
        worker_id: str = "",
    ) -> None:
        self.blobs, self.state, self.router, self.extractor = blobs, state, router, extractor
        self.clock, self.today = clock, today
        self.lease_ttl_s = lease_ttl_s
        self.worker_id = worker_id or f"worker-{os.getpid()}"
        self._slots = threading.BoundedSemaphore(max_in_flight)
        self.extractions = 0  # model or rule calls actually made

    def handle(self, ref: ObjectRef) -> Result:
        if not self._slots.acquire(blocking=False):
            return Result(429, "at capacity", retry_after_s=10)
        try:
            return self._handle(ref)
        finally:
            self._slots.release()

    def _handle(self, ref: ObjectRef) -> Result:
        lease = self.state.acquire(ref.key, self.worker_id, self.clock(), self.lease_ttl_s)
        if lease.status == "done":
            return Result(200, "duplicate")
        if lease.status == "busy":
            return Result(429, "another worker holds this document", retry_after_s=30)
        if lease.status == "extracted":
            assert lease.record is not None
            return self._route(Outcome.from_dict(lease.record["outcome"]), "rerouted")

        try:
            data = self.blobs.read(ref.bucket, ref.name, ref.generation)
            self.extractions += 1
            extraction = self.extractor.extract(data, ref.content_type)
            outcome = Outcome(ref.key, extraction, decide(extraction, self.today()))
        except FileNotFoundError:
            outcome = Outcome(ref.key, None, rejected("the file was deleted before processing"))
        except UnreadableDocument as exc:
            outcome = Outcome(ref.key, None, rejected(str(exc)))
        except TryLater as exc:
            self.state.record_failure(ref.key, lease.token, f"try later: {exc}")
            return Result(503, "try later", retry_after_s=exc.retry_after_s)
        except Exception as exc:
            self.state.record_failure(ref.key, lease.token, f"{type(exc).__name__}: {exc}")
            return Result(500, f"unexpected error: {type(exc).__name__}")

        if not self.state.save_outcome(ref.key, lease.token, outcome.to_dict()):
            return Result(200, "fenced: another worker took over this document")
        return self._route(outcome, "processed")

    def _route(self, outcome: Outcome, label: str) -> Result:
        try:
            self.router.publish(outcome.decision.route, outcome.key, outcome.to_dict())
        except Exception:
            # The outcome is stored; the next delivery re-sends it without re-extracting.
            return Result(503, "routing failed; outcome kept", retry_after_s=5)
        self.state.mark_routed(outcome.key)
        return Result(200, f"{label}: {outcome.decision.route}")
