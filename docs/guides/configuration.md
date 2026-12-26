---
title: "Configuration"
schema_type: common
status: published
owner: core-maintainer
purpose: "Configuration guide for RAG Processor."
tags:
  - guide
  - configuration
---

The API and the worker read their settings from environment variables that start with `RAG_PROCESSOR_`. The settings
and their validation are defined in `src/rag_processor/core/config.py`.

## Where values come from

1. Environment variables. They always win.
2. A `.env` file in the directory the process starts in. Copy `.env.example` to `.env` to begin. The environment
   variable `RAG_PROCESSOR_ENV_FILE` names a different file; set it to an empty value to read none.
3. The defaults below.

A name without the prefix, such as `LOG_LEVEL`, has no effect on the application itself. Docker Compose reads those
names from the same `.env` file and passes them on; see [Docker Compose](#docker-compose). A misspelled
`RAG_PROCESSOR_` name is ignored without an error, so check it against the tables below.

## Settings

List values are JSON arrays, for example `["https://rag.example.com"]`.

### Logging

| Variable | Description | Default |
|----------|-------------|---------|
| `RAG_PROCESSOR_LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL` | `INFO` |
| `RAG_PROCESSOR_JSON_LOGS` | Write logs as JSON | `false` |
| `RAG_PROCESSOR_INCLUDE_TIMESTAMP` | Add a timestamp to each log entry | `true` |

### Authentication and browser access

| Variable | Description | Default |
|----------|-------------|---------|
| `RAG_PROCESSOR_ENVIRONMENT` | `development`, `staging` or `production`. Production refuses to start with authentication off | `development` |
| `RAG_PROCESSOR_CLOUDFLARE_ENABLED` | Require a Cloudflare Access token. Turn off for local development only | `true` |
| `RAG_PROCESSOR_CLOUDFLARE_TEAM_DOMAIN` | Team domain as a host name, for example `myteam.cloudflareaccess.com` | empty |
| `RAG_PROCESSOR_CLOUDFLARE_AUDIENCE_TAG` | Audience tag of the Access application | empty |
| `RAG_PROCESSOR_JWKS_STALE_SECONDS` | How long cached Cloudflare signing keys outlive their one-hour lifetime while the certs endpoint cannot be reached | `86400` |
| `RAG_PROCESSOR_CORS_ALLOWED_ORIGINS` | Further origins that may call the API from a browser. `*` is refused at startup | `[]` |
| `RAG_PROCESSOR_DOCS_ENABLED` | Serve `/openapi.json`, `/docs` and `/redoc`, which need no sign-in | `true` |
| `RAG_PROCESSOR_METRICS_ENABLED` | Serve Prometheus metrics at `/metrics`, which needs no sign-in; see [Operations](operations.md#monitoring) | `true` |

The API does not start when authentication is on and `RAG_PROCESSOR_CLOUDFLARE_TEAM_DOMAIN` (a host name, without
`https://`) or `RAG_PROCESSOR_CLOUDFLARE_AUDIENCE_TAG` is missing.

### Rate limiting

| Variable | Description | Default |
|----------|-------------|---------|
| `RAG_PROCESSOR_RATE_LIMITING_ENABLED` | Limit requests per client IP | `true` |
| `RAG_PROCESSOR_RATE_LIMIT_RPM` | Requests per minute per IP | `60` |
| `RAG_PROCESSOR_RATE_LIMIT_TRUSTED_PROXIES` | Networks (CIDR) of the reverse proxies in front of the API | `[]` |
| `RAG_PROCESSOR_RATE_LIMIT_CLIENT_IP_HEADER` | Header in which a trusted proxy passes the client's address | `CF-Connecting-IP` |

Rate limits apply per client address. Behind a proxy every request comes from the proxy, so list its network in
`RAG_PROCESSOR_RATE_LIMIT_TRUSTED_PROXIES`; the header from anyone else is ignored, because a client can send any value.
`docker-compose.prod.yml` uses `X-Forwarded-For` and trusts `172.16.0.0/12`, where Docker usually creates its networks.

POST, PUT, PATCH and DELETE requests from a web page are accepted only if the page's origin has the same host and port as
the `Host` header the API receives, or is listed in `RAG_PROCESSOR_CORS_ALLOWED_ORIGINS`. A proxy must therefore pass on
the browser's `Host` header including the port (nginx: `proxy_set_header Host $http_host`), or the public origin must be
listed. Requests without an `Origin` header, such as from `curl`, are not affected.

### Queue and Redis

| Variable | Description | Default |
|----------|-------------|---------|
| `RAG_PROCESSOR_ENQUEUE_ENABLED` | Save uploads to Redis and queue them. Needs a running worker | `false` |
| `RAG_PROCESSOR_REDIS_HOST` | Redis host | `localhost` |
| `RAG_PROCESSOR_REDIS_PORT` | Redis port | `6379` |
| `RAG_PROCESSOR_REDIS_PASSWORD` | Redis password | empty |
| `RAG_PROCESSOR_REDIS_DB` | Redis database number, 0 to 15 | `0` |
| `RAG_PROCESSOR_JOB_RETENTION_DAYS` | Days Redis keeps batch and job data after its last change. `0` keeps it forever. The API and worker need the same value | `7` |
| `RAG_PROCESSOR_FILE_RETENTION_DAYS` | Delete the files and results of finished work this many days old, once its records have expired. Deleted files cannot be recovered. `0` keeps them | `0` |
| `RAG_PROCESSOR_STALE_JOB_SWEEP_INTERVAL_SECONDS` | How often the API marks lost jobs failed. At least `5` | `60` |
| `RAG_PROCESSOR_READINESS_REQUIRE_REDIS` | Let `/health/ready` return 503 when Redis is down | `false` |

With `RAG_PROCESSOR_ENQUEUE_ENABLED` off, uploads are only stored. The upload response then says
`"status": "stored"` and `"tracked": false`.

### Uploads

| Variable | Description | Default |
|----------|-------------|---------|
| `RAG_PROCESSOR_UPLOAD_DIR` | Directory for uploaded files. Must be writable | `/data/uploads` |
| `RAG_PROCESSOR_RESULT_DIR` | Where the worker writes what the downstream services return. Must be writable | `/data/results` |
| `RAG_PROCESSOR_MAX_FILE_SIZE_MB` | Largest accepted file, 1 to 500 | `100` |
| `RAG_PROCESSOR_MAX_FILES_PER_UPLOAD` | Most files in one upload, at least 1 | `100` |
| `RAG_PROCESSOR_MAX_UPLOAD_TOTAL_MB` | Largest combined size of the files in one upload, at least 1. A request more than 1 MB over it is refused before it is received | `500` |
| `RAG_PROCESSOR_ALLOWED_MIME_TYPES` | Accepted file types | PDF, images, audio, video, Office, text |

### PDF classification

Each PDF is read in a child process, so that a hostile or broken file cannot stall the API.

| Variable | Description | Default |
|----------|-------------|---------|
| `RAG_PROCESSOR_PDF_PROBE_MAX_PAGES` | Pages read to classify a PDF, spread evenly over the document | `10` |
| `RAG_PROCESSOR_PDF_PROBE_TIMEOUT_SECONDS` | A PDF that takes longer to classify is rejected | `10` |
| `RAG_PROCESSOR_PDF_PROBE_MEMORY_MB` | A PDF that needs more memory to classify is rejected, at least 256 | `384` |
| `RAG_PROCESSOR_PDF_PROBE_CONCURRENCY` | PDFs classified at the same time by one API process, up to 64. The others wait their turn, and the wait does not count against the time limit. `0` takes the CPUs the process may use, at least 2 and at most 8 | `0` |
| `RAG_PROCESSOR_PDF_SCANNED_CHARS_THRESHOLD` | Under this many characters per page, a PDF or page with a picture or no readable text is scanned | `50` |
| `RAG_PROCESSOR_PDF_SCANNED_HIGH_CONFIDENCE_CHARS` | Below this, "scanned" is reported with high confidence | `10` |
| `RAG_PROCESSOR_PDF_DIGITAL_HIGH_CONFIDENCE_CHARS` | Above this, "born digital" is reported with high confidence | `200` |

Each PDF being classified is a process of its own (about 24 MB in the load test, more for a heavy
file, up to the memory limit above). Allow for that in the API's memory limit when you raise the
concurrency.

### Downstream services

| Variable | Description | Default |
|----------|-------------|---------|
| `RAG_PROCESSOR_PIPELINE_CONFIG_PATH` | YAML file that describes the downstream services | `config/pipelines.yaml` |

`config/pipelines.yaml` takes the addresses and keys from these environment variables. They have no prefix and are not
settings, so without Docker the application does not read them from `.env`: export them in the worker's shell.

| Variable | Description | Default |
|----------|-------------|---------|
| `PREPARE_DOC_URL`, `PREPARE_DOC_API_KEY` | Prepare-Doc, which processes PDFs and images | empty: not set up |
| `PREPARE_AUDIO_URL`, `PREPARE_AUDIO_API_KEY` | Prepare-Audio, which transcribes audio and video | empty: not set up |
| `PREPARE_AUDIO_LANGUAGE` | Language passed to Prepare-Audio | `en` |
| `PREPARE_DOC_MAX_FILE_SIZE_MB` | Largest file Prepare-Doc accepts, its `IMGPREP_API_MAX_FILE_SIZE_MB` | `50` |
| `PREPARE_AUDIO_MAX_FILE_SIZE_MB` | Largest file Prepare-Audio accepts, its `AUDIO_MAX_FILE_SIZE_MB` | `500` |
| `PREPARE_AUDIO_MAX_DURATION_HOURS` | Longest recording it accepts, its `AUDIO_MAX_DURATION_HOURS` | `4` |

A job for a service without a URL fails with the error code `pipeline_not_configured`.

While background processing is on, an upload over a limit of the service that would process it is refused
with a reason that names the limit. The API enforces this, so it needs these limit variables as well as the
worker. `GET /api/v1/ingest/limits` reports the size limits in force; the web page uses it.

Prepare-Audio applies its size limit to the whole request, not to the file alone, so the largest recording that is
accepted is a few hundred bytes under the limit.

The length of a recording is read from the headers of the file (WAV, FLAC, MP3, Ogg, MP4, M4A, QuickTime and
WebM), and a recording more than 5 seconds over the limit is refused. A file whose length cannot be told is
accepted and left to Prepare-Audio, for example a fragmented MP4, a WebM saved straight from a browser recorder,
a FLAC without a sample count or a file of another kind that you have added to the allowed types. The figure is kept at or under what Prepare-Audio measures with FFprobe, so
some files are accepted that the service then refuses: an MP3 without a frame count whose bit rate varies is
one. The variable takes `0.1` or more; to stop the check, set it higher than any recording.

The length is also kept on the job record, and the
[time estimate](operations.md#time-estimates) goes by it, also where no limit applies. A reading that is only a
floor under the length (such an MP3, one whose header does not fit its size, a fragmented MP4, an MP4 whose media
header and sample table disagree, or a compressed WAV whose sample count and data disagree) may refuse a file but is
not kept.

Time limits are set in `config/pipelines.yaml`. As shipped, Prepare-Doc has up to 900 seconds for a document and
is asked up to three times, so a job can take 2760 seconds before it fails. Prepare-Audio has two hours for a
recording. A status request that gets no answer within 60 seconds is repeated; the recording is not sent again.

Prepare-Doc processes only the first 100 pages of a PDF, unless its own setting
`IMGPREP_API_MAX_PDF_PAGES_PER_REQUEST` says otherwise. The limit cannot be raised per request. A job for a longer
document is `completed` with a `pages_truncated` warning that says how many pages are missing.

Of a TIFF with several pages, Prepare-Doc processes only the first and does not say so. The worker counts the pages
itself and adds the same warning.

Prepare-Audio completes a job even when it cannot generate the transcript files, and then answers 404 for them. The
job is `completed` with a `transcript_files_missing` warning that names the files. The service records the cause as
`artifacts_error` in `result.json` and in its own log. A recording in which it hears no speech is one such cause.

## Error reporting

Set `SENTRY_DSN` to report unhandled errors and error log entries of the API and the workers to Sentry, or a server
that speaks its protocol. The Docker image includes the SDK; without Docker, run
`uv sync --extra api --extra monitoring`. `SENTRY_ENVIRONMENT`, `SENTRY_RELEASE`, `SENTRY_TRACES_SAMPLE_RATE` and
`SENTRY_PROFILES_SAMPLE_RATE` (both `0.1` by default) are optional. Docker Compose passes these names on from `.env`;
without Docker they are read from environment variables only.

What is left out of a report:

- request bodies, query strings, cookies, tokens and local variables;
- the fields of a log line, except `job_id`, `batch_id`, `error_code`, `pipeline`, `status` and `queue`;
- e-mail addresses, which are replaced by `[email]`;
- any exception text that names a file, unless the file is one the service named itself; while a worker runs a job,
  the uploader's file name and e-mail address are masked wherever they appear.

## Examples

Local development without Docker, in `.env`:

```bash
RAG_PROCESSOR_CLOUDFLARE_ENABLED=false
RAG_PROCESSOR_UPLOAD_DIR=output/uploads
RAG_PROCESSOR_LOG_LEVEL=DEBUG
```

Production, as environment variables:

```bash
RAG_PROCESSOR_JSON_LOGS=true
RAG_PROCESSOR_CLOUDFLARE_TEAM_DOMAIN=myteam.cloudflareaccess.com
RAG_PROCESSOR_CLOUDFLARE_AUDIENCE_TAG=your-audience-tag
RAG_PROCESSOR_ENQUEUE_ENABLED=true
RAG_PROCESSOR_REDIS_HOST=redis.internal
RAG_PROCESSOR_REDIS_PASSWORD=your-redis-password
```

## Docker Compose

`docker-compose.yml` sets the `RAG_PROCESSOR_` variables for the containers. Change them through these names, in `.env`
or in your shell:

| Variable | Description | Default |
|----------|-------------|---------|
| `LOG_LEVEL` | Log level of the API and workers | `INFO`, `WARNING` in production |
| `JSON_LOGS` | JSON logs. Always on in production | `false` |
| `REDIS_PASSWORD` | Redis password. Required in production | `redispassword` |
| `REDIS_MAXMEMORY` | Memory Redis may use before it refuses writes; see [Redis memory](operations.md#redis-memory) | `2gb` |
| `ENQUEUE_ENABLED` | Queue uploads for the worker | `true` |
| `RAG_PROCESSOR_FILE_RETENTION_DAYS`, `RAG_PROCESSOR_JOB_RETENTION_DAYS` | Passed on under their own names; see [Queue and Redis](#queue-and-redis) | `0`, `7` |
| `CLOUDFLARE_ENABLED` | Authentication. Always on in production | `false` |
| `CLOUDFLARE_TEAM_DOMAIN`, `CLOUDFLARE_AUDIENCE_TAG` | Cloudflare Access. Required in production | empty |
| `CORS_ALLOWED_ORIGINS` | Trusted origins in production, as a JSON array | `[]` |
| `RATE_LIMIT_TRUSTED_PROXIES`, `FORWARDED_ALLOW_IPS` | Proxy networks in production; see [Rate limiting](#rate-limiting) | `172.16.0.0/12` |
| `PREPARE_DOC_*`, `PREPARE_AUDIO_*` | Passed to the workers; see [Downstream services](#downstream-services) | see above |
| `SENTRY_*` | Error reporting of the app and the workers; see [Error reporting](#error-reporting) | off |
| `WORKER_REPLICAS`, `PRIORITY_WORKER_REPLICAS`, `DOCUMENT_WORKER_REPLICAS` | Workers for every job, for high priority only, and for documents only; see [Operations](operations.md#workers) | `2`, `1`, `1` |
| `APP_PORT`, `FRONTEND_PORT`, `REDIS_PORT` | Ports on the host | `8000`, `3000`, `6379` |

"In production" means started with `docker-compose.prod.yml`, where the frontend port defaults to `80`.

## Reading settings in code

```python
from rag_processor.core.config import settings

print(settings.log_level)
```
