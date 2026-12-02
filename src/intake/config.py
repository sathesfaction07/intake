"""Timing settings that must agree across the worker, Cloud Run and the subscription.

The rule that ties them: a crashed worker's lease must expire while Pub/Sub is still
redelivering. Otherwise every redelivery is told "busy" until the attempts run out, and a
document that only needed a second try ends in the dead-letter queue. `infra/` uses the same
numbers, and a test checks that the Terraform defaults match these.
"""

from __future__ import annotations

PROCESSING_TIMEOUT_S = 120  # Cloud Run request timeout; one document must finish within it
LEASE_TTL_S = PROCESSING_TIMEOUT_S  # a lease outlives a live worker, never a dead one by much
ACK_DEADLINE_S = 150  # the subscription waits a little longer than the request can run
# 30, not Pub/Sub's common 10: every refusal in a storm (no free slot, model quota) counts as an
# attempt, and with 10 a storm of 20,000 documents an hour dead-letters good documents. 30
# rides out a storm at twice the hourly capacity, and a broken document still reaches the
# dead-letter queue within about 4 hours (reports/throughput.md).
MAX_DELIVERY_ATTEMPTS = 30
MIN_BACKOFF_S = 10
MAX_BACKOFF_S = 600


def retry_window_s(
    max_attempts: int = MAX_DELIVERY_ATTEMPTS,
    ack_deadline_s: float = ACK_DEADLINE_S,
    min_backoff_s: float = MIN_BACKOFF_S,
    max_backoff_s: float = MAX_BACKOFF_S,
) -> float:
    """Seconds between the first delivery and the last, when the first one crashed and every
    later one was refused with the shortest backoff."""
    total = ack_deadline_s
    for attempt in range(2, max_attempts):
        total += min(max_backoff_s, min_backoff_s * 2 ** (attempt - 1))
    return total


def lease_fits(lease_ttl_s: float = LEASE_TTL_S, **subscription: float) -> bool:
    return lease_ttl_s < retry_window_s(**subscription)  # type: ignore[arg-type]
