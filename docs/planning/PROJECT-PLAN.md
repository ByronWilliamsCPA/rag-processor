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
source: "Repository review of 2026-12-25, project-vision.md, tech-spec.md, roadmap.md, adr/adr-001-react-fastapi-architecture.md"
---

> **Updated**: 2026-12-25, from a full repository review. First version: 2025-12-05.
> **How to read it**: a row says **Done** only when the behaviour was seen working on `main`. Code that exists but does
> not yet do its job is **Partial**.

## Where the project stands

A user can sign in, upload files and have each one identified, classified and given a target pipeline. The upload is
queued and a worker picks it up.

Two gaps stand between that and a useful product:

1. **No file reaches a processing service.** The worker's processing step is a placeholder. Until it calls Prepare-Doc
   and Prepare-Audio, a "completed" job only means that the worker ran.
2. **The user cannot see what happened to an upload.** The status API and the WebSocket endpoint exist, but nothing
   publishes status changes and the web page shows no batch or job status.

Both are now the top of the backlog. Everything else is hardening, operations and polish.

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
| M0: Development environment | `docker compose up` starts a working stack from a clean clone | Partial |
| M1: Sign-in | A request without a valid Cloudflare Access token is refused, and a browser user stays signed in | Partial |
| M2: Upload and routing | Every supported file type is accepted and routed, and every refusal says why | Partial |
| M3: Live status | A user watches each file move from queued to finished without reloading the page | Partial |
| M4: Processing handoff | A PDF and an audio file come back processed by the real services | Not started |
| M5: History and results | A user finds an earlier batch, downloads its results and retries what failed | Not started |
| M6: Production ready | Load, security, documentation and recovery checks below all pass | Partial |

M5 replaces the cancelled vector store milestone.

## Backlog

Priorities: **P1** blocks the product from being useful or safe, **P2** is needed for production, **P3** is worthwhile
later. Work the list from top to bottom inside each milestone.

### M1: Sign-in

| ID | Priority | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| A1 | P1 | Answer browser preflight requests before the sign-in check, and send CORS headers on refusals | A page on an allowed origin can upload and can read a 401 or 429 response | In progress |
| A2 | P1 | Keep working when Cloudflare's key endpoint is briefly unavailable, and limit how often it is called | A cached key still validates during an outage, and made-up key ids do not trigger a fetch each | In progress |
| A3 | P1 | Refuse to start when sign-in is on but the team domain or audience is missing | Start-up fails with a message that names the setting | In progress |
| A4 | P2 | Accept the Access token on the WebSocket from the header or cookie, and check the page origin | The token never appears in a URL or an access log | In progress |
| A5 | P2 | Verify sign-in, upload and live status behind a real Cloudflare Access application | A recorded run against staging | Needs owner |

### M2: Upload and routing

| ID | Priority | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| U1 | P1 | Classify PDFs without blocking the server, and look at a sample of pages | A 300-page PDF does not delay other requests or use gigabytes of memory | In progress |
| U2 | P1 | Accept WAV and M4A files, which are refused today because of how they are detected | Both upload and route to transcription | In progress |
| U3 | P1 | Say which files were refused and why, also when others were accepted | The response and the page list each refused file with a reason | In progress |
| U4 | P2 | Limit the number of files and the total size of a request while it is being read | An oversized request stops early with status 413 and little memory used | In progress |
| U5 | P2 | Handle damaged and password-protected PDFs, and very long file names, one file at a time | One bad file never loses the good files uploaded with it | In progress |
| U6 | P2 | Measure routing accuracy on a labelled sample set | The measured rate is written down against the 95% target | Not started |

### M3: Live status

| ID | Priority | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| S1 | P1 | Publish an event for each job and batch change | A connected client receives queued, processing and finished events | In progress |
| S2 | P1 | Count batch progress in one atomic step | Parallel workers never leave a finished batch marked as processing | In progress |
| S3 | P1 | Show batches and jobs in the web page, with live updates and a fallback to polling | The exit test for M3, as a browser test | In progress |
| S4 | P1 | Report an upload that is stored but not queued honestly | The status is not "queued" when nothing will process the file | In progress |
| S5 | P2 | Mark jobs as failed when their worker dies | Killing a worker mid-job ends in a failed job, not one stuck in processing | In progress |
| S6 | P2 | Expire old job records and event logs | Finished records expire after 7 days, and memory use stays flat | In progress |

### M4: Processing handoff

| ID | Priority | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| H1 | P1 | Send audio and video to Prepare-Audio and follow the job until it finishes | An audio file comes back transcribed by the real service | In progress |
| H2 | P1 | Send PDFs and images to Prepare-Doc | A PDF comes back processed by the real service | In progress |
| H3 | P1 | Fail clearly when a service is not configured, and never mark an unprocessed file as completed | The job says that the pipeline is not configured | In progress |
| H4 | P1 | Retry temporary failures with a growing delay, and do not retry permanent ones | Three attempts for a timeout, one for a rejected file | In progress |
| H5 | P2 | Remove uploads and results after a retention period | Disk use stays flat over a month of steady uploads | Not started |
| H6 | P2 | Bring the written contracts and the services into line (decision 1 below) | One contract, checked by a test on both sides | Needs owner |
| H7 | P2 | Decide what processes Office, text and CSV files (decision 2 below) | Each accepted type has a service that handles it, or is refused at upload | Needs owner |

