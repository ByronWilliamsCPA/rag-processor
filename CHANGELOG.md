# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Breaking Changes

- **api**: removed `target_vector_store` from the ingest API. Ingest is the front door of the Foundry pipeline, which
  ends at chunks; embedding, vector stores and search belong to downstream applications (owner decision D-31).
  Behavior change: `POST /api/v1/ingest` ignores a `target_vector_store` form value (no error, not stored, not
  echoed), and `GET /api/v1/batch/{batch_id}` no longer returns `target_vector_store`. Clients that read that response
  field must stop; clients that still send it keep working. `docs/api/openapi.json` was regenerated.
- **ingest**: the status code is 413 when every file was refused for its size (was 400), and when the upload has more
  than `RAG_PROCESSOR_MAX_FILES_PER_UPLOAD` files (default 100) or more than `RAG_PROCESSOR_MAX_UPLOAD_TOTAL_MB` in
  total (default 500). The shape of `detail` is unchanged.
- **ingest**: PDFs that are password-protected, damaged or too complex to analyse are refused at upload with a reason.
  They used to be accepted as scanned PDFs.
- **websocket**: `/ws/batch/{batch_id}` no longer accepts a token in the URL (`?token=`), because URLs are written to
  access logs. The Cloudflare Access JWT is read from the `Cf-Access-Jwt-Assertion` header, then from the
  `CF_Authorization` cookie.
- **websocket**: a connection without a valid login is closed with code 4401, and one for a batch that does not exist or
  belongs to someone else with 4404. Both used to refuse the handshake, which browsers report as a network error.
- **config**: removed the `vector_stores` block from `config/pipelines.yaml` and `VectorStoreConfig` /
  `PipelineConfiguration.vector_stores` from `rag_processor.core.pipeline_config`. A leftover `vector_stores` key in a
  config file is ignored.
- **config**: `config/pipelines.yaml` is now what the worker uses, and it names only the services that exist. `ocr` and
  `doc_processing` are Prepare-Doc; `transcription` is Prepare-Audio. Addresses and keys come from `PREPARE_DOC_URL`,
  `PREPARE_DOC_API_KEY`, `PREPARE_AUDIO_URL`, `PREPARE_AUDIO_API_KEY` and `PREPARE_AUDIO_LANGUAGE`. There are no
  `localhost` defaults. The `fusion`, `routing`, `rate_limiting` and `health_check` settings are gone, nothing read
  them. A missing or invalid file is now an error at startup.
- **worker**: run `python -m rag_processor.queue.worker` instead of `rq worker`. The new entrypoint applies the logging
  settings, checks the pipeline configuration and fails a job at once when its process is killed. It connects with the
  `RAG_PROCESSOR_REDIS_*` settings.

### Fixed

- **jobs**: jobs were marked `completed` without being processed. The worker now sends each file to its service and
  completes the job only after the result is stored. A job whose service has no URL fails with
  `pipeline_not_configured`; Office files, GIF, plain text and Markdown fail with `unsupported_file_type`, because
  no service accepts them yet.
- **websocket**: live updates work behind Cloudflare Access. The endpoint only looked for the token in the URL, where
  Cloudflare never puts it.
- **websocket**: invalid JSON, a JSON array or a binary frame no longer ends the connection. The client gets an `error`
  message instead.
- **websocket**: a client whose `last_event_id` is no longer stored receives the whole stored history instead of
  nothing.
- **jobs**: live updates now work. The WebSocket endpoint and its Redis bridge existed, but nothing ever published an
  event. Batch and job changes are now announced after they are stored.
- **jobs**: a batch could stay in `processing` for good when two workers finished its last jobs at the same moment, or
  be reported complete before all of its jobs were saved.
- **jobs**: a job that RQ delivers twice runs once, and a late worker can no longer overwrite a final status or bring
  back a deleted job.
- **jobs**: `QueueClient.enqueue(retry=n)` raised `AttributeError`. The test for it swallowed every exception.
- **docker**: the production image now starts. It was built without the `api` extra, so FastAPI and uvicorn were
  missing, and without `libmagic`, which the app loads on import. CI now runs the image with Redis and a worker and
  uploads a file (`scripts/smoke_test_container.sh`); before, it only built and scanned it.
- **docker**: `docker-compose.prod.yml` is valid again. `frontend` and `db` sat outside `services`, so Compose rejected
  the file. It also no longer mounts `./src` into production containers, publishes only the frontend, always enables
  Cloudflare Access, and requires `REDIS_PASSWORD`, `CLOUDFLARE_TEAM_DOMAIN` and `CLOUDFLARE_AUDIENCE_TAG`.
- **docker**: Redis uses `noeviction`. `allkeys-lru` could silently drop queued jobs and job state under memory pressure.
- **docker**: the development stack works without a Cloudflare account, allows the frontend's origin, reloads on source
  changes, has a health check that exists in the image, and listens on `127.0.0.1` only.
- **ingest**: uploads are copied to disk in 1 MB pieces instead of being read into memory whole, and type detection
  and routing no longer run on the event loop.
- **compose**: Redis may use 2 GB instead of 256 MB; `REDIS_MAXMEMORY` changes it. At 1,000 files an hour, the seven
  days of batches that are kept did not fit: within a few days uploads would fail and workers stop. `/metrics` now
  reports Redis's memory use and limit, and the example alerts warn at 80%. Redis no longer writes snapshots beside its
  append-only file, which is what it loads at startup.
- **ingest**: PDFs are classified a few at a time (`RAG_PROCESSOR_PDF_PROBE_CONCURRENCY`, by default the CPUs the
  process may use, from 2 to 8) on threads of their own, so the rest of the API no longer waits behind them. Uploaded
  files are released once they are on disk, before any is classified. A running upload now renews the claim on its
  `Idempotency-Key`, which a long wait could otherwise let expire.
