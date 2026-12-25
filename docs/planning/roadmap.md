---
title: "Development Roadmap: RAG Processor WebUI"
schema_type: planning
status: published
owner: core-maintainer
purpose: "Order of work and user stories for RAG Processor WebUI."
tags:
  - planning
  - roadmap
component: Strategy
source: "PROJECT-PLAN.md"
---

> **Updated**: 2026-12-25. First version: 2025-12-05.

This page gives the order of work and the user stories. Status, priorities and the detailed backlog are kept in one
place, the [project plan](./PROJECT-PLAN.md), so that the two pages cannot disagree.

## Order of work

```mermaid
flowchart LR
    M0["M0<br/>Development<br/>environment"] --> M1["M1<br/>Sign-in"]
    M1 --> M2["M2<br/>Upload and<br/>routing"]
    M2 --> M3["M3<br/>Live status"]
    M3 --> M4["M4<br/>Processing<br/>handoff"]
    M4 --> M5["M5<br/>History and<br/>results"]
    M5 --> M6["M6<br/>Production<br/>ready"]
```

Live status comes before the handoff on purpose. Without it, nobody can tell whether a handoff worked.

## User stories

### US-001: Sign-in (M1)

As a data engineer, I sign in through Cloudflare Access so that only authorised people can submit files.

- A visitor without a session is sent to sign in.
- A signed-in user sees the upload page and their email address.
- A changed, expired or wrongly addressed token is refused with status 401.
- A short Cloudflare outage does not sign everyone out.

### US-002: Upload (M2)

As a data engineer, I drop several files at once so that I can process documents in batches.

- The page accepts many files and shows upload progress.
- Each refused file is listed with its reason, and the accepted files still go through.
- The upload returns a batch that the user can open.
- The limit is 100 MB for each file by default.

### US-003: Routing (M2)

As a data engineer, I have files routed for me so that I do not classify them by hand.

- A scanned PDF or an image goes to OCR, and a born-digital PDF goes to document processing.
- Audio and video go to transcription.
- The job shows the routing decision and why it was made.

### US-004: Queue and handoff (M3 and M4)

As a data engineer, I rely on the queue so that urgent files go first and nothing is lost.

- High priority jobs run before normal and low priority jobs.
- Jobs survive a restart of the worker or of Redis.
- A temporary failure is retried up to three times. A permanent one is not.
- A job is marked completed only after the processing service has returned a result.

### US-005: Live status (M3)

As a data engineer, I see progress without reloading the page so that I know when a batch is finished.

- A change appears within two seconds.
- The page reconnects after a dropped connection and shows what it missed.
- If live updates are not available, the page falls back to regular checks.

### US-006: History (M5)

As a data engineer, I find my earlier batches so that I can check or retry them.

- The last 50 batches are listed with a status filter, and only the user's own.
- A failed job can be retried from the page.

This story replaces the former US-006, the vector store handoff, which was cancelled by owner decision D-31.

### US-007: Results (M5)

As a data engineer, I download processed files so that I can review them.

- A finished job has a download button.
- A batch downloads as one ZIP with a metadata file.
- A large result streams without filling the server's memory.

## Related documents

- [Project plan](./PROJECT-PLAN.md): status, backlog, risks and open decisions
- [Project vision](./project-vision.md): problem, scope and success metrics
- [Technical spec](./tech-spec.md): architecture, API and data model
- [ADR-001](./adr/adr-001-react-fastapi-architecture.md): the architecture decision
