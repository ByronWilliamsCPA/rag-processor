---
title: "Technical Implementation Spec: RAG Processor WebUI"
schema_type: planning
status: published
owner: core-maintainer
purpose: "Define the technical architecture, data model, APIs, and security requirements for RAG Processor WebUI."
tags:
  - planning
  - tech_spec
  - architecture
component: Strategy
source: "Initial project planning, brought into line with the code on 2026-12-25"
---

> **Updated**: 2026-12-25. First version: 2025-12-05.
> This page describes the intended design. Anything not built yet is marked **Planned** and has a row in the
> [project plan](./PROJECT-PLAN.md). The exact dependency versions are in `pyproject.toml`, `uv.lock` and
> `frontend/package.json`, and are not repeated here.

## 1. Technology stack

| Area | Choice |
| --- | --- |
| Backend | Python 3.12, FastAPI, Pydantic Settings |
| Frontend | React 19, TypeScript, Vite, Tailwind CSS, zustand, react-dropzone |
| Queue and live state | Redis 7 with RQ, Redis publish and subscribe for live events |
| File identification | libmagic through python-magic, pdfplumber for PDF text |
| Packages | uv for the backend, npm for the frontend |
| Checks | Ruff, BasedPyright in strict mode, pytest with 80% coverage, ESLint, Vitest, Playwright |
| Delivery | Docker images, Docker Compose, Cloudflare Tunnel for ingress, GitHub Actions |
| Sign-in | Cloudflare Access |

## 2. Architecture

The gateway sits between the user and the processing services. It never processes documents itself. See
[ADR-001](./adr/adr-001-react-fastapi-architecture.md) for the reasoning and the
[Level 1 page](../architecture/diagrams/level-1/index.md) for the components as built.

| Component | Responsibility |
| --- | --- |
| React page | Upload, live status, history and downloads |
| FastAPI gateway | Sign-in check, validation, routing, queueing, status API, WebSocket |
| Redis | Batch and job records, RQ queues, recent events for replay |
| RQ worker | Sends each file to its processing service and records the outcome |
| Cloudflare Access and Tunnel | Single sign-on and ingress |

## 3. Data model

The models are `Batch` and `Job` in `src/rag_processor/models/`. One batch has many jobs, and one job is one file.

| Field | Values |
| --- | --- |
| Batch status | `queued`, `processing`, `completed`, `partial`, `failed` |
| Job status | `queued`, `processing`, `completed`, `failed` |
| Classification | `scanned_pdf`, `born_digital_pdf`, `image`, `audio`, `video`, `document`, `unknown` |
| Pipeline | `ocr`, `transcription`, `doc_processing`, `fusion`, `none` |
| Priority | `high`, `normal`, `low` |

### Routing

| Classification | Pipeline | Service |
| --- | --- | --- |
| `scanned_pdf`, `image` | `ocr` | Prepare-Doc |
| `born_digital_pdf` | `doc_processing` | Prepare-Doc |
| `document` | `doc_processing` | None yet, see decision 3 in the [project plan](./PROJECT-PLAN.md) |
| `audio`, `video` | `transcription` | Prepare-Audio |
| `unknown` | `none` | None |

`fusion` is reserved. No classification routes to it.

### Storage

- **Redis** holds batch and job records, the queues, and the latest events of each batch.
- **Local disk** holds uploads in `/data/uploads/{batch_id}/`. Results go under `/data/results/`.

## 4. API specification

The exact request and response schemas are in the [OpenAPI document](../api/openapi.json), which is generated from the
code. This table is an overview.

| Method | Path | Purpose | Sign-in | State |
| --- | --- | --- | --- | --- |
| GET | `/health/live` | The process is running | No | Built |
| GET | `/health/ready` | The service can take traffic | No | Built |
| GET | `/health/startup` | Start-up has finished | No | Built |
| GET | `/api/v1/user/me` | The signed-in user | Yes | Built |
| POST | `/api/v1/ingest` | Upload one or more files as a batch | Yes | Built |
| GET | `/api/v1/ingest/health` | Whether uploads can be stored | Yes | Built |
| GET | `/api/v1/batch/{batch_id}` | One batch and its jobs | Yes, creator only | Built |
| GET | `/api/v1/batch/job/{job_id}` | One job | Yes, creator only | Built |
| GET | `/api/v1/batch` | The user's recent batches | Yes | Built |
| GET | `/api/v1/batch/job/{job_id}/result` | Download one result | Yes, creator only | Built |
| GET | `/api/v1/batch/{batch_id}/results` | Download a batch as a ZIP | Yes, creator only | Built |
| POST | `/api/v1/batch/job/{job_id}/retry` | Run a failed job again | Yes, creator only | Built |
| WS | `/ws/batch/{batch_id}` | Live events for one batch | Yes, creator only | Built |
| GET | `/metrics` | Figures for monitoring | No, internal network only | Built |

