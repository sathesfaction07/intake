# Intake

## In plain words

An insurance team types claim forms into a computer by hand, from emails, scans and phone photos. After
every storm the pile grows. An earlier attempt to automate it lost some forms and filed others twice.

- **Why it matters:** a lost form is a family waiting for money that isn't coming. A form filed twice
  may be paid twice.
- **Why the usual fix isn't enough:** "use AI to read the forms" doesn't stop forms being lost. The AI
  also can't tell when it is wrong: it was almost certain about 94% of what it read, and right about
  77% of that.
- **What this does:** tracks every form from arrival to decision, carries on after a breakdown without
  repeating work, and sends uncertain forms to a person with the details already filled in.
- **Result:** in a test of 100 documents with constant breakdowns, every one was accounted for and none
  was handled twice. The AI read 78% of the details on real scans exactly right, so a person still
  checks them.
- **Why a forward deployed engineer:** the team asked for one thing and needed another. That came from
  looking at how their last attempt failed.

## For engineers

Claim documents dropped into a Cloud Storage bucket become routed decisions (approve
automatically, send to a person with reasons, or reject as unreadable) exactly once.
That holds even though Pub/Sub delivers at least once, Cloud Run instances die mid-document,
and the model that reads the documents runs out of quota.

**Engagement readout:** [ENGAGEMENT.md](ENGAGEMENT.md) covers the customer, discovery, rollout
plan and what is still unmeasured.

---

## The problem

A claims team receives first-notice-of-loss documents by email and re-keys them into the
claims system by hand. Volume doubles after storms, which is exactly when the backlog matters
most. The first automation attempt was a script that read the shared mailbox every five
minutes. It processed some documents twice and silently skipped others whenever it crashed,
and nobody could say which.

The real requirement was never "read PDFs". It was "every document is handled once, and we
can prove it".

## How a document flows

```
 upload ──► gs://…-intake-inbox (versioned: a re-upload is a new document)
              │ OBJECT_FINALIZE notification
              ▼
           Pub/Sub topic ──► push subscription ──► Cloud Run worker
              retries with backoff 10 s → 600 s       │ lease the document version (Firestore transaction)
              after 30 attempts → dead-letter topic   │ read the file, extract fields, validate
                                                      │ save the outcome  (outbox)
                                                      │ publish to its route, mark routed
                                                      ▼
                         intake-auto  ·  intake-review (with reasons)  ·  intake-rejected
```

## How "exactly once" holds

| What goes wrong | What happens | Test |
|:--|:--|:--|
| Pub/Sub delivers the same event 3 times | The first delivery takes the lease; the others find it busy or done. One extraction, one routed outcome | `test_duplicate_deliveries_produce_one_outcome` |
| The instance dies mid-document | No response, so Pub/Sub redelivers after the ack deadline. The lease has expired, the next worker takes over, and a stale token fences the dead one out | `test_a_worker_dying_mid_document_…` |
| Routing fails after extraction | The outcome is already saved (outbox). The redelivery re-sends it **without calling the model again** | `test_a_routing_failure_reuses_the_stored_outcome` |
| The model returns 429 | The worker answers 503; Pub/Sub redelivers with the subscription's exponential backoff. The simulator ignores Retry-After, as Pub/Sub push does | `test_quota_errors_are_retried_…` |
| A corrupt PDF, a scan, an image with no model | Rejected once, with the reason. Never retried, because it would never succeed | `test_unreadable_files_are_rejected_once_…` |
| An unexpected bug | 500, retried, and after 30 attempts (about 4 hours) the message goes to the dead-letter topic with its error history in Firestore | `test_persistent_failures_end_in_the_dead_letter_queue` |
| Too much work for one instance | Past 4 documents in flight the worker answers 429 at once, so Pub/Sub slows down instead of the instance queueing work it cannot finish | `test_capacity_limit_…` |

**A chaos run.** 100 documents with random crashes, quota errors, duplicate deliveries and
routing outages, through a simulated push subscription. **Measured:** every document settles
exactly once, either routed or dead-lettered, and every $7,500 claim reaches a person.

**A finding that changed the configuration.** The first design leased each document for 300
seconds. The simulation showed that a document whose worker crashed then spent all of Pub/Sub's
redeliveries being told "busy", and ended in the dead-letter queue without ever being retried.
The lease must expire inside the retry window. `intake.config` now holds the rule and the
numbers:

- the lease and the Cloud Run timeout are 120 s;
- the ack deadline is 150 s;
- Pub/Sub makes up to 30 attempts (see the next finding).

A test keeps the Terraform defaults equal to those numbers, and another keeps the stranding
case as a regression test.

