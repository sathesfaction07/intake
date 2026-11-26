"""In-memory adapters, with the same atomicity guarantees as the real ones."""

from __future__ import annotations

import copy
import secrets
import threading
from collections import defaultdict
from typing import Any

from intake.ports import Lease


class MemoryBlobs:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str, str], bytes] = {}

    def put(self, bucket: str, name: str, generation: str, data: bytes) -> None:
        self.objects[(bucket, name, generation)] = data

    def read(self, bucket: str, name: str, generation: str) -> bytes:
        try:
            return self.objects[(bucket, name, generation)]
        except KeyError as exc:
            raise FileNotFoundError(f"gs://{bucket}/{name}#{generation}") from exc


class MemoryState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.records: dict[str, dict[str, Any]] = {}

    def acquire(self, key: str, worker: str, now: float, ttl_s: float) -> Lease:
        with self._lock:
            rec = self.records.get(key)
            if rec and rec["status"] == "routed":
                return Lease("done", record=copy.deepcopy(rec))
            if rec and rec["status"] == "extracted":
                return Lease("extracted", record=copy.deepcopy(rec))
            if rec and rec["status"] == "leased" and rec["lease_until"] > now:
                return Lease("busy")
            token = secrets.token_hex(8)
            attempts = (rec or {}).get("attempts", 0) + 1
            self.records[key] = {
                "status": "leased",
                "worker": worker,
                "token": token,
                "lease_until": now + ttl_s,
                "attempts": attempts,
                "errors": (rec or {}).get("errors", []),
            }
            return Lease("acquired", token=token)

    def save_outcome(self, key: str, token: str, outcome: dict[str, Any]) -> bool:
        with self._lock:
            rec = self.records.get(key)
            if not rec or rec.get("token") != token or rec["status"] != "leased":
                return False  # fenced: someone else holds this document now
            rec.update(status="extracted", outcome=copy.deepcopy(outcome))
            return True

    def mark_routed(self, key: str) -> None:
        with self._lock:
            self.records[key]["status"] = "routed"

    def record_failure(self, key: str, token: str, error: str) -> int:
        with self._lock:
            rec = self.records.get(key)
            if not rec or rec.get("token") != token:
                return 0
            rec["errors"] = [*rec.get("errors", []), error][-10:]
            rec["lease_until"] = 0.0  # release now, so a redelivery can retry at once
            return int(rec["attempts"])

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self.records.get(key)
            return copy.deepcopy(rec) if rec else None


class MemoryRouter:
    def __init__(self) -> None:
        self.messages: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        self.fail_next = 0

    def publish(self, route: str, key: str, payload: dict[str, Any]) -> None:
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionError("pubsub unavailable")
        self.messages[route].append((key, copy.deepcopy(payload)))

    def keys(self, route: str) -> list[str]:
        return [k for k, _ in self.messages[route]]
