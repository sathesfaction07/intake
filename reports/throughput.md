# Throughput and storms

Simulated time, through the real worker. Defaults as deployed: 10 instances x 4 documents each = 40 at once; a model quota of 300 requests a minute (an assumption: set it to the project's real quota); model latency median 4.4 s (measured on FUNSD) with lognormal spread 0.5 (assumed); Pub/Sub retries from 10 s to 600 s, up to 30 attempts. Regenerate with `python scripts/storm.py`.

| Scenario | Routed | Dead-lettered | Model calls | Throughput | Wait, median | Wait, p95 | Most attempts |
|:--|--:|--:|--:|--:|--:|--:|--:|
| A normal day | 2,000 | 0 | 2,000 | 4/min | 0.1 min | 0.2 min | 1 |
| A storm: 3,000 in 15 minutes | 3,000 | 0 | 3,000 | 198/min | 0.1 min | 0.2 min | 1 |
| A big storm: 20,000 in an hour | 20,000 | 0 | 20,000 | 252/min | 0.2 min | 20.7 min | 12 |
| Twice the hourly capacity: 40,000 in an hour | 40,000 | 0 | 40,000 | 227/min | 30.6 min | 110.6 min | 23 |
| The same, model twice as slow | 40,000 | 0 | 40,000 | 222/min | 50.7 min | 130.6 min | 23 |
| A storm on the free tier's quota (15 a minute) | 2,966 | 34 | 2,966 | 12/min | 90.6 min | 220.6 min | 30 |

*Wait:* from upload to routed. *Model calls* equals routed in every row: no document is read twice, however often it is redelivered.

## Choosing the attempt limit

Every refusal in a storm (no free slot, or the model's quota) counts as a delivery attempt. When attempts run out, a good document goes to the dead-letter queue. Documents dead-lettered, by storm size and attempt limit (arrivals over one hour):

| Documents in an hour | 10 attempts | 20 | 30 | 50 |
|--:|--:|--:|--:|--:|
| 10,000 | 0 | 0 | 0 | 0 |
| 20,000 | 265 | 0 | 0 | 0 |
| 40,000 | 11,908 | 115 | 0 | 0 |
| 80,000 | 49,796 | 21,196 | 3,789 | 0 |

Retry window (how long a document can keep being retried): 10: 0.7 h, 20: 2.4 h, 30: 4.0 h, 50: 7.4 h. The deployed limit is 30: it rides out a storm at twice the hourly capacity, and a document that keeps failing for a real reason still reaches the dead-letter queue within about 4 hours. Unreadable documents are rejected at once and never retried.
