"""The three things the worker needs from the platform, as interfaces.

`adapters/memory.py` implements them in memory for tests and failure simulation;
`adapters/gcp.py` implements them on Cloud Storage, Firestore and Pub/Sub, and runs against
Google's emulators in CI.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


class BlobStore(Protocol):
    def read(self, bucket: str, name: str, generation: str) -> bytes: ...


@dataclass
class Lease:
    status: str  # acquired | done | extracted | busy
    token: str = ""
    record: dict[str, Any] | None = None


class StateStore(Protocol):
    """One record per document version: the lease, the attempts, the stored outcome.

    Every method is atomic. `token` fences a worker whose lease expired: once another
    worker takes the lease, the first worker's writes are refused."""

    def acquire(self, key: str, worker: str, now: float, ttl_s: float) -> Lease: ...

    def save_outcome(self, key: str, token: str, outcome: dict[str, Any]) -> bool: ...

    def mark_routed(self, key: str) -> None: ...

    def record_failure(self, key: str, token: str, error: str) -> int: ...

    def get(self, key: str) -> dict[str, Any] | None: ...


class Router(Protocol):
    """Publishes a decision to its route (auto, review, rejected). Messages carry the
    document key so consumers can deduplicate; delivery is at least once."""

    def publish(self, route: str, key: str, payload: dict[str, Any]) -> None: ...
