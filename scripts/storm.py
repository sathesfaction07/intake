"""Throughput and storms in simulated time; writes reports/throughput.md.

    python scripts/storm.py

No cloud and no model: the real worker handles every delivery, the model is a quota and a
latency (median measured on FUNSD), and Pub/Sub push's retry rules decide what is retried and
what is dead-lettered. Runs in under a minute.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from intake import config  # noqa: E402
from intake.storm import LATENCY_SIGMA, MEDIAN_LATENCY_S, Storm, run  # noqa: E402

SCENARIOS = [
    ("A normal day", Storm(2_000, 8 * 3600)),
    ("A storm: 3,000 in 15 minutes", Storm(3_000, 900)),
    ("A big storm: 20,000 in an hour", Storm(20_000, 3600)),
    ("Twice the hourly capacity: 40,000 in an hour", Storm(40_000, 3600)),
    ("The same, model twice as slow", Storm(40_000, 3600, median_latency_s=2 * MEDIAN_LATENCY_S)),
    ("A storm on the free tier's quota (15 a minute)", Storm(3_000, 900, quota_rpm=15)),
]


def main() -> int:
    default = Storm(1, 1)
    capacity = default.instances * default.max_in_flight
    lines = [
        "# Throughput and storms",
        "",
        f"Simulated time, through the real worker. Defaults as deployed: {default.instances} "
        f"instances x {default.max_in_flight} documents each = {capacity} at once; a model "
        f"quota of {default.quota_rpm} requests a minute (an assumption: set it to the "
        "project's real quota); model latency median "
        f"{MEDIAN_LATENCY_S} s (measured on FUNSD) with lognormal spread {LATENCY_SIGMA} "
        f"(assumed); Pub/Sub retries from {config.MIN_BACKOFF_S} s to {config.MAX_BACKOFF_S} s, "
        f"up to {config.MAX_DELIVERY_ATTEMPTS} attempts. Regenerate with "
        "`python scripts/storm.py`.",
        "",
        "| Scenario | Routed | Dead-lettered | Model calls | Throughput | Wait, median | "
        "Wait, p95 | Most attempts |",
        "|:--|--:|--:|--:|--:|--:|--:|--:|",
    ]
    for name, storm in SCENARIOS:
        r = run(storm)
        lines.append(
            f"| {name} | {r.routed:,} | {r.dead_lettered:,} | {r.model_calls:,} | "
            f"{r.docs_per_minute:.0f}/min | {r.wait_p50_s / 60:.1f} min | "
            f"{r.wait_p95_s / 60:.1f} min | {r.max_attempts_used} |"
        )
    lines += [
        "",
        "*Wait:* from upload to routed. *Model calls* equals routed in every row: no document is "
        "read twice, however often it is redelivered.",
        "",
        "## Choosing the attempt limit",
        "",
        "Every refusal in a storm (no free slot, or the model's quota) counts as a delivery "
        "attempt. When attempts run out, a good document goes to the dead-letter queue. "
        "Documents dead-lettered, by storm size and attempt limit (arrivals over one hour):",
        "",
        "| Documents in an hour | 10 attempts | 20 | 30 | 50 |",
        "|--:|--:|--:|--:|--:|",
    ]
    for docs in (10_000, 20_000, 40_000, 80_000):
        cells = [
            f"{run(Storm(docs, 3600, max_attempts=a)).dead_lettered:,}" for a in (10, 20, 30, 50)
        ]
        lines.append(f"| {docs:,} | " + " | ".join(cells) + " |")
    windows = ", ".join(
        f"{a}: {config.retry_window_s(max_attempts=a) / 3600:.1f} h" for a in (10, 20, 30, 50)
    )
    lines += [
        "",
        f"Retry window (how long a document can keep being retried): {windows}. The deployed "
        f"limit is {config.MAX_DELIVERY_ATTEMPTS}: it rides out a storm at twice the hourly "
        "capacity, and a document that keeps failing for a real reason still reaches the "
        "dead-letter queue within about 4 hours. Unreadable documents are rejected at once and "
        "never retried.",
    ]
    text = "\n".join(lines) + "\n"
    (ROOT / "reports" / "throughput.md").write_text(text, encoding="utf-8", newline="\n")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
