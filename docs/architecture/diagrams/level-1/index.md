---
title: "Level 1: Ingest Architecture"
schema_type: common
status: published
owner: core-maintainer
purpose: "Component view of the Ingest service (rag-processor) as built, with gaps marked."
tags:
  - architecture
  - level-1
---

Ingest accepts uploads, identifies and classifies each file, picks a target pipeline, sends the file to Prepare-Doc or
Prepare-Audio and tracks job status. Both handoffs have been tested against stand-in services only. Context:
[Level 0](../level-0/index.md).

## Components

```mermaid
flowchart LR
    UI["React UI<br/>frontend/ (Vite)"]
    subgraph app["FastAPI app (src/rag_processor)"]
        AUTH["auth/cloudflare.py<br/>Access JWT check"]
        API["api/: ingest, batch, results,<br/>user, health; metrics.py"]
        WS["websocket/<br/>/ws/batch/id"]
        ROUTE["routing/<br/>detector, classifier, router"]
    end
    STORE[("Local disk<br/>/data/uploads<br/>/data/results")]
    REDIS[("Redis<br/>jobs, batches, events")]
    WORKER["RQ workers<br/>queue/, pipelines/"]
    DOWN["Prepare-Doc / Prepare-Audio<br/>(HTTP)"]

    UI -- "upload, status, results" --> API
    UI -- "WebSocket" --> WS
    API --> AUTH
    API --> ROUTE
    API -- "write files" --> STORE
    API -- "persist and enqueue<br/>if enqueue_enabled" --> REDIS
    REDIS --> WORKER
    STORE -- "uploaded file" --> WORKER
    WORKER -- "send file" --> DOWN
    WORKER -- "results" --> STORE
    WORKER -- "status, events" --> REDIS
    REDIS --> WS
```

## Data flow

1. The UI posts one or more files to `POST /api/v1/ingest` (`api/ingest.py`). The request is authenticated with a
   Cloudflare Access JWT (`auth/cloudflare.py`).
2. Each file is validated, then written to `{upload_dir}/{batch_id}/` on local disk (`upload_dir` defaults to
   `/data/uploads`, `core/config.py`).
3. `routing/` detects the type from magic bytes (`detector.py`), splits PDFs into scanned and born-digital with
   pdfplumber (`classifier.py`), and maps the class to a target pipeline (`router.py`): scanned PDF and image to OCR,
   born-digital PDF and other documents to document processing, audio and video to transcription, unknown to none.
4. If `enqueue_enabled` is true (off by default, on in the Compose files), the batch and jobs are saved to Redis and
   enqueued on RQ, recordings in queues of their own so that a worker can leave them alone and keep documents moving.
   Otherwise the upload returns with `tracked: false` and nothing processes the files.
5. An RQ worker (`queue/`) sends the file to the service that `config/pipelines.yaml` names for its pipeline
   (`pipelines/`), stores what comes back under `{result_dir}/{trace_id}/`, and only then marks the job completed. A
   failure is recorded on the job with an error code.
6. Every change is published to Redis and pushed to the web page over `WS /ws/batch/{batch_id}`. Delivery is
   best-effort: an event prompts the page to ask the status API again, and the page also polls that API, which
   recovers a missed event. The page lists earlier batches, retries failed jobs and downloads results.

## Interfaces

| Interface | Direction | State |
| --- | --- | --- |
| `/health` | In | Built |
| `/api/v1/user` | In | Built |
| `POST /api/v1/ingest`, `GET /api/v1/ingest/health`, `GET /api/v1/ingest/limits` | In | Built |
| Batch list, batch and job status, result downloads, retry (`/api/v1/batch`) | In | Built |
| `WS /ws/batch/{batch_id}` | In | Built |
| `GET /metrics` (no sign-in, internal network only) | In | Built |
| Prepare-Doc `POST /process`, Prepare-Audio `POST /api/v1/process` | Out | Built, not run against real services |
| Writes to shared object storage (`00-source/`) | Out | Not built |

## Gaps against the Level 0 design

The Level 0 page describes Ingest writing the original upload to `00-source/` in S3-compatible storage, and the
contracts (`ingest-prepare-doc-contract.md`, `ingest-prepare-audio-contract.md` in
[image-preprocessing-detector](https://github.com/williaby/image-preprocessing-detector)) define the handoff. The code
differs:

- Uploads and results are on local disk, not in object storage. Results use the `{trace_id}/01-preprocessed/` and
  `{trace_id}/02-transcribed/` layout; there is no `00-source/`.
- Both services take a direct file upload with an `X-API-Key` header, not an object storage path. Prepare-Audio answers
  with a job to poll, and Prepare-Doc answers with the result.
- Prepare-Doc's result holds quality scores and page facts, but no extracted text. Ingest does not call Unify.
- No service takes Office, GIF, text, Markdown or CSV files, so those jobs fail.

## Status

| Capability | Status |
| --- | --- |
| Upload, validation, local storage | Built |
| Cloudflare Access JWT auth | Built, not run against a real Access application |
| Type detection and scanned vs born-digital classification | Built, below the 95% accuracy target |
| Routing decision to a target pipeline | Built |
| Redis and RQ queue, workers, job and batch status | Built, enqueue off by default |
| WebSocket progress events | Built |
| React page: upload, status, history, retry, downloads | Built |
| HTTP handoff to Prepare-Doc and Prepare-Audio | Built, tested with stand-in services only |
| Object storage writes | Not built |

The [project plan](../../../planning/PROJECT-PLAN.md) lists what is still open.
