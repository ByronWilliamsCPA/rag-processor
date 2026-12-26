---
title: "Project Plan: RAG Processor WebUI"
schema_type: planning
status: published
owner: core-maintainer
purpose: "Current status, milestones and prioritised backlog for the Ingest service."
tags:
  - planning
  - roadmap
  - project
component: Strategy
source: "Repository review of 2026-12-25 and the other planning documents in this folder"
---

> **Updated**: 2026-12-25, checked against `main` at `76f5c2c`. First version: 2025-12-05.
> **How to read it**: **Done** means the condition is met and a test or a run shows it ([Checked by](#checked-by)).
> A condition that needs a real outside service is not Done when only a stand-in has been used.

## Where the project stands

A signed-in user can upload files on the web page, watch each one move through processing, find earlier batches, retry
failures and download results. The gateway identifies and routes each file, and a worker sends it to Prepare-Doc or
Prepare-Audio.

Before anyone relies on it:

- **Nothing has been run against the real Prepare-Doc or Prepare-Audio services**, a real Cloudflare Access application
  or tunnel, or a real Sentry server. Those paths were tested with local stand-ins.
- **PDF and image results hold no text.** Prepare-Doc returns quality scores and page facts only (decision 1).
- **Routing is 88.0% correct** (81.4% for PDFs) on generated files, below the 95% target. No rate for real files is
  known. See [routing accuracy](../guides/routing-accuracy.md).
- Office, GIF, text, Markdown and CSV files are accepted, and their jobs then fail: no service takes them.

## Scope

RAG Processor is the **Ingest** stage of the Foundry pipeline: Ingest, then Prepare-Doc or Prepare-Audio, then Unify,
then Chunk. See the [Level 0 page](../architecture/pipeline-level-0.md).

**In scope**: sign-in through Cloudflare Access, multi-file upload, file identification and routing, the job queue,
handoff to Prepare-Doc and Prepare-Audio, live status, batch history, and downloading results.

**Out of scope**:

- Vector stores, embedding and search. The pipeline ends at chunks and downstream applications own the rest (owner
  decision D-31). The earlier "vector store handoff" phase is cancelled, not postponed.
- The internals of the processing services, a query or chat interface, and managing the identity provider.

**Possible later**: analytics, bulk ingestion from object storage, and user-defined routing rules.

## Milestones

| Milestone | Exit test | Status |
| --- | --- | --- |
| M0: Development environment | `docker compose up` starts a working stack from a clean clone | Met |
| M1: Sign-in | A request without a valid Access token is refused; users stay signed in | Not met (A6) |
| M2: Upload and routing | Every supported type is accepted and routed; every refusal says why | Met |
| M3: Live status | A user watches each file go from queued to finished without reloading | Met with stand-ins |
| M4: Processing handoff | A PDF and an audio file come back processed by the real services | Not met |
| M5: History and results | A user finds a batch, downloads its results and retries failures | Met with stand-ins |
| M6: Production ready | The load, security, documentation and recovery checks below all pass | Not met |

M5 replaces the cancelled vector store milestone.

## Backlog

Priorities (**P**): **P1** blocks the product from being useful or safe, **P2** is needed for production, **P3** is
worthwhile later.

### M1: Sign-in

| ID | P | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| A1 | P1 | Preflight and CORS on refusals | An allowed origin can upload and read a 401 or 429 | Done |
| A2 | P1 | Survive a key endpoint outage | A cached key still works; made-up key ids cause no fetch each | Done |
| A3 | P1 | Require the Access settings | Start-up fails and names the missing setting | Done |
| A4 | P2 | WebSocket token from header or cookie | The token never appears in a URL or an access log | Done |
| A5 | P1 | Refuse other sites using the cookie | A write or WebSocket from a foreign origin gets 403 | Done |
| A6 | P2 | Test behind a real Access application | A recorded run against staging | Needs owner |
| A7 | P2 | Rate limit each user behind the tunnel | Two users behind the proxy do not share a limit | Done |
| A8 | P2 | Close a limit bypass (decision 7) | A sender on the web port cannot choose its own limit | Needs owner |

### M2: Upload and routing

| ID | P | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| U1 | P1 | Classify PDFs off the event loop | A 300-page PDF neither delays others nor takes gigabytes | Done |
| U2 | P1 | Accept WAV and M4A | Both upload and route to transcription | Done |
| U3 | P1 | Say which files were refused, and why | The response and the page list each one with a reason | Done |
| U4 | P2 | Limit file count and request size | A too large request stops early with 413, using little memory | Done |
| U5 | P2 | Damaged or locked PDFs, long names | One bad file never loses the good files sent with it | Done |
| U6 | P1 | Accept ordinary `.md` and `.txt` files | Any such text file can be uploaded | Done |
| U7 | P2 | Do not store a retried upload twice | A repeat with the same key gives one batch | Done |
| U8 | P2 | Measure routing accuracy | The rate is written down against the 95% target | Done |
| U9 | P2 | Refuse files over a service's limit | Refused at upload, with the limit named | Partly done: see below |
| U10 | P2 | Reach the routing target | Over 95% right on labelled real files | Needs owner: files |

- U6: a text file that mentions `%PDF-` is read as text. One that opens with a pasted PDF header and object, or ends
  like a PDF, is still taken for a PDF.
- U9: size and recording length are checked at upload. A recording whose length cannot be read from its headers (for
  example one a browser recorded as fragmented MP4 or WebM) is accepted and fails at the service. A PDF over
  Prepare-Doc's page limit is accepted and marked incomplete.

### M3: Live status

| ID | P | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| S1 | P1 | Publish job and batch events | A client receives queued, processing and finished events | Done |
| S2 | P1 | Count batch progress atomically | No finished batch stays marked as processing | Done |
| S3 | P1 | Status page with live updates and polling | The M3 exit test, as a browser test | Done |
| S4 | P1 | Report an upload that will not be processed | Its status is not "queued" | Done |
| S5 | P2 | Fail jobs whose worker dies | A worker killed mid-job leaves a failed job | Done |
| S6 | P2 | Expire old records and events | Records expire after 7 days; memory stays flat | Done: 3 to 6 KB a file until it expires |
| S7 | P1 | Never report a batch complete with files gone | Lost job records make it partial or failed | Done |
| S8 | P2 | Close the gap between taking and claiming a job | A worker killed there leaves no job queued | Done |
| S9 | P2 | Keep recordings from blocking documents | Two long recordings do not delay a document | Done |
| S10 | P3 | Estimate completion time (project vision) | A running batch shows an estimate | Done |

S8: a job left behind by a worker that stopped is now failed as `not_started` after a few minutes and can be
retried. A job that was already stuck before this change stays **Queued** until its record expires.

S9: in Docker Compose, recordings wait in their own queues and `worker-documents` never takes them. Documents can
still be blocked if that service is not running, and a steady stream of documents can hold back recordings of the
same priority.

S10: the estimate is a range, taken from the run times of similar files in the last week; recordings go by their
length. It needs five comparable runs, so a new deployment shows none at first. It has only been checked against
stand-in services.

### M4: Processing handoff

| ID | P | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| H1 | P1 | Send audio and video to Prepare-Audio | The real service transcribes a file | Partly done: stand-in only |
| H2 | P1 | Send PDFs and images to Prepare-Doc | The real service processes a PDF | Partly done: stand-in only |
| H3 | P1 | Fail clearly when a service is not set up | `pipeline_not_configured`, and a retry works later | Done |
| H4 | P1 | Retry only temporary failures | Three attempts for a repeatable request, one for a rejected file | Done |
| H5 | P2 | Delete old files (decision 4) | Disk use stays flat over a month of uploads | Partly done: off by default |
| H6 | P2 | One handover contract (decision 2) | Checked by a test on both sides | Needs owner |
| H7 | P2 | Office, GIF, text, CSV (decision 3) | A service takes each accepted type, or it is refused | Needs owner |
| H8 | P1 | Text from documents (decision 1) | A document's result contains its text | Needs owner |
| H9 | P2 | No automatic second transcription | Resent by itself only if the service did not take it | Done |
| H10 | P3 | Say when a recording is unreadable | The job blames the file, not the service | Partly done: names both |

Prepare-Doc requests are retried after a timeout. A recording submission is not sent again after a read timeout (H9).

H10: Prepare-Audio answers 500 both for audio it cannot read and for its own faults, so the job says that either may
be the cause. A 4xx answer for unreadable audio would settle it.

Before the first real run (from reading the services' code, not from running them):

- Prepare-Audio needs `ENQUEUE_ENABLED=true` and `JOB_STORE_BACKEND=redis`, or its jobs stay queued.
- It ignores `X-Correlation-ID`, and answers 500 for audio it cannot read (H10).
- It reports success even if it could not build the transcript files. The gateway marks such a result incomplete.
- Prepare-Doc reads only the first 100 pages of a PDF. The job then shows an incomplete result.

### M5: History and results

| ID | P | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| R1 | P2 | List recent batches with a status filter | The last 50 are listed, only the user's own | Done |
| R2 | P2 | Download one result, or a batch as a ZIP | The server sends it without holding it in memory | Done |
| R3 | P2 | Retry a failed job from the page | A retried job runs again and keeps its history | Done |
| R4 | P2 | Plain message and action for each failure | No raw status codes or stack traces reach the user | Done |
| R5 | P2 | Flag incomplete results | Page and `metadata.json` say what is missing | Done |

- R2: the page itself holds a download in memory before it saves it.

### M6: Production ready

| ID | P | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| O1 | P1 | Production image and Compose files | The container smoke test passes in CI | Done |
| O2 | P1 | Clear advisories that block merges | Required CI checks are green on `main` | Done |
| O3 | P1 | Run the frontend checks in CI | A frontend type error fails a pull request | Done |
| O4 | P2 | Serve page and API from one address | The production page can upload through it | Done |
| O5 | P2 | No gate that cannot fail | A planted violation turns each gate red | Partly done: see below |
| O6 | P2 | Base-image findings (decision 6) | The image scan is green for reviewed reasons | Needs owner |
| O7 | P2 | Released version and provenance | Same version; provenance green on release | Done |
| O8 | P2 | `/metrics` and a dashboard | A dashboard shows queue depth and failure rate | Done |
| O9 | P2 | Load test: 100 users, 1,000 files | [Targets](./tech-spec.md) met or noted | Done: met at the specified rate; two missed under a burst |
| O10 | P2 | User and troubleshooting guides | A new user gets a result in 15 minutes | Partly done: no user trial |
| O11 | P2 | Whole-flow test in CI | Real Redis and worker, stand-in services | Done |
| O12 | P3 | Send errors to Sentry | A planted error appears once, without personal data | Partly done: no real Sentry |
| O13 | P3 | Limit actions by Access group | An owner decision says which groups can do what | Needs owner |
| O14 | P1 | Recover from worker and Redis failures | Jobs finish, or fail with a reason | Done |
| O15 | P2 | Back up and restore | A restored stack has the same batches and results | Done |
| O16 | P2 | Alert on a nearly full data disk | A filling test disk raises an alert | Done |
| O17 | P3 | Notice a worker process that stops | The owner is told, even if other workers remain | Partly done: see below |
| O18 | P2 | `/metrics` has no sign-in | The owner accepts network isolation, or it needs a key | Needs owner |
| O19 | P3 | Publish the documentation site | The GitHub Pages deploy passes (Pages is off) | Needs owner |
| O20 | P3 | Scorecard workflow (red) | The workflow is green | Needs owner: see below |

O5: Qlty runs no linters in its cloud check. Some checks only report (LLM tags, SBOM licences, medium security
findings, Qlty smells). The SonarCloud scanner now waits for the quality gate, which has not yet been seen red. It
does not run in the merge queue, where the SonarCloud plan cannot report a gate.

O16, O17: there is no Alertmanager, so an alert shows in Prometheus and nobody is sent it. A lost worker is also
reported to Sentry when a key is set.

O7: the provenance statement names the head of `main` when it ran, which is not the released commit if another
merge landed in between.

O20: GitHub rejects the `SCORECARD_TOKEN` secret ("401 Bad credentials"). Replace or remove it.

## Decisions needed from the owner

1. **Text from documents (H8), the most important one.** Prepare-Doc's `/process` returns quality scores and page
   facts, with no text or OCR output. Which stage extracts the text, and does Ingest call it?
   *In force*: the report is stored as it is.
2. **Handover contracts (H6).** The written contracts describe object storage and signed callbacks. The services take a
   direct upload with an API key. *In force*: the direct upload.
3. **Files no service can process (H7).** *In force*: accepted, and the job fails with a message that says so. The
   alternatives are to refuse them at upload, or to convert them to PDF.
4. **How long to keep files (H5).** *In force*: job records for 7 days, files forever.
5. **Uploads over 100 MB.** Cloudflare's Free and Pro plans refuse them (their published limit, not tried here).
   *In force*: the page takes up to 90 MB a file and sends a large selection in parts.
6. **Base-image findings (O6).** The last reported scan has 48 high and no critical findings with no Debian 13 fix.
   Accept them with review dates, or change the base image. *In force*: the scan stays red.
7. **Rate limit behind the proxy (A8, review of pull request 130).** A sender inside `172.16.0.0/12` that reaches the
   web port can send its own `X-Forwarded-For` and get a new limit for each request. Replacing the header would put all
   tunnel users in one limit. *In force*: the web server appends to it.
8. **Permissions (O13).** *In force*: every signed-in user can upload, and sees only their own batches.
9. **Template feedback rule.** `CLAUDE.md` asks for entries in `docs/template_feedback.md`, a file kept out of version
   control on purpose. *In force*: it stays untracked.

## Risks

| Risk | Likelihood | Impact | Response |
| --- | --- | --- | --- |
| Results without text leave the product of little use | High | High | Decision 1 |
| The real services behave unlike the stand-ins | Medium | High | H1, H2: a staging run before launch |
| Contracts and code drift apart again | High | Medium | H6 |
| Sign-in has only been tested with locally signed tokens | Medium | High | A6 |
| Scanned pages are missed once text is extracted | Medium | Medium | U10, or a manual choice |
| Redis runs out of memory | Low | High | It refuses new work and keeps queued work |
| Uploads fill the disk | Medium | Medium | H5 and O16 |

## Definition of done

A change is done when the required CI checks are green, behaviour is covered by a test that fails without the change,
`CHANGELOG.md` and any affected guide are updated, and the row above says what is now true. Branch naming, commit style
and review rules are in the [contributing guide](../development/contributing.md).

## Checked by

On 2026-12-25 at `76f5c2c` these passed on one machine: the Python suite (1,433 tests, whole-flow tests included),
the frontend unit tests (268) and the browser tests (28, mocked API). "Run" below means a manual check with stand-in
services, made one commit earlier at `a7712d0`; "later run" means one at `76f5c2c`. "CI" means the job of that name
passed on `main` at `76f5c2c`.

Python test files are in `tests/unit/`.

| Rows | Test or run |
| --- | --- |
| M0 | Run: `docker compose up` from a clean clone |
| M3, M5, O4 | Run: upload, live status, history and ZIP download in a browser |
| A1, A2 | `test_middleware_order.py`, `test_auth_cloudflare.py` |
| A3 | `test_app_factory.py`; run: start without the settings |
| A4, A5 | `test_websocket_connection.py`, `test_origin_check.py`, `test_log_redaction.py` |
| A7 | `test_production_settings.py` (headers as the proxies would send them; no real tunnel) |
| U1 | `test_pdf_probe.py`, `test_ingest_uploads.py`; run: a 300-page upload |
| U2, U3, U5 | `test_ingest_uploads.py` |
| U4 | `test_upload_limit.py`; run: an oversized request |
| U6 | Run: all 96 `.md` and `.txt` files; `test_mime.py` |
| U7, U9 | `test_idempotency.py`, `test_service_size_limits.py`, `test_service_duration_limits.py`, `test_media_duration.py` |
| U8 | `test_routing_accuracy.py` |
| S1, S2 | `test_job_lifecycle.py`, `test_worker.py`, `tests/e2e` |
| S8, O14 | `test_unstarted_jobs.py`, `test_store_faults.py`; runs: killed workers and gateway, lost Redis replies |
| S3 | `frontend/e2e/batch-status.spec.ts` |
| S9 | `tests/e2e/test_recordings.py`; run: two long recordings and a stand-in service in Compose |
| S10 | `test_estimate.py`, `tests/e2e/test_estimate.py`, `estimate.test.ts`; runs: real workers, stand-in services |
| S5, O14 | `test_worker.py`; runs: a killed worker, and a Redis stop |
| S6, S7 | `test_job_lifecycle.py`, `test_retention.py`, `test_batch_expiry.py`; Redis memory in [Load Testing](../guides/load-testing.md) |
| H3 | `test_pipelines.py`, `test_batch_history.py`; run: retry after setting up a service |
| H4, H9 | `test_pipelines.py`, `test_timeouts.py` |
| R1, R3 | `test_batch_history.py`, `test_retry_history.py`, `tests/e2e` |
| R2, R5 | `test_batch_archive.py`, `test_incomplete_results.py`, `BatchStatusPanel.test.tsx` |
| R4 | `test_job_lifecycle.py`, `uploadFlow.test.tsx` |
| O1, O2 | CI: Container Smoke Test, and the four required checks |
| O3 | CI: Frontend Checks; run: a planted type error fails the type check; `test_workflow_gates.py` |
| O7 | CI: SLSA Provenance after the release |
| O8 | Run: the Grafana dashboard on the stack; `test_monitoring.py` |
| O16, O17 | `test_monitoring.py`, `tests/e2e/test_worker_roll.py`, `monitoring/alerts.test.yml`; run: a full test disk, killed workers |
| O9 | `scripts/load_test.py` (not run by CI), its `test_load_test.py`; runs in [Load Testing](../guides/load-testing.md) |
| O11 | CI: Pipeline End-to-End Test (`tests/e2e`) |
| O15 | Run: backup, removal and restore as in the operations guide |

## Earlier plan documents

These record how the work was first planned in December 2025. They are kept for history and are not maintained:
[phase 0](./phase-0-foundation.md), [phase 1](./phase-1-mvp-core.md), [phase 2](./phase-2-enhancement.md),
[phase 3](./phase-3-polish.md), [sprint 1](./sprint-1-implementation-plan.md), and the
[phase 0](./phase-0-completion-handoff.md) and [phase 1](./phase-1-completion-handoff.md) completion handoffs.
