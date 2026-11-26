"""A Pub/Sub push subscription, simulated, for failure testing.

Mirrors the behaviour that matters: at-least-once delivery; redelivery with exponential
backoff (10 s to 600 s) on any non-2xx, or after the ack deadline when the endpoint never
answers (a crashed instance); Retry-After honoured; and after `max_attempts` deliveries the
message goes to the dead-letter topic. Like Pub/Sub push, it ignores Retry-After and uses
the subscription's own backoff (set `honour_retry_after` to model a sender that reads it,
such as Cloud Tasks). Time is simulated, so a day of retries runs in milliseconds.
"""

from __future__ import annotations

import heapq
import itertools
from dataclasses import dataclass, field

from intake import config
from intake.model import ObjectRef
from intake.worker import Result, Worker


class WorkerCrashed(BaseException):
    """Raised from inside a worker to simulate the instance dying mid-document."""


@dataclass
class Delivery:
    ref: ObjectRef
    attempt: int
    result: Result | None  # None: the instance died, no response


@dataclass
class Subscription:
    worker: Worker
    clock: list[float]
    max_attempts: int = config.MAX_DELIVERY_ATTEMPTS
    ack_deadline_s: float = config.ACK_DEADLINE_S
    min_backoff_s: float = config.MIN_BACKOFF_S
    max_backoff_s: float = config.MAX_BACKOFF_S
    honour_retry_after: bool = False
    log: list[Delivery] = field(default_factory=list)
    dead_letter: list[ObjectRef] = field(default_factory=list)
    _queue: list[tuple[float, int, ObjectRef, int]] = field(default_factory=list)
    _seq: itertools.count = field(default_factory=itertools.count)

    def publish(self, ref: ObjectRef, at: float | None = None) -> None:
        when = self.clock[0] if at is None else at
        heapq.heappush(self._queue, (when, next(self._seq), ref, 1))

    def _redeliver(self, ref: ObjectRef, attempt: int, delay: float) -> None:
        if attempt >= self.max_attempts:
            self.dead_letter.append(ref)
            return
        heapq.heappush(self._queue, (self.clock[0] + delay, next(self._seq), ref, attempt + 1))

    def run(self, max_steps: int = 10_000) -> None:
        for _ in range(max_steps):
            if not self._queue:
                return
            when, _, ref, attempt = heapq.heappop(self._queue)
            self.clock[0] = max(self.clock[0], when)
            try:
                result: Result | None = self.worker.handle(ref)
            except WorkerCrashed:
                result = None
            self.log.append(Delivery(ref, attempt, result))
            if result is None:
                self._redeliver(ref, attempt, self.ack_deadline_s)
            elif not 200 <= result.status < 300:
                backoff = min(self.max_backoff_s, self.min_backoff_s * 2 ** (attempt - 1))
                wait = (
                    max(backoff, result.retry_after_s or 0) if self.honour_retry_after else backoff
                )
                self._redeliver(ref, attempt, wait)
        raise RuntimeError("simulation did not settle")
