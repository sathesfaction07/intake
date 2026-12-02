"""Throughput and storms: how fast the pipeline drains a backlog, and when it starts losing
documents to the dead-letter queue.

`simulate.py` tests failures one delivery at a time. This adds what throughput needs: many
documents in flight at once, each taking as long as the model takes, a model quota, and
Pub/Sub push's real retry rules. Time is simulated, so a storm of 20,000 documents runs in
seconds. The real `Worker` handles every delivery, so leases, the outbox and the exactly-once
count are the production code's, not a model of them.

What limits throughput, in order:
* **slots:** `max_instances` x `max_in_flight` documents at once; past that the worker answers
  429 at once (backpressure), and Pub/Sub retries later;
* **the model's quota:** requests per minute; past it the extractor raises `TryLater`, the
  worker answers 503, and Pub/Sub retries later;
* **model latency:** a slot is busy for as long as the model takes. The median is measured
  (4.4 s per FUNSD form, `reports/extraction.md`); the spread is an assumption (lognormal, p95
  about 10 s).

Every refusal counts as a delivery attempt. After `max_attempts` the message goes to the
dead-letter queue, even though nothing was wrong with the document. That is the failure this
measures.
"""

from __future__ import annotations

import heapq
import itertools
import math
import random
import statistics
from dataclasses import dataclass, field
from typing import Any

from intake import config
from intake.adapters.memory import MemoryBlobs, MemoryRouter, MemoryState
from intake.extract import TryLater
from intake.model import Extraction, ObjectRef
from intake.worker import Worker

MEDIAN_LATENCY_S = 4.4  # measured: FUNSD, gemini-3.1-flash-lite, one call per form
LATENCY_SIGMA = 0.5  # assumed: lognormal spread, p95 about 2.3 x the median


@dataclass
class Storm:
    """`documents` arrive evenly over `arrival_s` seconds."""

    documents: int
    arrival_s: float
    instances: int = 10
    max_in_flight: int = 4
    quota_rpm: int = 300
    median_latency_s: float = MEDIAN_LATENCY_S
    max_attempts: int = config.MAX_DELIVERY_ATTEMPTS
    min_backoff_s: float = config.MIN_BACKOFF_S
    max_backoff_s: float = config.MAX_BACKOFF_S
    seed: int = 7


class QuotaExtractor:
    """A model with a per-minute request quota, reading every document as a good claim."""

    method = "simulated"

    def __init__(self, clock: list[float], rpm: int) -> None:
        self.clock, self.rpm = clock, rpm
        self.window, self.used, self.calls = -1, 0, 0

    def extract(self, data: bytes, content_type: str) -> Extraction:
        minute = int(self.clock[0] // 60)
        if minute != self.window:
            self.window, self.used = minute, 0
        if self.used >= self.rpm:
            raise TryLater("model quota", retry_after_s=60 - int(self.clock[0] % 60))
        self.used += 1
        self.calls += 1
        fields = {
            "policy_number": "AU10007919",
            "claimant_name": "Maria Garcia",
            "loss_date": "2025-05-03",
            "amount": "$1,840.00",
            "description": "Rear-ended at a stop light.",
        }
        return Extraction(fields=fields, method=self.method, confidence={k: 1.0 for k in fields})


@dataclass
class StormResult:
    storm: Storm
    routed: int
    dead_lettered: int
    model_calls: int
    deliveries: int
    drained_s: float
    wait_p50_s: float
    wait_p95_s: float
    max_attempts_used: int
    refusals: dict[str, int] = field(default_factory=dict)

    @property
    def docs_per_minute(self) -> float:
        return self.routed / max(1e-9, self.drained_s / 60)


def run(storm: Storm) -> StormResult:
    rng = random.Random(storm.seed)
    clock = [0.0]
    blobs, state, router = MemoryBlobs(), MemoryState(), MemoryRouter()
    extractor = QuotaExtractor(clock, storm.quota_rpm)
    # The worker's own in-flight limit is real-time; here capacity is counted in simulated
    # time below, so the worker itself never refuses for capacity.
    worker = Worker(blobs, state, router, extractor, max_in_flight=10**6, clock=lambda: clock[0])
    capacity = storm.instances * storm.max_in_flight
    events: list[tuple[float, int, str, Any]] = []
    seq = itertools.count()
    arrived: dict[str, float] = {}
    done_at: dict[str, float] = {}
    attempts_used: dict[str, int] = {}
    busy = 0
    deliveries = 0
    dead: list[str] = []
    refusals = {"no free slot": 0, "model quota": 0}

    for i in range(storm.documents):
        ref = ObjectRef("inbox", f"claim-{i:06d}.pdf", "1", "application/pdf", 1000)
        blobs.put(ref.bucket, ref.name, ref.generation, b"%PDF-1.4 a claim")
        t = storm.arrival_s * i / max(1, storm.documents)
        arrived[ref.key] = t
        heapq.heappush(events, (t, next(seq), "deliver", (ref, 1)))

    def retry(ref: ObjectRef, attempt: int) -> None:
        if attempt >= storm.max_attempts:
            dead.append(ref.key)
            return
        backoff = min(storm.max_backoff_s, storm.min_backoff_s * 2 ** (attempt - 1))
        heapq.heappush(events, (clock[0] + backoff, next(seq), "deliver", (ref, attempt + 1)))

    while events:
        when, _, kind, payload = heapq.heappop(events)
        clock[0] = when
        if kind == "free":
            busy -= 1
            continue
        ref, attempt = payload
        deliveries += 1
        attempts_used[ref.key] = attempt
        if busy >= capacity:  # every instance is full: the worker answers 429 at once
            refusals["no free slot"] += 1
            retry(ref, attempt)
            continue
        result = worker.handle(ref)
        if result.status == 503 and result.outcome == "try later":
            refusals["model quota"] += 1
            retry(ref, attempt)
            continue
        latency = storm.median_latency_s * math.exp(rng.gauss(0, LATENCY_SIGMA))
        busy += 1
        heapq.heappush(events, (when + latency, next(seq), "free", None))
        if 200 <= result.status < 300:
            done_at[ref.key] = when + latency
        else:
            retry(ref, attempt)

    waits = sorted(done_at[k] - arrived[k] for k in done_at)
    return StormResult(
        storm=storm,
        routed=len(done_at),
        dead_lettered=len(dead),
        model_calls=extractor.calls,
        deliveries=deliveries,
        drained_s=max(done_at.values(), default=0.0),
        wait_p50_s=statistics.median(waits) if waits else 0.0,
        wait_p95_s=waits[int(0.95 * (len(waits) - 1))] if waits else 0.0,
        max_attempts_used=max(attempts_used.values(), default=0),
        refusals=refusals,
    )