**A second finding: storms dead-letter good documents.** Every refusal during a storm (no
free slot, or the model's quota) counts as a delivery attempt, and Pub/Sub dead-letters a
message when attempts run out. A storm simulation through the real worker
([report](reports/throughput.md)), with the deployed 40 documents in flight, a model quota of
300 requests a minute (an assumption) and the latency measured on FUNSD:

| Storm, arriving over an hour | Dead-lettered with 10 attempts | With 30 (deployed) |
|:--|--:|--:|
| 10,000 documents | 0 | 0 |
| 20,000 | 265 | 0 |
| 40,000 (twice the hourly capacity) | 11,908 | 0 |

The limit is now 30: storms up to twice the hourly capacity clear with nothing lost, at the
cost of a document that keeps failing for a real reason taking about 4 hours, not 40
minutes, to reach the dead-letter queue. In every run each routed document was read by the
model exactly once. On the free tier's 15 requests a minute, even a 3,000-document storm
dead-letters some: production must run on Vertex AI's quota.

## What is in the repository

| Part | Where |
|:--|:--|
| The worker: lease, extract, validate, outbox, route | `src/intake/worker.py` |
| The HTTP endpoint for Pub/Sub push and Eventarc CloudEvents | `src/intake/app.py` |
| Platform interfaces, with in-memory adapters and the Google Cloud adapters (Cloud Storage, Firestore transactions, Pub/Sub) | `src/intake/ports.py`, `src/intake/adapters/` |
| Gemini extraction (PDFs and images, structured output) and the rule baseline | `src/intake/gemini.py`, `src/intake/extract.py` |
| Validation and routing | `src/intake/validate.py` |
| Extraction evaluations: FUNSD scans, and claim forms typed and scanned | `scripts/evaluate_funsd.py`, `scripts/evaluate_claims.py`, `src/intake/funsd.py` |
| The push-subscription simulator used by the failure tests | `src/intake/simulate.py` |
| Bucket, notification, subscription with retry and dead-letter policies, route topics, Firestore and Cloud Run in Terraform | `infra/` |

## Testing at zero cost

- **Unit and failure tests** run on the in-memory adapters, on Linux and Windows.
- **The same state-store contract, plus an end-to-end run, on Google's emulators in CI.**
  Firestore and Pub/Sub use the official emulator image; Cloud Storage uses fake-gcs-server.
  A real file in a bucket goes through the real adapters to a real Pub/Sub subscription.
- **Terraform** is validated in CI and never applied.

```bash
pip install -e ".[dev,gcp,gemini]"
pytest                       # emulator tests skip unless the emulators are running

# extraction accuracy (needs GOOGLE_API_KEY, free tier; FUNSD unpacked under data/raw/funsd)
python scripts/evaluate_funsd.py run --split test --out runs/funsd-test.jsonl --resume
python scripts/evaluate_funsd.py report runs/funsd-train.jsonl runs/funsd-test.jsonl
python scripts/evaluate_claims.py run --resume && python scripts/evaluate_claims.py report runs/claims.jsonl
python scripts/storm.py      # throughput and storms in simulated time; no cloud, no model
```

The model is never called in CI: the extractor's tests use a fake client.

## How accurately documents are read

The deployed extractor is Gemini (`gemini-3.1-flash-lite`, on Vertex AI under the worker's own
identity): one call per document, the PDF or image itself, structured output against the
claim's five fields. The `Label: value` rules on a PDF's text layer remain as the free
baseline. Two measurements, both on the Gemini API free tier:

**Real scanned forms (FUNSD, 199 forms, [report](reports/extraction.md)).** The model gets
each form and the labels on it, and returns the value written for each:

| Test split (50 forms, 885 fields) | Result |
|:--|--:|
| Filled fields read exactly (case, spacing and punctuation ignored) | **78%** (74% to 82%) |
| Average normalised similarity (ANLS) | 0.88 |
| Filled fields returned as blank | 1.9% |
| Forms the model could not read | 0 |

**Its confidence is no use for routing.** The model rated 94% of fields 0.99 or higher, and
those were exactly right 77% of the time. No threshold reaches 98% accuracy. So a scan is
never routed automatically: its fields reach a reviewer pre-filled, with the reason attached.

The model also sometimes returns a field's own label as its value ("CONFIDENTIAL" for the
field labelled CONFIDENTIAL), the one clear invention seen. Of the values it returned for
fields FUNSD marks blank, a third were echoed labels; most of the rest were printed on the form
beside the label (FUNSD does not link every value), so the 27% "blank but answered" figure is
an upper bound, not a rate.

**The claim fields themselves ([report](reports/claims.md)).** 24 generated claim forms in
three layouts with varied label wording, as typed PDFs and as degraded scans:

| | Rules | Gemini |
|:--|--:|--:|
| Typed PDFs: fields exactly right | 22% | **100%** |
| Scans: fields exactly right | 0% (no text layer) | **99%** |
| Blank fields given a value | 0 of 12 | 0 of 12 |

Generated forms are clean, so their 99-100% is an upper bound; the real scans' 78% is the
number to plan with. The comparison also found a bug in the rules: a blank field took the
next line's text as its value. It is fixed, with a test.

**What this decides:** typed PDFs that pass every business rule may route automatically; scans
always go to a person, pre-filled. Phase 2 of the rollout measures accuracy on reviewers'
corrections before anything else is automated.

## Decisions

**A lease per object generation.** The generation, not the file name, identifies a document,
so a corrected re-upload is processed again, and a duplicate event for the same upload is not.

**The outbox comes before the route.** Saving the outcome first means a crash costs only a
re-send. The expensive, non-deterministic model call happens once per document.

**Errors say what happens next.** "Unreadable" is permanent and rejected at once; "try later"
is transient and redelivered with Retry-After; anything else is retried until the dead-letter
queue. Mixing these up either loops forever on a corrupt file or drops a document because the
model was busy.

**Push, not pull.** Cloud Run scales to zero between storms, and the subscription owns
retries, backoff and the dead-letter policy, which are visible in Terraform and in the console.

## Stack

Cloud Storage notifications, Pub/Sub push with retry and dead-letter policies, Cloud Run,
Firestore transactions, Gemini on Vertex AI, Starlette, pypdf, and Terraform. Tests use Google's Firestore and
Pub/Sub emulators and fake-gcs-server.