A batch or job that belongs to someone else is answered as not found, so that its existence is not revealed.

### Live events

Each message has `event_id`, `event_type`, `batch_id`, `job_id`, `status`, `message`, `data` and `timestamp`. The event
types are `job_queued`, `job_processing`, `job_completed`, `job_failed`, `batch_created`, `batch_completed` and
`batch_failed`. A client that reconnects sends the last `event_id` it saw as `last_event_id` and receives what it missed.

### Processing services

| Service | Request | Outcome |
| --- | --- | --- |
| Prepare-Audio | `POST /api/v1/process`, file upload, `X-API-Key` header | Status 202 with a job id, then poll `/api/v1/status/{job_id}` |
| Prepare-Doc | `POST /process`, file upload, `X-API-Key` header | The result is in the response |

Both rows describe the services as they are today. The written contracts describe a different design, see decision 2 in
the [project plan](./PROJECT-PLAN.md). Prepare-Doc's result holds no extracted text, see decision 1.

## 5. Security

### Sign-in

Cloudflare Access signs the user in and adds a signed token to each request in the `Cf-Access-Jwt-Assertion` header. The
gateway checks the signature, audience, issuer and expiry. A development mode without sign-in exists and must be switched
on explicitly.

### Permissions

Every signed-in user can upload, and can see only their own batches. Limits by Access group are possible later.

### Input checks

- **Type**: identified from the content. The file name is used only when the content gives no answer, and the type sent
  by the browser is never trusted. The allow-list is configurable and covers PDF, common image, audio and video formats, Office files, plain text, Markdown and CSV.
- **Size**: 100 MB for each file by default, configurable from 1 to 500 MB, and less where the processing service
  takes less. One request holds at most 100 files and 500 MB by default.
- **Rate**: a request limit for each client address.

### Data protection

- Traffic is encrypted up to the tunnel. The internal container network is not encrypted.
- In production, only the web page's container is published. Redis and the API are reachable only inside the network.
- Tokens, API keys and file contents are never logged.

## 6. Error handling

Reject a user's mistake at once with a clear reason. Retry a service's temporary failure, and record a permanent one with
a message that the user can act on.

| Situation | HTTP status | What the user does |
| --- | --- | --- |
| Missing or invalid sign-in | 401 | Sign in again |
| No accepted file in the request | 400 | Read the reason listed for each file |
| Upload too large | 413 | Send fewer or smaller files |
| Unknown batch or job, or someone else's | 404 | Check the link |
| Too many requests | 429 | Wait, then try again |
| Queue not available | 503 | Try again later |

A processing failure is not an HTTP error. It is recorded on the job.

Logs are structured and carry a correlation id: one per request in the gateway, and the job's `trace_id` in the worker.
The `trace_id` is also sent to the processing service as `X-Correlation-ID`.

## 7. Performance targets

The load test (item O9 in the [project plan](./PROJECT-PLAN.md)) checks them. Its
[latest results](../guides/load-testing.md#results-on-2026-12-26) miss two of them when all files arrive at once. The
specification does not say how large a burst has to be met.

| Measure | Target |
| --- | --- |
| Upload of a 10 MB file, 95th percentile | Under 2 seconds |
| Delay from a status change to the user's screen | Under 2 seconds |
| Users at the same time | 100 |
| Files per hour, all services together | 1,000 |
| Gateway processor use | Under 70% |
| Gateway memory use | Under 512 MB |

## 8. Testing strategy

- **Unit tests** cover each module with an in-memory Redis. Coverage must stay above 80%.
- **Integration tests** run the application with its real middleware.
- **Container smoke test** builds the image and checks that the API and the worker start.
- **Browser tests** run in Playwright.
- **Whole-flow test**: upload, queue, worker, status and result with real Redis and stand-in services (`tests/e2e`).

## 9. Deployment

`docker-compose.yml` runs the web page, gateway, worker and Redis for development. `docker-compose.prod.yml` adds the
production settings: it requires a Redis password and the Cloudflare Access settings, publishes only the web page, and
runs the tunnel. The [README](https://github.com/ByronWilliamsCPA/rag-processor#readme) has the commands.

## Related documents

- [Project vision](./project-vision.md): problem, scope and success metrics
- [ADR-001](./adr/adr-001-react-fastapi-architecture.md): the architecture decision
- [Project plan](./PROJECT-PLAN.md): status and backlog