- **ingest**: a request that lost its `Idempotency-Key` claim, because Redis was out of reach for as long as the claim
  lasts, no longer queues its files, which a repeat with the same key may be queueing too. It answers 503 and the client
  sends the upload again. The claim is confirmed just before the batch is queued.
- **ingest**: when Redis stored a new claim but its reply was lost, the key is released again, instead of answering 409
  for 20 minutes to repeats of an upload that was never started.
- **ingest**: every failure before the batch is queued, including a cancelled request, removes the files of that
  upload. A classifier error or a disconnect used to leave them on disk for good.
- **ingest**: files are stored as `<job_id><extension>`. Long, non-ASCII or repeated names no longer fail with a 500;
  the user's filename is kept as metadata only.
- **ingest**: real WAV, M4A and M4V uploads are accepted. libmagic calls them `audio/x-wav`, `audio/x-m4a` and
  `video/x-m4v`, which the allowlist does not contain. Upload validation and routing now share
  `rag_processor.routing.mime`, which maps every libmagic name to one canonical type.
- **ingest**: Office files that libmagic reports as `application/zip` are accepted when the archive's own member list
  proves they are Word, Excel or PowerPoint. Archives without that proof are refused, including ones libmagic used to
  accept because their first member is in a `word/` folder. Newer libmagic releases, which report many archives as
  unknown, get the same treatment.
- **ingest**: `.txt`, `.md`, `.markdown` and `.csv` files are accepted whatever libmagic makes of the words in them.
  Markdown with a code sample was refused as source code, notes starting with `From:` as an email, and JSON examples as
  `application/json`. `.md` files are now reported as `text/markdown`. A text extension never relabels binary content.
- **routing**: classifying a PDF is bounded. At most 10 pages spread over the document are read
  (`RAG_PROCESSOR_PDF_PROBE_MAX_PAGES`), in a child process with a time limit (`RAG_PROCESSOR_PDF_PROBE_TIMEOUT_SECONDS`,
  default 10) and a memory limit (`RAG_PROCESSOR_PDF_PROBE_MEMORY_MB`, default 384). A 2 KB PDF could block the event
  loop for 10 seconds, and a 300-page PDF used 2.4 GB.
- **api**: CORS preflight requests no longer get 401, and error responses carry CORS, correlation and security
  headers. `Content-Disposition` and the correlation headers are readable cross-origin.
- **auth**: users whose identity provider sends non-string custom claims or group objects can sign in. Service
  tokens get a clear 403.
- **websocket**: live updates start once Redis becomes reachable instead of staying off until a restart. `GET
  /health` answers 200 without a redirect.
- **api**: `/docs` and `/redoc` no longer render blank under the Content-Security-Policy.
- **observability**: a configured `SENTRY_DSN` now reports errors when the `monitoring` extra is installed (the
  Docker image does not include it yet), without request bodies, query strings or credentials. An unreadable DSN is
  logged and ignored.
- **frontend**: the production frontend image now passes `/api`, `/health` and `/ws` to the backend. Before, uploads
  and sign-in could not reach it.
- **frontend**: the UI calls the API on its own origin by default, so development no longer reports the API as
  offline and production no longer requests `/api/api/v1` paths. `VITE_API_URL` must be an origin without a path.
- **frontend**: an HTML answer no longer shows a signed-in user or a connected API.
- **frontend**: logout ends the Cloudflare Access session by default, and signed-out users get a Sign in button.
- **frontend**: the page title and description no longer show template placeholders, and the header fits narrow
  screens.
- **frontend**: the confirmation after a successful upload now appears. It was cleared in the same step that stored it.
- **frontend**: files with the same name are handled separately. Removing one used to remove all of them.
- **frontend**: the drop zone accepts the MIME types browsers really report for WAV, M4A, MP3, FLAC and Markdown files,
  and falls back to the file extension. The server still decides what is accepted.
- **frontend**: image previews that were never shown, and whose memory was never released, are no longer created.
- **frontend**: `useWebSocket` resets its retry delay after a good connection, no longer retries a refused subscription
  (close codes 1008, 4401 and 4404), reconnects when the server goes away (1001), replaces a connection that stopped
  answering, and ignores sockets of a previous batch or an unmounted component. It no longer sends a `token` parameter.
- **frontend**: a refused upload shows the reason given by the server for every status, not only for 400.
- **frontend**: one file that cannot be uploaded no longer discards the other files chosen with it.
- **frontend**: batch events that arrive twice or out of order are ignored.
- **version**: the health endpoints no longer report a hard-coded version 0.1.0.
- **release**: SLSA provenance generation no longer fails after a release, is skipped when nothing was released, and
  is attached only to the release that holds the attested files.
- **config**: settings read a `.env` file, as documented. Environment variables still take precedence.
- **ci**: the FIPS workflow fails when the checker fails, and the checker no longer reports DES inside ordinary
  identifiers while still reporting cipher words in names such as `EVP_des_ede3_cbc`.
- **ci**: the pre-push Qlty hooks fail when Qlty fails, and the external link report in pull request validation runs
  again.
- **dev**: nox test, lint, docstring and validation sessions run on a clean checkout, `pytest -n auto` no longer
  fails at random, `ruff format` no longer rewrites Markdown, and the front matter check passes on the whole docs
  tree.
- **api**: the OpenAPI document marks `/` as needing a Cloudflare Access token, matching the middleware.
- **docs**: README, contributing, security, configuration, release verification instructions and `.env.example` now
  describe what the code and workflows do.
- **pipelines**: an audio or video job that Prepare-Audio has lost is reported as "service not available, try again"
  instead of "service not set up".
- **routing**: PDFs with a few scanned pages among text pages, searchable scans (a picture with an invisible OCR
  text layer), cropped scans and PDFs whose fonts give no characters are now routed to OCR.
