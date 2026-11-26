"""The ports on Google Cloud: Cloud Storage, Firestore (transactions) and Pub/Sub.

Each runs unchanged against the emulators (STORAGE_EMULATOR_HOST, FIRESTORE_EMULATOR_HOST,
PUBSUB_EMULATOR_HOST), which is how CI tests them without a project or a bill.
"""

from __future__ import annotations

import json
import secrets
from typing import Any

from google.cloud import firestore, pubsub_v1, storage

from intake.ports import Lease


class GcsBlobs:
    def __init__(self, client: storage.Client | None = None) -> None:
        self.client = client or storage.Client()

    def read(self, bucket: str, name: str, generation: str) -> bytes:
        from google.api_core.exceptions import NotFound

        blob = self.client.bucket(bucket).blob(name, generation=int(generation))
        try:
            return bytes(blob.download_as_bytes())
        except NotFound as exc:
            raise FileNotFoundError(f"gs://{bucket}/{name}#{generation}") from exc


class FirestoreState:
    """One document per object version in `collection`, changed only inside transactions."""

    def __init__(self, client: firestore.Client | None = None, collection: str = "intake") -> None:
        self.db = client or firestore.Client()
        self.col = self.db.collection(collection)

    def _ref(self, key: str) -> Any:
        return self.col.document(key.replace("/", "|"))

    def acquire(self, key: str, worker: str, now: float, ttl_s: float) -> Lease:
        ref = self._ref(key)

        @firestore.transactional
        def run(tx: Any) -> Lease:
            snap = ref.get(transaction=tx)
            rec = snap.to_dict() if snap.exists else None
            if rec and rec["status"] == "routed":
                return Lease("done", record=rec)
            if rec and rec["status"] == "extracted":
                return Lease("extracted", record=rec)
            if rec and rec["status"] == "leased" and rec["lease_until"] > now:
                return Lease("busy")
            token = secrets.token_hex(8)
            tx.set(
                ref,
                {
                    "key": key,
                    "status": "leased",
                    "worker": worker,
                    "token": token,
                    "lease_until": now + ttl_s,
                    "attempts": (rec or {}).get("attempts", 0) + 1,
                    "errors": (rec or {}).get("errors", []),
                },
            )
            return Lease("acquired", token=token)

        return run(self.db.transaction())

    def save_outcome(self, key: str, token: str, outcome: dict[str, Any]) -> bool:
        ref = self._ref(key)

        @firestore.transactional
        def run(tx: Any) -> bool:
            snap = ref.get(transaction=tx)
            rec = snap.to_dict() if snap.exists else None
            if not rec or rec.get("token") != token or rec["status"] != "leased":
                return False
            tx.update(ref, {"status": "extracted", "outcome": json.loads(json.dumps(outcome))})
            return True

        return run(self.db.transaction())

    def mark_routed(self, key: str) -> None:
        self._ref(key).update({"status": "routed"})

    def record_failure(self, key: str, token: str, error: str) -> int:
        ref = self._ref(key)

        @firestore.transactional
        def run(tx: Any) -> int:
            snap = ref.get(transaction=tx)
            rec = snap.to_dict() if snap.exists else None
            if not rec or rec.get("token") != token:
                return 0
            tx.update(ref, {"errors": [*rec.get("errors", []), error][-10:], "lease_until": 0.0})
            return int(rec["attempts"])

        return run(self.db.transaction())

    def get(self, key: str) -> dict[str, Any] | None:
        snap = self._ref(key).get()
        return snap.to_dict() if snap.exists else None


class PubSubRouter:
    """Publishes to one topic per route: `<prefix>-auto`, `<prefix>-review`,
    `<prefix>-rejected`. The document key travels as an attribute for deduplication."""

    def __init__(
        self,
        project: str,
        prefix: str = "intake",
        publisher: pubsub_v1.PublisherClient | None = None,
    ) -> None:
        self.publisher = publisher or pubsub_v1.PublisherClient()
        self.project, self.prefix = project, prefix

    def topic(self, route: str) -> str:
        return self.publisher.topic_path(self.project, f"{self.prefix}-{route}")

    def publish(self, route: str, key: str, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode()
        self.publisher.publish(self.topic(route), data, key=key, route=route).result(timeout=30)
