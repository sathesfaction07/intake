"""Throughput and storms, in simulated time, through the real worker."""

from intake import config
from intake.storm import Storm, run


def test_a_storm_within_capacity_routes_everything_exactly_once():
    r = run(Storm(documents=3000, arrival_s=900))
    assert r.routed == 3000 and r.dead_lettered == 0
    assert r.model_calls == 3000  # every document read by the model once, never twice
    assert r.max_attempts_used == 1


def test_an_overload_never_loses_a_document_silently():
    r = run(Storm(documents=3000, arrival_s=900, quota_rpm=15, max_attempts=10))
    assert r.dead_lettered > 0  # free-tier quota cannot keep up
    assert r.routed + r.dead_lettered == 3000  # every document is routed or dead-lettered
    assert r.model_calls == r.routed


def test_the_deployed_attempt_limit_rides_out_twice_the_hourly_capacity():
    # 300 requests a minute clears about 18,000 documents an hour.
    assert run(Storm(documents=40_000, arrival_s=3600, max_attempts=10)).dead_lettered > 0
    r = run(Storm(documents=40_000, arrival_s=3600))
    assert r.storm.max_attempts == config.MAX_DELIVERY_ATTEMPTS
    assert r.dead_lettered == 0 and r.routed == 40_000