- **routing**: slides, short letters and other documents with little text and nothing else to read are no longer
  taken for scans.
- **ingest**: PDFs with white space before their header are no longer refused at upload.
- **results**: a PDF of which only the first 100 pages were processed, or a multi-page TIFF of which only the first
  page was, is no longer presented as complete.
- **ingest**: files over a processing service's size limit are refused at upload with a reason that names the limit.
- **pipelines**: a request that times out is retried where that is safe.
- **web**: upload errors and the API status box no longer show raw status codes.
- **storage**: Redis bookkeeping for file cleanup and per-user batch lists no longer grows without limit.
- **worker**: errors in workers are reported to Sentry, and one failure is reported once.
- **worker**: a short Redis outage no longer crashes workers, and workers that ride out a long one are listed again.
- **worker**: the job of a killed worker is marked `worker_lost` within minutes instead of hours.
- **jobs**: retrying a file no longer lets the other files in its batch expire early, and a batch with missing files
  is no longer shown as completed.
- **ingest**: a failed queueing says the files were not kept (instead of "Upload accepted"), and an unavailable
  service is named in plain words.
- **jobs**: the message for an internal processing error asks for the Batch ID and file name, not a job ID the user
  cannot see.
- **web**: the status box shows "Uploads Unavailable" when the server cannot reach its queue.
- **web**: a signed-out session, a rate limit or a server error on download, retry or the history list is no longer
  reported as a connection problem.
- **web**: upload requests stay within the server's file count and total size limits, also when they are lowered
  while the page is open, and the page gives the real reason for splitting an upload.
- **results**: a recording whose transcript files are missing is reported as an incomplete result, on the page, in
  `metadata.json` and in `result.json`. With no transcript text either, the message says that no speech may have
  been heard.
- **ingest**: a `.txt`, `.md` or `.csv` note that mentions `%PDF-` near its start is no longer refused as a damaged
  PDF.
- **jobs**: a file no longer stays "Queued" for good when a worker stops just as it takes the job. It is marked
  failed (`not_started`) after a few minutes and can be retried.
- **jobs**: a gateway that stops during an upload or a retry no longer leaves jobs marked queued that were never put
  on a queue, and a failed save no longer leaves a stray batch record.
- **jobs**: a dropped Redis connection can no longer delete a finished file's results, leave a file or batch stuck in
  Processing, or report a queued retry as refused. While Redis stays unreachable, a retry can still answer 503 although
  the job was queued.
- **jobs**: an earlier, given-up run of a file can no longer overwrite or fail its retry.
- **jobs**: a running file is no longer marked failed because the clocks of the gateway and worker machines differ.
- **frontend**: with one batch open, status changes now appear within about 1.5 seconds instead of up to about 3.5
  seconds.
- **frontend**: opening many batch panels no longer makes the page exceed the server's request limit. The panels
  share one request pace, and after a "too many requests" answer the page waits as asked (at most 5 minutes) and
  resumes by itself.
- **worker**: two long transcriptions no longer stop documents from being processed in the Docker Compose
  deployments.
- **worker**: a worker that was told to stop while it was writing a log line could carry on and take further jobs
  until it was killed. It now stops.
- **ingest**: WAV recordings in G.722 or Yamaha ADPCM format are now read at their full length. They could be read
  as half or a quarter as long, and so pass the length limit.

### Security

- **auth**: an unexpected error during token validation is answered with "Authentication failed". The text of the
  exception, which could name internal hosts, is only logged.
- **auth**: only `/health` and `/health/...` are public. Any path that started with `/health` was, for example
  `/healthz` or `/health-admin`. No such route exists today.
- **websocket**: connections from pages on other sites are refused. The `Origin` header must be missing, match the host,
  or be listed in `RAG_PROCESSOR_CORS_ALLOWED_ORIGINS`. Behind a proxy that rewrites `Host`, list the public origin.
- **websocket**: a connection is closed with 4401 when the login it was opened with expires.
- **docker**: moved to the 2026-12-19 `python:3.12-slim` build and applied Debian updates, which clears every
  HIGH or CRITICAL image finding that has a fix. `.trivyignore` became `.trivyignore.yaml` with expiry dates, and five
  suppressions for fixed findings were dropped.
- Dependencies: bumped filelock 4.7.0, soupsieve 4.1.6 and tornado 6.6.2 to clear 35 advisories that were failing the
  required CI Gate. Documented an exception for pillow 13.0.0 (CVE-2026-137940, no fixed release, unreachable here) and
  removed four suppressions for advisories that no longer apply. The OSV-Scanner ignore expires on 2027-02-23; the
  pip-audit ignore has no expiry and must be removed by hand once a fixed release exists.
- Dependencies: refreshed `uv.lock` to clear advisories reported by pip-audit and OSV-Scanner (urllib3 2.8.0, tornado 6.5.10, pyjwt 2.15.1, virtualenv 21.14.2, gitpython 3.2.0, jupyterlab 4.6.4, notebook 7.6.3).
- **auth**: the API refuses to start when Cloudflare authentication is enabled without a valid team domain and
  audience tag, or is disabled while `RAG_PROCESSOR_ENVIRONMENT` is `production`.
- **api**: `POST`, `PUT`, `PATCH` and `DELETE` requests from a browser origin other than the API's own host or
  `RAG_PROCESSOR_CORS_ALLOWED_ORIGINS` are refused with 403.
- **auth**: signing-key refreshes are rate bounded, so unknown key IDs or a Cloudflare outage no longer cause a
  fetch per request. Cached keys stay usable for `RAG_PROCESSOR_JWKS_STALE_SECONDS` (default 24 hours) during an
  outage.
- **security**: the client IP header is believed only from `RAG_PROCESSOR_RATE_LIMIT_TRUSTED_PROXIES`. WebSocket
  upgrades are now rate limited; a refused upgrade is answered with 403.
