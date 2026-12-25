---
title: "Project Vision & Scope: RAG Processor WebUI"
schema_type: planning
status: published
owner: core-maintainer
purpose: "Define the project vision, problem statement, solution overview, and scope boundaries."
tags:
  - planning
  - vision
  - scope
component: Strategy
source: "Initial project planning"
---

## TL;DR

RAG Processor WebUI is a React-based frontend that serves as the unified ingestion interface for a multi-pipeline RAG (Retrieval-Augmented Generation) system. It provides authenticated users with drag-and-drop file upload, automatic routing to specialized processing pipelines (image OCR, audio transcription, document processing, fusion), and real-time job monitoring via WebSocket. The pipeline it feeds ends at chunks: embedding, vector storage and search belong to downstream applications (owner decision D-31).

## Problem Statement

### Pain Point

RAG systems require preprocessing files (documents, images, audio) before they can be embedded and stored in vector databases. Currently, organizations building RAG applications face:

- **Manual Pipeline Selection**: Users must determine which preprocessing pipeline to use for each file type (OCR for scanned PDFs, transcription for audio, document parsing for Office files)
- **Fragmented Ingestion**: No unified interface - files must be submitted through separate tools or APIs for each pipeline
- **No Visibility**: Lack of real-time job status monitoring across processing pipelines
- **Scattered Results**: Processed outputs must be collected from each tool separately

This creates operational friction, increases error rates from misrouting files, and slows down RAG system development and deployment.

### Target Users

- **Primary**: Data engineers and ML engineers building RAG applications who need to ingest diverse document types into vector databases
- **Context**: Development and production environments where documents (PDFs, images, audio files, Office documents) must be preprocessed before embedding. Users need to batch-process files efficiently, monitor progress in real-time, and get their processed outputs in one place.

### Success Metrics

- **Time to Ingest**: 5+ minutes (manual pipeline selection + submission) → <30 seconds (automatic routing)
- **Routing Accuracy**: 80-85% correct manual classification → >95% automatic classification
- **User Onboarding**: 2+ hours to understand pipeline ecosystem → <15 minutes with unified UI
- **Job Visibility**: No real-time status (check logs/APIs manually) → Live WebSocket updates every 2-5 seconds

## Solution Overview

### Core Value

RAG Processor WebUI eliminates operational friction by providing a single, authenticated interface that automatically routes files to the correct preprocessing pipeline, monitors job progress in real-time, and offers the processed outputs for download, reducing ingestion time by 90% while improving accuracy.

### Key Capabilities (MVP)

1. **Authenticated File Upload**: Cloudflare Access-secured drag-and-drop interface supporting multi-file batch uploads with automatic content-type detection (PDFs, images, audio, Office documents) to ensure only authorized users can ingest data

2. **Intelligent Pipeline Routing**: Automatic classification and routing to specialized pipelines:
   - **Image OCR Pipeline**: Scanned PDFs and images with quality assessment
   - **Audio Transcription Pipeline**: Audio/video files with speech-to-text processing
   - **Document Processing Pipeline**: Born-digital PDFs and Office documents with text extraction
   - **Fusion Pipeline**: Combined processing for multi-modal documents

3. **Real-Time Job Monitoring**: WebSocket-based live status updates showing per-job and per-batch progress, estimated completion times, error reporting, and visual progress indicators without requiring page refreshes

4. **History and Results**: A list of the user's recent batches, with downloads of processed outputs and a retry for failed files

## Scope Definition

### In Scope (MVP)

