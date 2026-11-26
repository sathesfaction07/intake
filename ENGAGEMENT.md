# Engagement readout: Intake

This readout treats the project as a customer engagement: how it was scoped, what was built,
how it was proven and how it rolls out. The customer is a composite, an insurer's claims
operations team, not a named company. Test documents are synthetic. Numbers marked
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
- **Validation with routing to auto, review (with reasons) or rejected.**
- **A push-subscription simulator,** and failure tests built on it.
- **Terraform for all of it,** with timings checked against the code.

## Proof that it works

| Claim | Evidence | Reproduce |
|:--|:--|:--|
| Exactly once under chaos | **Measured:** 100 documents with random crashes, quota errors, duplicate deliveries and routing outages each settle once; none is routed twice | `pytest tests/test_pipeline.py` |
| The model is called once per document | **Measured:** after a routing failure the stored outcome is re-sent, and the extraction count stays at 1 | same |
| Works on Google's own services | The state contract and an end-to-end run pass on the Firestore, Pub/Sub and Cloud Storage emulators | the `emulators` job in CI |
| The deployed timings cannot strand documents | The lease expires inside the retry window, and Terraform defaults equal the code's | `pytest tests/test_infra.py` |

## What is not yet proven, and how the engagement would prove it

**How accurately documents are read.** The text-layer rules are a baseline that cannot read
scans. The next phase adds Gemini extraction and scores field accuracy against labelled public
forms, separately for typed PDFs and scans. That decides two things: the confidence threshold
for automatic routing, and whether images can skip review.

**Real volumes.** The simulator proves correctness, not throughput. Throughput comes from the
shadow phase.

## Rollout plan

| Phase | What changes | Gate to move on |
|:--|:--|:--|
| 1. Shadow | Mail rules copy attachments to the bucket; outcomes are stored, nothing is routed to the claims system | A month of storms: every document accounted for (routed, rejected or dead-lettered) with none missing |
| 2. Assist | Reviewers see the extracted fields and reasons beside each document | Field accuracy measured on reviewer corrections; automatic-route precision agreed with the claims lead |
| 3. Automate small claims | `auto` outcomes under the limit are filed through the claims API | Weekly audit sample stays clean |

## Risks and open items

- **Dead letters need an owner.** Messages are held for a week. Someone must be on point to
  replay or close them, with an alert on any arrival.
- **The text-layer rules depend on the form's wording.** A redesigned form breaks them, which
  is a reason the model-based extractor matters.
- **Firestore transactions per document** are fine at this volume (thousands a day). At
  millions, the lease would move to a design built for contention.

## Feedback for the product team

- **Lease and retry timings:** the most useful thing this project found was that a lease
  longer than the subscription's retry window quietly sends recoverable documents to the
  dead-letter queue. A check in the console or in Terraform that compares a Cloud Run timeout
  with the subscription's retry window would catch it before production.
- **Retry-After on push:** Pub/Sub push uses its own backoff and does not read Retry-After.
  Honouring it would let a quota-limited worker say exactly when to come back.