- **health**: public health responses no longer contain the Redis host, port, error text or the Python version.
- **logging**: Cloudflare Access tokens in WebSocket query strings are redacted from the API server's log.
- **frontend**: the UI is served with a content security policy and the security headers on every response.
- Frontend dependencies updated to clear all npm advisories, including axios 1.22.0 and Vite 8.4.4.
- **frontend**: nginx writes request paths to its log without the query string, which can carry an access token on a
  WebSocket URL.
- **routing**: warnings from the PDF parser no longer write text from uploaded files to the logs.
- **ingest**: oversized uploads are refused with 413 before being stored, unread when the length is declared.
- **errors**: error reports no longer carry e-mail addresses or file names.

### Added

- **storage**: `RAG_PROCESSOR_FILE_RETENTION_DAYS` deletes uploaded files and results once they are that old and their
  records have expired. It is off by default. Only files of work seen finished are deleted, so uploads that were never
  processed, and everything Redis holds no memory of, stay. Docker Compose now passes
  `RAG_PROCESSOR_JOB_RETENTION_DAYS` to the app and the worker.
- **api**: `GET /api/v1/batch` lists the user's batches, newest first, with `status`, `limit` and `offset`.
- **api**: results can be downloaded per file (`GET /api/v1/batch/job/{job_id}/result`) or per batch as a ZIP
  (`GET /api/v1/batch/{batch_id}/results`). Job responses include `has_result`. Batches uploaded before this release
  do not appear in the list.
- **api**: `POST /api/v1/batch/job/{job_id}/retry` queues a failed job again, without uploading the file a second time.
- **pipelines**: hand-off to Prepare-Doc (`POST /process`) and Prepare-Audio (`POST /api/v1/process`, then status and
  results). Temporary failures are retried within the job's time limit. Results are written to
  `{result_dir}/{trace_id}/01-preprocessed/` or `02-transcribed/`. Job responses include `trace_id`, which is also
  sent to the service as `X-Correlation-ID`. A transcription that comes back without a transcript is a failure.
- **ingest**: optional `Idempotency-Key` header on `POST /api/v1/ingest`. The same upload with the same key returns the
  original response for 24 hours instead of creating a second batch. The answer is 409 while the first request is
  running and 422 if the key was used for a different upload. Keys are separate per user, are released when the first
  request fails, and have no effect when `RAG_PROCESSOR_ENQUEUE_ENABLED` is false.
- **websocket**: every batch event has a `sequence`, counting from 1 within its batch. Clients should ignore an event
  whose `sequence` is not higher than the last one they saw for that batch. Events that arrive while a reconnecting
  client is being caught up are now sent after the older ones; before, they arrived first and a second time later.
- **jobs**: a failed job now carries `error_code` and `suggested_action` next to `error_message` in
  `GET /api/v1/batch/{batch_id}` and `GET /api/v1/batch/job/{job_id}`. Messages are written for the person who uploaded
  the file; the raw exception goes to the logs only.
- **jobs**: jobs whose worker was killed are marked failed (`worker_lost`) instead of staying in `processing` forever.
  The gateway checks every `RAG_PROCESSOR_STALE_JOB_SWEEP_INTERVAL_SECONDS` (default 60).
- **jobs**: batch and job records expire from Redis after `RAG_PROCESSOR_JOB_RETENTION_DAYS` (default 7, 0 keeps them
  forever). Records written before this release get an expiry the next time they change. Uploaded files are not deleted.
- **api**: `POST /api/v1/ingest` returns `tracked`, which is false when background processing is turned off and the
  batch therefore cannot be looked up.
- **ingest**: the response lists refused files in `rejected`, each with `filename` and `reason`. The list is empty when
  every file was accepted.
- **frontend**: live batch status after an upload, with progress, the pipeline and status of each file, and the reason
  and suggested action for failures. Updates arrive over the WebSocket, or every 5 seconds without one.
- **frontend**: "Recent batches" page with a status filter and paging. Pages and batches have their own links
  (`#/history`, `#/batch/{id}`).
- **frontend**: download one result, download all results as a ZIP, and retry a failed file.
- **frontend**: the upload result lists files the server did not accept, and says when stored files will not be
  processed.
- **frontend**: a selection over 90 MB is sent in several requests, because Cloudflare refuses a request over 100 MB.
  Each request makes its own batch. When one fails, the others are kept and only its files are sent again.
- **frontend**: uploads carry an `Idempotency-Key` header, which stays the same when the same files are sent again after
  a failure, so the server can recognize them.
- CI: Claude Tier 0 baseline PR review caller (`.github/workflows/claude-baseline-review.yml`), a thin caller of the org reusable in `ByronWilliamsCPA/.github`. Part of the org-wide tiered-pr-review rollout.
- **config**: settings `RAG_PROCESSOR_ENVIRONMENT`, `RAG_PROCESSOR_DOCS_ENABLED` and
  `RAG_PROCESSOR_JWKS_STALE_SECONDS`, and an `event_bridge` readiness check.
- **ci**: a Frontend Checks job runs lint, format check, type check, tests with coverage thresholds, build, `npm
  audit` and a smoke test of the built image. The CI Gate requires it.
- **api**: `scripts/export_openapi.py --check` reports an out-of-date `docs/api/openapi.json` with a diff, and the
  test suite runs it.
- **ci**: a "Full Test Suite" job runs every test with the 80% coverage floor on each change, and `CI Gate` requires
  it.
- **config**: `RAG_PROCESSOR_ENV_FILE` names the file that settings are read from; an empty value reads none.
- **tests**: an end-to-end test of upload, queue, worker, status and result, with the real gateway, worker and Redis
  and local stand-ins for Prepare-Doc, Prepare-Audio and Cloudflare Access (`tests/e2e`). The new `pipeline-e2e` CI
  job runs it and `CI Gate` requires it.