- ✅ **Cloudflare Access Authentication**: JWT validation middleware, user attribution for audit trails, session management
- ✅ **Multi-File Upload Interface**: Drag-and-drop zone, file type validation, batch creation, upload progress indicators
- ✅ **Automatic Content Detection**: Magic byte scanning, MIME type validation, PDF classification (scanned vs born-digital), file extension fallback
- ✅ **Pipeline Routing Logic**: Route to image OCR, audio transcription, document processing, or fusion pipeline based on file characteristics
- ✅ **Job Queue Management**: Redis-backed job queue with priority support (low/normal/high), batch grouping, job lifecycle tracking (queued → processing → completed → failed)
- ✅ **Real-Time Status WebSocket**: Per-batch WebSocket connections with JWT authentication, status updates every 2-5 seconds, error notifications, estimated completion times
- ✅ **History and Results**: Recent batches per user, result download for a file or a batch, retry of failed jobs
- ✅ **Basic Error Handling**: Unsupported file type rejection, upload size limits, failed job retry mechanism, user-facing error messages

### Out of Scope

- ❌ **Vector Storage**: Embedding, vector stores and search belong to downstream applications (owner decision D-31)
- ❌ **RAG Query Interface**: User-facing RAG query/chat interfaces are handled by downstream systems, not this ingestion UI
- ❌ **Pipeline Implementation Details**: Internal workings of image OCR, audio transcription, document processing, and fusion pipelines are external dependencies
- ❌ **Identity Provider Management**: Cloudflare Access configuration, OAuth provider setup, user provisioning are managed externally via Cloudflare dashboard
- 🔄 **Advanced Analytics Dashboard**: Job statistics, processing time analytics, cost tracking (deferred to Phase 2)
- 🔄 **Bulk Upload via S3/API**: Direct S3 bucket monitoring, programmatic bulk ingestion API (deferred to Phase 2)
- 🔄 **Custom Pipeline Configuration**: User-defined preprocessing rules, custom pipeline creation (deferred to future)

## Constraints

### Technical

- **Platform**: Web application (React frontend, FastAPI backend gateway)
- **Language**: Python 3.12+ for backend services, TypeScript for frontend
- **Performance**:
  - WebSocket latency < 2 seconds for status updates
  - File upload handling up to 100MB per file by default, configurable up to 500MB
  - Support 100+ concurrent users
  - Batch processing throughput: 1000+ files/hour (aggregate across pipelines)
- **Authentication**: Must integrate with Cloudflare Access infrastructure (JWT-based)
- **Deployment**: Docker Compose for initial deployment, Cloudflare Tunnel for secure ingress
- **Browser Support**: Modern evergreen browsers (Chrome 90+, Firefox 88+, Edge 90+, Safari 14+)

### Business

- **Timeline**: No fixed date. The order of work is in the [project plan](PROJECT-PLAN.md)
- **Resources**: Single developer (leveraging existing pipeline infrastructure)
- **Dependencies**: Requires processing pipeline APIs to be stable and documented, Cloudflare Access pre-configured
- **Operational**: Must maintain <5 second TTFB (time to first byte) for UI responsiveness, 99% uptime for ingestion gateway

## Assumptions to Validate

- [ ] **Pipeline API Stability**: Processing pipeline APIs provide stable HTTP endpoints with documented
  request/response formats and error codes. *Checked 2026-12-25* by reading the services' code, not running
  them: their written contracts describe a different interface (decision 2 in the [project plan](PROJECT-PLAN.md))
- [ ] **Cloudflare Access Configuration**: Cloudflare Access is already configured with appropriate application audience tags
- [ ] **File Size Distribution**: Typical file sizes are <100MB, fitting within single HTTP request upload limits without requiring multipart chunking
- [ ] **User Volume**: Peak concurrent users will not exceed 100 during MVP phase, allowing for straightforward Redis queue management without horizontal scaling
- [ ] **Network Reliability**: Internal Docker network communication between gateway and processing pipelines is reliable (<1% packet loss), justifying synchronous HTTP calls for job submission
- [ ] **WebSocket Scaling**: Single WebSocket server instance can handle 100 concurrent connections without requiring dedicated message broker (e.g., Redis Pub/Sub)

## Related Documents

- [Architecture Decisions](adr/README.md)
  - [ADR-001: Initial Architecture](adr/adr-001-react-fastapi-architecture.md)
- [Technical Spec](tech-spec.md)
- [Development Roadmap](roadmap.md)
