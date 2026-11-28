"""Container entry point: build the worker on Google Cloud from the environment."""

from __future__ import annotations

import os

from starlette.applications import Starlette

from intake.app import create_app
from intake.extract import Extractor, RuleExtractor
from intake.worker import Worker


def create_app_from_env() -> Starlette:
    from intake.adapters.gcp import FirestoreState, GcsBlobs, PubSubRouter

    project = os.environ["GOOGLE_CLOUD_PROJECT"]
    worker = Worker(
        GcsBlobs(),
        FirestoreState(collection=os.environ.get("INTAKE_COLLECTION", "intake")),
        PubSubRouter(project, prefix=os.environ.get("INTAKE_TOPIC_PREFIX", "intake")),
        extractor_from_env(),
        max_in_flight=int(os.environ.get("INTAKE_MAX_IN_FLIGHT", "4")),
        worker_id=os.environ.get("K_REVISION", ""),
    )
    return create_app(worker)


def extractor_from_env() -> Extractor:
    """`INTAKE_EXTRACTOR=gemini` (deployed) reads any document with Gemini on Vertex AI;
    `rules` (the default, and the baseline) reads only typed PDFs' text layer."""
    kind = os.environ.get("INTAKE_EXTRACTOR", "rules")
    if kind == "rules":
        return RuleExtractor()
    if kind == "gemini":
        from intake.gemini import DEFAULT_MODEL, GeminiExtractor

        return GeminiExtractor(model=os.environ.get("INTAKE_MODEL", DEFAULT_MODEL))
    raise ValueError(f"INTAKE_EXTRACTOR must be rules or gemini, not {kind!r}")