- **routing**: `scripts/measure_routing.py` measures routing accuracy on a generated labelled set, or on a local
  folder of files with a labels CSV, and `docs/guides/routing-accuracy.md` records the result: 88.0% on the
  generated set, short of the 95% target. A test fails when a correctly routed sample regresses.
- **results**: jobs and batches report warnings (`pages_truncated`, `warning_files`) in the API, the web page and
  the stored result.
- **ingest**: `GET /api/v1/ingest/limits` and the settings `PREPARE_DOC_MAX_FILE_SIZE_MB` (default 50) and
  `PREPARE_AUDIO_MAX_FILE_SIZE_MB` (default 500).
- **jobs**: a retried job keeps its earlier runs (`previous_attempts`), and failures say whether a retry can help
  (`retryable`).
- **results**: the batch ZIP contains `metadata.json` describing every file, without e-mail addresses.
- **docs**: a user guide and a troubleshooting page for the web page (`docs/guides/user-guide.md`,
  `docs/guides/troubleshooting.md`).
- **metrics**: Prometheus metrics at `GET /metrics` (requests, queue depth and wait, job outcomes, live workers),
  not reachable through the frontend; `RAG_PROCESSOR_METRICS_ENABLED` turns it off.
- **monitoring**: example Prometheus configuration, alert rules and a Grafana dashboard in `monitoring/`.
- **docs**: an operations guide for backup, restore, restart behaviour, monitoring and each alert.
- **worker**: a `--queues` option.
- **web**: the batch page shows the full Batch ID, and says when some files of a batch are no longer stored.
- **health**: `/health/ready` reports `uploads_available` and `version`.
- **monitoring**: alert `RagProcessorDiskNearlyFull` when under 10% of the uploads or results disk is free, and
  alert `RagProcessorWorkerLost` when a worker stops without being told to, also while other workers run. Both have
  Grafana panels.
- **worker**: `python -m rag_processor.queue.roster [--forget-lost]` lists the workers and forgets those that will
  not return.
- **tests**: a load test for the performance targets (`scripts/load_test.py`), with a guide for running and reading
  it. No full-size figures have been recorded yet.
- **ingest**: a recording (audio or video) whose headers show it to be more than 5 seconds longer than the
  transcription service accepts (4 hours by default, `PREPARE_AUDIO_MAX_DURATION_HOURS`) is now refused at upload,
  with its length and the limit named. A recording whose length cannot be read is accepted and checked by the
  service. This applies while processing is on.
- **deploy**: a `worker-documents` service (`DOCUMENT_WORKER_REPLICAS`, default 1) that never takes recordings, and
  a `--no-recordings` option for the worker.
- **frontend**: an unfinished batch shows about how long it still needs, as a range based on how long similar files
  took recently. Nothing is shown when that cannot be said.
- **api**: `GET /api/v1/batch/{batch_id}` returns `time_remaining`, a low and a high figure in seconds, or null. The
  estimate for audio and video goes by the length of the recording, not the size of the file.

### Changed

- **fuzzing**: the fuzz targets report unexpected exceptions. They caught every exception, so a parser crash could never
  be found.
- **frontend**: files over 90 MB are refused when they are chosen. The limit was 100 MB.
- **docs**: rewrote the project plan from a full repository review. It now states what works, what does not, a
  prioritised backlog with an acceptance test for each item, and the decisions that need the owner. The roadmap,
  technical spec and Level 1 page match the code, and the December 2025 phase plans are marked historical.
