"""Container entry point: build the worker on Google Cloud from the environment."""

from __future__ import annotations

import os

from starlette.applications import Starlette

from intake.app import create_app
from intake.extract import RuleExtractor
from intake.worker import Worker


def create_app_from_env() -> Starlette:
    from intake.adapters.gcp import FirestoreState, GcsBlobs, PubSubRouter

    project = os.environ["GOOGLE_CLOUD_PROJECT"]
    worker = Worker(
        GcsBlobs(),
        FirestoreState(collection=os.environ.get("INTAKE_COLLECTION", "intake")),
        PubSubRouter(project, prefix=os.environ.get("INTAKE_TOPIC_PREFIX", "intake")),
        RuleExtractor(),
        max_in_flight=int(os.environ.get("INTAKE_MAX_IN_FLIGHT", "4")),
        worker_id=os.environ.get("K_REVISION", ""),
    )
    return create_app(worker)
