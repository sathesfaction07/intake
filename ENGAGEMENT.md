# Engagement readout: Intake

This readout treats the project as a customer engagement: how it was scoped, what was built,
how it was proven and how it rolls out. The customer is a composite, an insurer's claims
operations team, not a named company. Pipeline test documents are synthetic; extraction is
measured on 199 real scanned forms (FUNSD) and on generated claim forms. Numbers marked
**measured** come from this repository; the rest are labelled as plans or estimates.

## The customer and what they asked for

The claims team keys first-notice-of-loss documents into the claims system by hand. The
documents arrive as email attachments: PDFs, scans and phone photos. The backlog grows after
every storm. A mailbox-reading script was tried and abandoned after it filed some claims twice
and skipped others.

**The ask:** "Use AI to read the claim forms."

## What discovery found

| Observed | What it meant |
|:--|:--|
| The abandoned script lost and duplicated documents whenever it crashed | The first requirement is exactly-once handling that can be proven. Reading the forms comes second |
| Volume spikes after storms | The pipeline must scale out, and must slow down rather than fall over when the model's quota runs out |
| Some documents are corrupt or blank | Retrying them forever is as bad as losing them. They need a clear rejection with a reason |
| Reviewers re-read whole documents to find what is wrong | Route to a person with the reasons attached |
| Large claims always need an adjuster | Claims above the automatic limit go to review whatever the model says |
| In a storm, every refusal counts as a delivery attempt | With Pub/Sub's usual 10 attempts, a storm of 20,000 documents an hour dead-letters 265 good ones. The limit is now 30 |
| The model rates nearly every value it reads 0.99 confident, right or wrong | Its confidence cannot decide routing. Scans go to a reviewer pre-filled; only typed PDFs that pass every rule may route automatically |

**Deliberately not built:**
- The mailbox reader. Mail rules that save attachments to the bucket are configuration, and the
  customer's mail team owns them.
- The claims-system write. The routed outcome feeds the existing claims API, which in this
  portfolio is what Turnstile provides.

## What was delivered

- **An event-driven pipeline on Google Cloud:** a versioned inbox bucket, a notification
  topic, a push subscription with retry and dead-letter policies, a Cloud Run worker, and
  Firestore for state.
- **A worker that makes the overall effect exactly once:** a lease per document version, an
  outbox before routing, and errors classified by what should happen next.
- **Gemini extraction on Vertex AI:** PDFs and images read directly, structured output against
  the claim's fields, blanks kept blank. Quota, outages and network failures become "try
  later"; a document the model rejects becomes "unreadable".
- **Validation with routing to auto, review (with reasons) or rejected,** with scans always
  sent to review.
- **A push-subscription simulator,** and failure tests built on it.
- **Terraform for all of it,** with timings checked against the code.

## Proof that it works

| Claim | Evidence | Reproduce |
|:--|:--|:--|
| Exactly once under chaos | **Measured:** 100 documents with random crashes, quota errors, duplicate deliveries and routing outages each settle once; none is routed twice | `pytest tests/test_pipeline.py` |
| The model is called once per document | **Measured:** after a routing failure the stored outcome is re-sent, and the extraction count stays at 1 | same |
| Works on Google's own services | The state contract and an end-to-end run pass on the Firestore, Pub/Sub and Cloud Storage emulators | the `emulators` job in CI |
| The deployed timings cannot strand documents | The lease expires inside the retry window, and Terraform defaults equal the code's | `pytest tests/test_infra.py` |
| Storms clear without losing documents | **Measured in simulation, through the real worker:** 40,000 documents in an hour (twice the hourly capacity at an assumed 300 model requests a minute) are all routed, none dead-lettered, each read by the model once; with the old limit of 10 attempts, 11,908 were dead-lettered | `python scripts/storm.py` ([report](reports/throughput.md)) |
| Gemini reads real scans | **Measured:** on FUNSD's 50 test forms, 78% (74% to 82%) of 885 filled fields read exactly, ANLS 0.88, no form unreadable | `python scripts/evaluate_funsd.py report ...` |
| Its confidence cannot route | **Measured:** 94% of fields rated 0.99 or higher; those are exactly right 77% of the time; no threshold reaches 98% | same |
| Gemini beats the rules on claim fields | **Measured:** on 24 generated claim forms, typed: 100% vs 22% of fields; scanned: 99% vs 0%; no blank field given a value | `python scripts/evaluate_claims.py report runs/claims.jsonl` |

## What is not yet proven, and how the engagement would prove it

**Accuracy on this customer's documents.** FUNSD forms are real scans, but not claim forms;
the generated claim forms are claim forms, but clean. The real number comes from phase 2:
reviewer corrections on the customer's own documents, by field and by medium.

**Real volumes and the real quota.** The storm numbers come from a simulation: the worker,
leases, outbox and retry rules are the production code, but the model's quota (300 a minute)
and the spread of its latency are assumptions. Shadow traffic measures both, and the attempt
limit is re-checked against them before automation.

## Rollout plan

| Phase | What changes | Gate to move on |
|:--|:--|:--|
| 1. Shadow | Mail rules copy attachments to the bucket; outcomes are stored, nothing is routed to the claims system | A month of storms: every document accounted for (routed, rejected or dead-lettered) with none missing |
| 2. Assist | Reviewers see the extracted fields and reasons beside each document | Field accuracy measured on reviewer corrections; automatic-route precision agreed with the claims lead |
| 3. Automate small claims | `auto` outcomes under the limit are filed through the claims API | Weekly audit sample stays clean |

## Risks and open items

- **Dead letters need an owner.** Messages are held for a week. Someone must be on point to
  replay or close them, with an alert on any arrival.
- **The text-layer rules depend on the form's wording.** They found 22% of fields on varied
  claim forms; they stay only as a free baseline.
- **Echoed labels.** The model sometimes returns a field's label as its value. On claim forms
  the label is not in the schema, so this shows up as a wrong value that validation may not
  catch; reviewers' corrections will show how often.
- **Firestore transactions per document** are fine at this volume (thousands a day). At
  millions, the lease would move to a design built for contention.

## Feedback for the product team

- **Lease and retry timings:** the most useful thing this project found was that a lease
  longer than the subscription's retry window quietly sends recoverable documents to the
  dead-letter queue. A check in the console or in Terraform that compares a Cloud Run timeout
  with the subscription's retry window would catch it before production.
- **A calibrated confidence for extraction.** Self-reported confidence was 0.99 or higher for
  94% of fields and right 77% of the time, and token log-probabilities are not available on
  the lite models. A per-field confidence that tracks accuracy would let document pipelines
  route automatically on evidence rather than on rules alone.
- **Backpressure should not spend delivery attempts.** A push endpoint answering 429 because
  it is busy is asking to be called later, not reporting a failure, yet each 429 counts toward
  the dead-letter limit. In a storm that dead-letters good documents (11,908 of 40,000 in an
  hour with 10 attempts). Not counting 429s, or a separate limit for them, would remove the
  trade-off between surviving storms and dead-lettering real failures quickly.
- **Retry-After on push:** Pub/Sub push uses its own backoff and does not read Retry-After.
  Honouring it would let a quota-limited worker say exactly when to come back.