- **Renovate holds TypeScript 7 and requires-python bumps**: TypeScript major updates are disabled until typescript-eslint supports TypeScript 7 (its peer range is `<6.1.0`), and `requires-python` is no longer bumped automatically because it defines the supported interpreter range.
- **Renovate covers the npm frontend**: added `npm` to `enabledManagers` in
  `renovate.json` so `frontend/package.json` and `frontend/package-lock.json`
  are managed (previously only `pep621` and `github-actions` were enabled,
  leaving the frontend's npm vulnerabilities unmanaged). The `npm` datasource
  was added to both security `packageRules` so frontend CVEs receive the same
  priority and labels as Python, and a "npm dependencies" grouping rule keeps
  frontend update PRs batched.
- **config**: `RAG_PROCESSOR_RATE_LIMIT_TRUST_PROXY` is replaced by `RAG_PROCESSOR_RATE_LIMIT_TRUSTED_PROXIES`, a
  list of networks. Health probes are no longer rate limited.
- **docker**: `docker-compose.prod.yml` sets the production environment, turns the API documentation and schema off,
  and configures proxy trust so that users behind the tunnel get separate rate limits.
- **frontend**: `VITE_API_URL` is no longer a Docker build argument. The new `API_PROXY_TARGET` variable sets where
  the Vite dev server forwards requests.
- **frontend**: `/health` on the frontend now reports on the backend. The health check of nginx itself moved to
  `/nginx-health`.
- **docker**: the development frontend listens on `127.0.0.1` only and has its own image name,
  `rag_processor-frontend-dev`. After running the old development stack, start the production stack once with
  `--build` so that the old image is not reused.
- **version**: the service, its OpenAPI document and its start-up log report the released version. Container images
  take it from the `APP_VERSION` build argument (`RAG_PROCESSOR_VERSION` at run time). The version in
  `pyproject.toml` is now the placeholder `0.0.0.dev0`.
- **ci**: the performance regression gate compares a steadier routing score, including a 200-page PDF, with a 25%
  threshold.
- **release**: publishing to PyPI is manual only and needs the repository variable `PYPI_PUBLISH_ENABLED=true`.
- **tests**: the coverage floor is no longer part of the pytest options (run `pytest --cov-fail-under=80` to enforce
  it), and the `unit` and `integration` markers follow the test directory.
- **ci**: pull request checks now fail on dead code and on broken links between documentation files.
- **pipelines**: Prepare-Doc jobs have a 2760 s deadline (was 900 s) with up to 900 s per attempt, and status and
  result requests are repeated after 60 s without an answer.
- **pipelines**: a service's "file too large" answer is reported as `file_too_large` instead of `file_rejected`.
- **web**: Retry is offered only for failures that a retry can overcome.
- **compose**: two general workers and one high-priority worker now run (`WORKER_REPLICAS`,
  `PRIORITY_WORKER_REPLICAS`), get 60 seconds to finish on stop, and no longer have a fixed container name.
- **errors**: the image includes the Sentry SDK, and Compose passes the `SENTRY_` settings to the gateway and the
  workers.
- **web**: the page header says why your sign-in could not be checked, instead of "Auth Error".
- **api**: with background processing turned off, `POST /api/v1/ingest` reports the status `stored` instead of
  `queued`.
- **pipelines**: when the transcription service answers a recording with an internal error, the job says that the
  file may be damaged or the service may have a problem (new `error_code` `service_error`), instead of that the
  service is unavailable.
- **deploy**: the Compose workers run under Docker's init, so a worker stopped while still starting exits at once
  instead of being killed after the grace period.
- **ci**: the SonarCloud scanner waits for the quality gate and fails on a red one (on pull requests and on `main`;
  it does not run in the merge queue, where SonarCloud cannot report a gate), and the REUSE workflow fails if
  `LICENSES/MIT.txt` is missing.
- **jobs**: uploads with many files are queued much faster, and batch progress no longer slows down badly when many
  workers finish files of one batch at once (1,000 files on a local Redis: queueing from about 3.6 s to 0.4 s).
- **deploy**: Redis must be 6.0.6 or newer and allow `EVAL` and `TIME`. Keep the clocks of worker machines in step.
- **monitoring**: the `RagProcessorJobLostWorker` alert also covers `not_started` failures.
- **frontend**: with several batches open, each status panel is updated less often, and batches with news are asked
  about first. Panel messages now read "Checking for updates regularly." and "Could not get the latest status.
  Trying again shortly."
- **routing**: classifying a born-digital PDF uses about half to a third of the CPU it did (about 1.5 times faster
  for outlined text). Routing rules are unchanged; some very large PDFs that were refused as too complex are now
  accepted.
- **config**: if your Prepare-Audio accepts recordings longer than 4 hours, set `PREPARE_AUDIO_MAX_DURATION_HOURS`
  to match when you upgrade, or the gateway refuses them.
- **queue**: recordings wait in their own queues (`recordings-high`, `recordings-default`, `recordings-low`). Within
  one priority, documents are now processed before recordings instead of in order of arrival. `--queues` still names
  priorities and includes their recordings.
- **deploy**: when upgrading, rebuild the images and upgrade the gateway and workers together. Recordings already
  queued can delay documents until they have been taken. Before going back to an older release, let the recording
  queues empty.
- **ingest**: the length of every audio and video upload is now read and kept, also where no length limit applies.

### Removed

- **docker**: the unused PostgreSQL service. Nothing in the application connects to a database. An existing
  `postgres-data` volume is left alone; remove it with `docker volume rm` if you do not need it.
- ci(security): remove `codeql.yml` and `dependency-review.yml`; GitHub now
  bills Advanced Security (Code Security), so CodeQL code scanning, the
  dependency-review action, and SARIF ingestion into the Security tab no
  longer function. `security-analysis.yml` still passes `run-codeql: true`
  and `run-dependency-review: true` to the shared org reusable workflow;
  removing those inputs is a coordinated follow-up so the shared workflow's
  `true` defaults do not silently re-enable a job that cannot succeed.
- **release**: the `release-sign` workflow, which never ran. Release files are already signed with Sigstore by the
  release job.
- **deps**: the unused `sqlalchemy` and `alembic` dependencies of the `api` extra.
- **core**: the unused Redis cache module `rag_processor.core.cache`.
- **config**: variables in `.env.example` that nothing reads, and the empty `security_tests` nox session.

### Removed (BREAKING)

- **Python 3.10 support dropped** (2026-05-24): codebase now uses `StrEnum`
  (introduced in Python 3.11) in `src/rag_processor/models/batch.py`,
  `src/rag_processor/models/job.py`, and `src/rag_processor/websocket/events.py`.
  `requires-python` in `pyproject.toml` raised from `>=3.10,<3.15` to
  `>=3.11,<3.15`. CI Python Compatibility Matrix updated to test 3.11/3.12/3.13.
  See `docs/PYTHON_COMPATIBILITY.md` for migration notes.

### Fixed

- **WebSocket `ConnectionManager` concurrency (C3)**: `broadcast` now iterates a
  snapshot of the connection set, so a concurrent connect/disconnect during an
  awaited send can no longer raise "Set changed size during iteration". The
  manager uses a plain `dict` with non-resurrecting cleanup (`.get`/`.pop`) in
  `broadcast` and `disconnect`, so a batch emptied/removed by a concurrent
  disconnect is not silently recreated as an empty set (key leak).
- **Event bridge listener resilience**: the Redis pub/sub `EventBridge` no longer
  dies silently on an unexpected message. `_relay` drops valid-but-non-object
  JSON payloads instead of raising `AttributeError`; the listener wraps each
  relay in a resilience boundary so one bad event (or a client disconnect during
  broadcast) is logged and skipped rather than killing the task; `_cleanup` uses
  separate suppress blocks so the connection handle is always closed (no leak per
  reconnect); and the listener task carries a done-callback that records an
  unexpected exit and clears `running` so it stops reporting a false healthy
  state. The reconnect backoff now resets only on a cleanly relayed event, not on
  a bare subscription acknowledgement.
- **`broadcast` tolerates abrupt client disconnects**: `ConnectionManager.broadcast`
  now also catches `WebSocketDisconnect` (which subclasses only `Exception`), so a
  client dropping mid-broadcast prunes that client instead of aborting delivery to
  the remaining clients and propagating to the caller.
- **Rate-limit tracking-table bound (H6 hardening)**: `max_tracked_ips` is now
  enforced on insert in `RateLimitMiddleware.dispatch`, not only during the
  time-gated periodic cleanup. This keeps the cap effective under a flood of
  distinct client IPs once `rate_limit_trust_proxy` is enabled. Non-IP values in
  the trusted proxy header are rejected (fall back to the peer address) so they
  cannot be injected as tracking keys.
- **CI unblock (RUF100)**: removed `# noqa: ASYNC240` from
  `src/rag_processor/api/ingest.py:404`; ASYNC240 is a preview-only ruff rule
  and the noqa was flagged as unused. Inline comment retained as rationale for
  future re-introduction once preview mode is enabled.
- **CLAUDE.md cross-references**: corrected 6 broken paths from
  `~/.claude/.claude/rules/` (typo) to `~/.claude/rules/`.

### Added

#### CI/CD

- **Qlty PR gate and weekly health scan**: `qlty.yml` now runs the
  `python-qlty-gate` reusable workflow on every pull request to `main` in diff
  mode (`fail-level: medium`) to block merges that introduce medium or higher
  severity issues, and runs a Monday 07:00 UTC full-codebase health scan that is
  informational only (`no-fail: true`). The reusable workflow is pinned to a
  `main`-reachable commit in `ByronWilliamsCPA/.github` (from `.github#188`).

#### WebSocket & Rate Limiting (Tier 2)

- **Proxy-aware rate limiting (H6)**: `RateLimitMiddleware` can resolve the
  client IP from a configured header via the new default-off
  `rate_limit_trust_proxy` and `rate_limit_client_ip_header`
  (default `CF-Connecting-IP`) settings. Default-off is deliberate: the header
  is only trusted behind a proxy that overwrites it, otherwise clients could
  spoof it to evade per-IP limits. Behind Cloudflare this makes per-IP limiting
  effective again instead of keying every request on the proxy IP.

#### Ingestion Pipeline & Architecture Review

- **Background ingestion pipeline** wired end-to-end: uploaded batches/jobs are
  persisted to Redis and enqueued to RQ, gated behind the new default-off
  `RAG_PROCESSOR_ENQUEUE_ENABLED` setting so deployments without an RQ worker
  keep accepting uploads. Enqueue is all-or-nothing (partial failures roll back
  Redis state and cancel enqueued jobs); the worker records failures
  best-effort and skips jobs whose parent batch has disappeared.
- **Unified synchronous Redis client** (`core/redis.py`) with shared, lazily
  built (thread-safe) connection pools and graceful shutdown, replacing
  per-module client construction. Async handlers use non-blocking
  `get_batch_status_async` / `get_job_status_async` wrappers.
- **Consolidated Cloudflare JWT validation**: HTTP-middleware and WebSocket
  paths share one JWKS loader (with single-flight refresh lock) and decode
  helper, so both enforce the same RS256 + audience + issuer checks and clock-skew leeway.
- **Domain exception hierarchy wired into FastAPI** via an exception handler
  mapping `ProjectBaseError` subclasses to HTTP responses.
- **Real-time event delivery to WebSocket clients** via a new
  `EventBridge` (`websocket/bridge.py`) that subscribes to the Redis
  `batch:*:events` pub/sub channels and relays each event to the locally
  connected clients. Started and stopped in the application lifespan; degrades
  gracefully when Redis is unavailable and reconnects with bounded exponential
  backoff after transient outages. Previously, worker events were published to
  Redis but never reached browsers (clients saw only the initial snapshot and
  `last_event_id` replay).
- **Application factory** (`create_app()` in `main.py`) is now the single source
  of truth for middleware ordering and CORS, replacing the import-time global
  app construction. The `FileRouter` is injected via `Depends(get_file_router)`
  (`api/dependencies.py`) instead of a module-level singleton, giving tests an
  override seam.

### Fixed (Architecture Review follow-up)

- **Duplicate CORS middleware removed**: `add_security_middleware` no longer
  registers a second, conflicting `CORSMiddleware` (empty origins,
  `allow_headers=["*"]`) on top of the application's own. It now configures CORS
  only when the caller explicitly supplies `allowed_origins`; `create_app` owns
  CORS for the gateway.
- **Docker Compose Redis wiring**: the `app` and `worker` services only received
  `REDIS_URL`/`LOG_LEVEL`, but application code reads the `RAG_PROCESSOR_`-prefixed
  settings, so both silently fell back to `redis_host=localhost` and never
  reached the `redis` service. Added `RAG_PROCESSOR_REDIS_*` (plus log/enqueue)
  variables to both services and switched the worker to the `rq worker` console
  script.

#### Phase 0: Foundation Infrastructure

- **FastAPI Gateway**: Main application entry point (`src/rag_processor/main.py`)
  - Health check endpoints (`/health/live`, `/health/ready`, `/health/startup`)
  - CORS middleware for frontend integration
  - Correlation ID middleware for distributed tracing
  - Security headers middleware (OWASP compliance)
- **Docker Compose Services**:
  - Redis with AOF persistence for job queue and caching
  - RQ worker for background job processing (high/default/low queues)
  - Cloudflared tunnel for secure ingress
  - PostgreSQL database
  - React frontend with hot reload
- **File Storage Infrastructure**:
  - Upload and result data volumes
  - `/data/uploads` and `/data/results` directories in container
- **RAG Pipeline Dependencies**:
  - RQ (Redis Queue) for job management
  - httpx for async HTTP client
  - python-magic for file type detection
  - pdfplumber for PDF text extraction

#### CI/CD Improvements

- **OpenAPI Schema Export** (`scripts/export_openapi.py`): offline schema
  generation via `app.openapi()` without a live server; post-processes the
  schema to add the Cloudflare Access JWT security scheme and per-operation
  `security` blocks so generated clients reflect the authentication contract
- **Postman Collection** (`docs/api/postman-collection.json`): API contract
  tests covering health probes, user, ingest, and batch endpoints with
  request/response assertions
- **Newman CI Workflow** (`.github/workflows/postman-api-tests.yml`): runs
  the Postman collection against a locally-spawned FastAPI instance with a
  Redis service on every push and pull request to `main`

- **Fuzzing Infrastructure**: Added ClusterFuzzLite integration with Atheris
  - `fuzz_file_classifier.py` - Tests PDF classification with malformed input
  - `fuzz_file_detector.py` - Tests MIME type detection
  - `fuzz_jwt_validation.py` - Tests JWT header parsing
- **Workflow Fixes**: Resolved permission and concurrency issues in reusable workflows
  - Fixed CI concurrency deadlock with org workflow
  - Fixed SBOM permission requirements for artifact metadata
  - Fixed Security Analysis permissions for CodeQL

#### Phase 1: Test Coverage and CI Completeness

- **Playwright E2E CI job**: Added `playwright-e2e` job to `.github/workflows/ci.yml`
  - Runs `frontend/e2e/auth.spec.ts` authentication flow tests on every PR and push to `main`
  - Uploads Playwright HTML report as a CI artifact (7-day retention)
  - `ci-gate` now requires both `ci` and `playwright-e2e` to pass before merge
- **Unit test coverage**: Three new unit test modules to close Phase 1 coverage gaps
  - `tests/unit/test_time_utils.py`: full coverage for `rag_processor.utils.time_utils`
  - `tests/unit/test_middleware_security.py`: security headers, rate limiting, SSRF prevention
  - `tests/unit/test_auth_cloudflare.py`: Cloudflare JWT verification and JWKS cache behavior
- **Vitest/Playwright conflict resolved**: `frontend/vitest.config.ts` now has an explicit
  `include` pattern restricting Vitest to `src/` so it no longer collects Playwright E2E specs

### Fixed

- **Test infrastructure gaps** (`fix/phase-1-completion`):
  - Added `anyio[trio]` as an explicit dev dependency so `@pytest.mark.anyio`
    tests in `test_auth_cloudflare.py` are not silently skipped if the
    transitive dependency is dropped
  - Narrowed `SecurityConfig.test_frozen` assertion from
    `(AttributeError, TypeError)` to `dataclasses.FrozenInstanceError` for a
    precise contract check; added `test_frozen_raises_on_bool_mutation` case
  - Updated skipped WebSocket test reason to reference issue #44
  - Applied `ruff format` to `test_middleware_security.py` (missed before commit)
  - Resolved rebase conflicts with `main` across `test_time_utils.py`,
    `test_middleware_security.py`, `test_auth_cloudflare.py`, and `ci.yml`

### Changed

- Updated `.env.example` with Redis, Cloudflare, and pipeline configuration
- Enhanced Dockerfile with `/data` directory creation for file storage
- Fixed `MutableHeaders.pop()` bug in security middleware
- **TruffleHog pre-commit hook** (`.pre-commit-config.yaml`): scoped to staged
  files via `trufflehog filesystem` instead of `trufflehog git --since-commit HEAD`,
  which was producing false positives from fetched remote branches in the local
  object store. Hook entry now uses an explicit `if/then/else` so that
  TruffleHog's `--fail` exit code propagates correctly; the previous
  `(command -v ... && trufflehog ...) || echo "not installed"` parse silently
  swallowed real secret detections. Resolves observation #4 from the skill
  observation log; part of the fleet-wide TruffleHog rollout.

### Added (Testing)

- Integration tests for gateway health endpoints
- Integration tests for CORS headers and correlation IDs
- Integration tests for OpenAPI documentation endpoints
- Unit tests for Redis operations using fakeredis
- Unit tests for RQ-style queue patterns

### Documentation

- Added "Local Development with Docker" section to README
- Docker Compose quick start guide
- Service verification instructions
- Troubleshooting guide

## [0.1.0] - TBD

### Added

- Initial project structure with Poetry package management
- Pydantic v2 JSON schema validation
- Structured logging with structlog and rich console output
- Pre-commit hooks (Ruff format, Ruff lint, BasedPyright, Bandit, Safety)
- Comprehensive test suite with pytest
- GitHub Actions CI/CD pipeline with quality gates
- CLI tool foundation
- License

### Documentation

- README with project overview and quick start
- CONTRIBUTING guidelines with development workflow
- References to ByronWilliamsCPA org-level Security Policy
- References to ByronWilliamsCPA org-level Code of Conduct

### Infrastructure

- Poetry dependency management with lock file
- pytest test framework with coverage reporting
- GitHub issue tracking and templates
- Automated dependency security scanning (Safety, Bandit)
- Code quality enforcement (Ruff, BasedPyright)
- CI/CD pipeline with multiple quality gates

### Security

- **docker**: moved to the 2026-12-19 `python:3.12-slim` build and applied Debian updates, which clears every
  HIGH or CRITICAL image finding that has a fix. `.trivyignore` became `.trivyignore.yaml` with expiry dates, and five
  suppressions for fixed findings were dropped.
- Bandit security linting
- Safety dependency vulnerability scanning
- Pre-commit hooks for security validation

[Unreleased]: https://github.com/ByronWilliamsCPA/rag_processor/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/ByronWilliamsCPA/rag_processor/releases/tag/v0.1.0