### M5: History and results

| ID | Priority | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| R1 | P2 | List a user's recent batches with a status filter | The last 50 batches are listed, and only the user's own | In progress |
| R2 | P2 | Download one result, or a batch as a ZIP with a metadata file | A large result streams without being loaded into memory | In progress |
| R3 | P2 | Retry a failed job from the page | A retried job runs again and keeps its history | In progress |
| R4 | P2 | Give each failure a plain message and a suggested action | No raw status codes or stack traces reach the user | In progress |

### M6: Production ready

| ID | Priority | Work | Done when | Status |
| --- | --- | --- | --- | --- |
| P1 | P1 | Production image and Compose files that start | The container smoke test passes in CI | Done |
| P2 | P1 | Clear dependency advisories that block merging | The required CI checks are green on `main` | Done |
| P3 | P1 | Run the frontend's lint, type check, unit tests and build in CI | A type error in the frontend fails a pull request | In progress |
| P4 | P2 | Serve the built page and the API from one address, with security headers | The production page can upload through its own address | In progress |
| P5 | P2 | Make quality gates that cannot fail do their job, or remove them | A planted violation turns each gate red | In progress |
| P6 | P2 | Decide on the base-image findings that have no Debian fix (decision 3 below) | The container scan is green for reasons someone reviewed | Needs owner |
| P7 | P2 | Add a `/metrics` endpoint with request, queue and job figures | A dashboard shows queue depth and failure rate | Not started |
| P8 | P2 | Load test with 100 users and 1,000 files | The targets in the [tech spec](./tech-spec.md) are met, or the gap is written down | Not started |
| P9 | P2 | Write the user guide and the troubleshooting page | A new user uploads and finds a result in under 15 minutes | Not started |
| P10 | P2 | Test the whole flow in CI: upload, queue, worker, status, result | The test uses real Redis and a real worker with stand-in services | Not started |
| P11 | P3 | Report errors from the API and the worker to Sentry when a key is set | A planted error appears once, without personal data | In progress |
| P12 | P3 | Limit actions by group, using the Access group claim | An owner decision says which groups can do what | Not started |

## Decisions needed from the owner

1. **How files are handed over.** The written contracts describe shared object storage, a `trace_id` layout and signed
   callbacks. The services accept a direct upload with an API key, and neither implements the contract. *Working
   assumption*: use the direct upload the services support today, and move to object storage when they do.
2. **Office, text and CSV files.** Ingest accepts them and routes them to document processing, but Prepare-Doc handles
   only PDFs and images. *Working assumption*: such a job fails with a message that says so. The alternatives are to
   refuse these types at upload, or to convert them to PDF first.
3. **Base-image findings.** The container scan reports high-severity Debian packages that have no fixed version. They can
   be accepted with a review date, or removed by moving to a smaller base image.
4. **Template feedback rule.** `CLAUDE.md` requires adding feedback to `docs/template_feedback.md`, while that file has
   been kept out of version control on purpose. One of the two should change.

## Risks

| Risk | Likelihood | Impact | Response |
| --- | --- | --- | --- |
| The processing services change their API | Medium | High | Keep each service behind one client module, and test it against recorded responses |
| Contracts and code drift apart again | High | Medium | H6: one contract with a test on both sides |
| Redis runs out of memory | Low | High | A full Redis refuses new work instead of dropping queued work. S6 keeps it from filling up, and P7 makes the use visible |
| Uploads fill the disk | Medium | Medium | H5: a retention period, and a disk alert |
| Sign-in has only been tested with locally signed tokens | Medium | High | A5: a staging run before launch |
| Routing accuracy is unknown | Medium | Medium | U6: measure it, and allow a manual choice if it falls short |

## Definition of done

A change is done when the required CI checks are green, behaviour is covered by a test that fails without the change,
`CHANGELOG.md` and any affected guide are updated, and the row above says what is now true. Branch naming, commit style
and review rules are in the [contributing guide](../development/contributing.md).

## Earlier plan documents

These record how the work was first planned in December 2025. They are kept for history and are not maintained:
[phase 0](./phase-0-foundation.md), [phase 1](./phase-1-mvp-core.md), [phase 2](./phase-2-enhancement.md),
[phase 3](./phase-3-polish.md), [sprint 1](./sprint-1-implementation-plan.md), and the
[phase 0](./phase-0-completion-handoff.md) and [phase 1](./phase-1-completion-handoff.md) completion handoffs.
