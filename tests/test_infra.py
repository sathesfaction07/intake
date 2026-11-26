"""The Terraform defaults and the code's timing rule must agree."""

import re
from pathlib import Path

from intake import config

TF = (Path(__file__).resolve().parents[1] / "infra" / "variables.tf").read_text(encoding="utf-8")


def _default(name: str) -> int:
    m = re.search(rf'variable "{name}" {{.*?default\s*=\s*(\d+)', TF, re.S)
    assert m, name
    return int(m.group(1))


def test_terraform_timings_match_the_code():
    assert _default("processing_timeout_seconds") == config.PROCESSING_TIMEOUT_S
    assert _default("ack_deadline_seconds") == config.ACK_DEADLINE_S
    assert _default("max_delivery_attempts") == config.MAX_DELIVERY_ATTEMPTS
    assert _default("min_backoff_seconds") == config.MIN_BACKOFF_S
    assert _default("max_backoff_seconds") == config.MAX_BACKOFF_S


def test_the_deployed_lease_fits_the_deployed_retry_window():
    assert config.lease_fits(
        _default("processing_timeout_seconds"),
        max_attempts=_default("max_delivery_attempts"),
        ack_deadline_s=_default("ack_deadline_seconds"),
        min_backoff_s=_default("min_backoff_seconds"),
        max_backoff_s=_default("max_backoff_seconds"),
    )
