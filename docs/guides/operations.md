---
title: "Operations"
schema_type: common
status: published
owner: core-maintainer
purpose: "Run, back up, restore and monitor the RAG Processor stack."
tags:
  - guide
  - configuration
---

How to keep the Docker Compose stack running. Commands are run from the repository root. They were run on the
development stack (`docker-compose.yml`) with stand-ins for Prepare-Doc and Prepare-Audio. With the production
override, add `-f docker-compose.yml -f docker-compose.prod.yml` to every `docker compose` command.

Not tried: a reboot of the host, the production override under load, and the Cloudflare tunnel.

## Workers

| Service | Takes | Default number | Change with |
|---------|-------|----------------|-------------|
| `worker` | documents and recordings of every priority | 2 | `WORKER_REPLICAS` |
| `worker-priority` | high priority only, documents and recordings | 1 | `PRIORITY_WORKER_REPLICAS` |
| `worker-documents` | documents of every priority, never recordings | 1 | `DOCUMENT_WORKER_REPLICAS` |

```bash
WORKER_REPLICAS=3 docker compose up -d
```

That number lasts until the next `up` without it, which goes back to the default. Put `WORKER_REPLICAS=3` in `.env`
to keep it.

A worker handles one job at a time and stays busy while it waits for a transcription, which can take two hours. So
that recordings cannot hold up documents, they wait in queues of their own (`recordings-high`, `recordings-default`
and `recordings-low`, beside `high`, `default` and `low` for documents), and `worker-documents` takes nothing from
them. So as long as that worker runs, documents keep being processed however many recordings are waiting or running.
They can still wait for each other: while both general workers transcribe, normal and low priority documents are
handled by `worker-documents` alone, one at a time. Raise `DOCUMENT_WORKER_REPLICAS` for more of them at once. With
`DOCUMENT_WORKER_REPLICAS=0`, two long recordings occupy both general workers again.

To process more recordings at once, raise `WORKER_REPLICAS`. Prepare-Audio is sent at most as many at once as there
are workers that take recordings.

Workers take jobs by priority, so a high priority recording goes before a normal document. Within one priority a
document goes before a recording, also one that has waited longer; they are not taken in order of arrival. A recording
therefore waits while documents of its priority or higher are waiting for the same worker, and a steady stream of
documents that keeps every worker busy holds recordings back. `RagProcessorQueueBacklog` says so for their queue.

An idle or waiting worker used 55 to 90 MB of memory; the production override limits each to 512 MB and one CPU. With
the default four workers, those limits add up to 2 GB.

The gateway, not the workers, fails lost jobs on a timer and deletes expired files, so the number of workers does not
change either. A cleanup run while two workers held jobs left those jobs' files alone.

Without Compose, `python -m rag_processor.queue.worker` starts a worker that takes everything. `--queues` names the
priorities it serves (`high`, `default`, `low`), recordings included, and `--no-recordings` makes it leave recordings
alone. To keep documents moving, run at least two workers, one of them with `--no-recordings`.

### Upgrading from a release without `worker-documents`

- Take the new Compose files, or add a service of your own that runs `python -m rag_processor.queue.worker
  --no-recordings`. A deployment without it still processes recordings, which can still hold up documents.
- Rebuild the images: use `docker compose up -d --build`. A plain `up` keeps an image that Compose already has. With
  the production override, `worker-documents` then runs the old release, which does not know `--no-recordings`: it
  exits and is restarted over and over, and no alert fires for a worker that never started.
- Upgrade the gateway and the workers together. A new gateway puts recordings where old workers do not look. They wait
  until new workers run, and `RagProcessorQueueHasNoWorker` fires for the `recordings-*` queues meanwhile.
- Jobs that are already queued stay where they are and are processed. Recordings among them are in `high`, `default`
  or `low`, so `worker-documents` takes them too, and documents queued behind them wait as before until those
  recordings have been taken. To avoid that, upgrade while no recording is waiting.
- Before going back to an older release, wait until no recording is queued or running. An older release does not look
  in the `recordings-*` queues. A recording left there is not processed: a release that checks for jobs no worker
  claimed marks it failed (`not_started`) after some minutes, and it can be retried; an earlier one leaves it queued.
  This shows how many are queued:

  ```bash
  docker compose exec app python -c \
    'from rag_processor.queue.client import get_queue_client as c; print(c().get_queue_lengths())'
  ```

  Then use `docker compose up -d --build --remove-orphans`, so that the older release is built and `worker-documents`
  is removed. If recordings are left behind, run a worker of the newer release until the queues are empty.

### Noticing a worker that stops

No number of workers is configured for monitoring. Each worker signs on to a roll in Redis with every heartbeat and
signs off when it is told to stop: `docker compose stop`, `down`, `restart`, scaling down and replacing containers for
a new image all do that, also for a worker that is in the middle of a job. A worker that crashes, is killed or hangs
does not sign off. After 90 seconds of silence it counts as lost, however many others are running.

```bash
docker compose exec app python -m rag_processor.queue.roster                 # the workers, and which are lost
docker compose exec app python -m rag_processor.queue.roster --forget-lost   # drop those that will not come back
```

A lost worker stays on the roll, and the alert stays on, until a worker starts again in the same container or you use
`--forget-lost`. Outside a container, a new worker for the same queues on the same host takes a lost one's place, also
if you meant it as an extra one. Workers are told apart by host name (in a container, its ID) and process ID, so do not
give a scaled worker service a fixed `hostname:`.

A worker can only sign off while it can reach Redis. One that is stopped while Redis is down counts as lost, unless
Redis is back before the worker is killed.

The Compose file runs the workers under an init (`init: true`). Without one, a worker that is told to stop while it is
still starting ignores it, signs on, and is killed at the end of the grace period. Elsewhere, use `docker run --init`
or the like.

Not noticed this way:

- A worker that crashes and is started again straight away, over and over. Look at its restart count.
- A worker that never started, so never signed on, for example a new replica that fails at startup.

## Time estimates

`GET /api/v1/batch/{batch_id}` gives an unfinished batch a `time_remaining` range in seconds, which the status page
shows. It is null when it cannot be said honestly. The code is `src/rag_processor/queue/estimate.py`.

It is based on:

- **Run times of documents.** Workers note how long each successful run took, by pipeline, file type and size band
  (`eta:runs:*` in Redis; a band covers a doubling of size; the latest 20 of each, for up to 7 days). A file is
  compared with runs of files from half to twice its size, and at least 5 are needed. The range is their 10th to 90th
  percentile.
- **Run times of recordings**, never by size. The gateway reads a recording's length from its headers at upload and
  keeps it on the job record. Workers note it with the run time (`eta:audio:*`; the latest 10 of each doubling of
  length from 30 seconds up, for up to 7 days). See [Recordings](#recordings).
- **The queues.** The first 200 entries of each queue.
- **The workers.** Those heard from in the last 90 seconds, with the queues each takes from and the job it is on. An
  idle worker takes a waiting job at once, so one that leaves jobs waiting and has been silent for 5 seconds is taken
  to be gone or stuck, and is not counted.

The queues are played forward from there: each worker takes the next job of its first queue that has one. This
assumes first-in, first-out queues, one job at a time per worker, workers that prefer their queues in the order they
list them (RQ's default worker does), and that nothing further is uploaded. Which jobs go to which queue, and how many
workers serve each, is read from Redis, so it holds for other queue layouts. A new queue must be added to
`QueueClient`, or batches in it get no estimate.

There is no estimate if any job between the batch and its end lacks a duration: fewer than 5 comparable runs (for a
recording, runs of its file type); runs whose long ones take over twice as long as the short ones (and more than
2 seconds longer); a recording of unknown length, or far from the lengths that ran lately (below); a pipeline whose
last run failed for a reason other than the file, until one succeeds (`eta:failing:*`); a running job over its usual
time; a file of the batch that no queue holds and no live worker is on; a queue ahead of the batch with 200 entries or
more; or more than 200 unfinished files in the batch. One such job on a worker that also serves the batch's queue is
enough, even if other workers are free. A worker that takes from no queue with files of the batch is not waited for.

### Recordings

A run is taken to be a fixed part (sending, waiting for the service, asking for the result) plus a time per second of
audio, neither negative. Both come from a line fitted through the recent runs of the file type, which needs two runs of
recordings at least twice as long, and a minute longer, than two others. The range is how far the runs of recordings
half to twice as long (or, if fewer than 5, the 5 nearest in length) stray from the line, from the 10th to the 90th
percentile. The line is trusted between the second shortest and the second longest recording that ran.
For a shorter or longer one, the time may grow in proportion to the length or not at all, so beyond about half or twice
those lengths there is no estimate, unless both ends of the range are within 2 seconds of each other. Until the lengths
differ enough for a line, a recording is compared only with runs of recordings from half to twice as long, and needs
5 of them.

A recording has no known length, and so no estimate, if its headers do not give it (a WebM saved straight from a
browser recorder, a FLAC without a sample count), if they give only a floor under it (an MP3 whose bit rate varies and
that states no frame count, or whose header does not fit its size; a fragmented MP4; an MP4 whose media header and
sample table disagree; a compressed WAV whose sample count and data disagree), or if it was uploaded before lengths
were kept. Such a job also holds up the estimates of batches queued behind it.

The run times say nothing about the load on a service. If it slows down, estimates lag until new runs are recorded.

What grows with a file's size rather than its length is not seen: sending a large file to the service, or taking the
sound out of a video. Each file type has its own history, which limits the effect. A document's size is all that is
known of its content, so one that takes far longer than others of its size is under-estimated until it has run past
the upper end of its usual time. The estimate is withdrawn once a job has run 5 seconds past it.

## Restarts and failures

| What happens | Effect | What to do |
|--------------|--------|------------|
| `docker compose restart app` | Running jobs carry on | Nothing |
| Redis restarts, or is briefly away (tried with 45 seconds) | Workers retry for about 90 seconds and running jobs finish. Uploads get `503` | Nothing |
| Redis is away for longer (tried with 160 seconds) | Workers can exit; Docker starts them again. A job that was running fails with `worker_lost` about two minutes after Redis returns. Queued jobs are kept | Retry the failed jobs |
| A worker container crashes or is killed | Its job fails with `worker_lost` after about three minutes, once an idle worker on that queue (usually the replacement) finds it | Retry the job |
| A worker stops and does not come back (`docker kill`, a hang, a host that is gone), while others run | The others carry on. `RagProcessorWorkerLost` fires six to seven minutes later | See [Noticing a worker that stops](#noticing-a-worker-that-stops) |
| The process running one job is killed, for example for lack of memory | The job fails with `worker_lost` at once | Retry, or give the worker more memory |
| A worker stops between taking a job and starting it | Fails with `not_started` in about 7 minutes; see below | Retry |
| The gateway stops during an upload or a retry | All its jobs are queued, or nothing changes | Try again |
| `docker compose stop` or `down`, later `up -d` | Queued jobs are kept and run. A running job gets 60 seconds to finish; else it fails with `worker_lost` about three minutes after the stack is back | Retry the failed jobs |

`not_started` comes later for a worker of a single queue (one priority in `--queues`, with `--no-recordings`), if no
worker of that queue is free to tidy up after it.

Retry a failed job with the button on the status page, or `POST /api/v1/batch/job/{job_id}/retry`. The file is sent to
the service again, so whatever one run of the service costs is spent again.

As a last resort the gateway fails any job that has not reported back within its time limit plus two minutes (just over
two hours for a transcription).

Keep the clocks of all machines that run workers in step (NTP). A worker whose clock is a few minutes ahead of another's
can take that one's running job for abandoned, which then fails with `worker_lost`.

Never run `docker compose down -v` on data you want to keep: `-v` deletes the volumes.

## Backup and restore

The data is in three volumes: Redis (jobs, batches, the queue), uploads and results. Back up all three together, with
the stack stopped. The archives hold users' documents and e-mail addresses: keep them outside the checkout (so they
are never committed or copied into an image) and protect them.

### Back up

```bash
BACKUP="$HOME/rag-processor-backup"
mkdir -p -m 700 "$BACKUP"
docker compose stop
docker compose run --rm --no-deps -T --user root -v "$BACKUP:/backup" --entrypoint tar redis \
  -czf /backup/redis-data.tgz -C /data .
docker compose run --rm --no-deps -T --user root -v "$BACKUP:/backup" --entrypoint tar app \
  -czf /backup/files.tgz -C /data uploads results
docker compose up -d
```

A job that is running when you stop is treated as in [Restarts and failures](#restarts-and-failures).

### Restore

This replaces what the volumes hold now. It also works with empty volumes, which Compose creates.

```bash
BACKUP="$HOME/rag-processor-backup"
docker compose down
docker compose run --rm --no-deps -T --user root -v "$BACKUP:/backup:ro" --entrypoint sh redis \
  -c 'find /data -mindepth 1 -delete && tar -xzf /backup/redis-data.tgz -C /data'
docker compose run --rm --no-deps -T --user root -v "$BACKUP:/backup:ro" --entrypoint sh app \
  -c 'find /data/uploads /data/results -mindepth 1 -delete && tar -xzf /backup/files.tgz -C /data'
docker compose up -d
```

Batches made after the backup are gone. Jobs that were queued at backup time run. Jobs that were running then fail
with `worker_lost` about three minutes after the start. The job counters go back to the backup's values too.
Prometheus reads a counter that went down as one that started again from zero, so the job alerts can fire once after a
restore.

Restore the whole Redis directory, as above, not single files from it, into the release the backup was made with or a
newer one. An older release does not look in the `recordings-*` queues.

## Monitoring

### The metrics endpoint

The gateway serves Prometheus metrics at `http://app:8000/metrics` inside the stack's network.

It is not reachable through the public side. The development stack publishes the gateway on `127.0.0.1` only and the
production override publishes no port. The frontend's nginx forwards only `/api/`, `/health` and `/ws/`, so
`/metrics` there shows the web page. A request that carries the headers of a proxy or of the Cloudflare tunnel
(`X-Forwarded-For`, `CF-Connecting-IP` and similar) gets `404`. The endpoint takes no sign-in, so do not publish the
gateway's port to a network, and do not point the tunnel at the gateway itself. `RAG_PROCESSOR_METRICS_ENABLED=false` turns it off.

| Metric | Labels | Meaning |
|--------|--------|---------|
| `rag_processor_http_request_duration_seconds` | `method`, `route`, `status` | Histogram of response times; `_count` is the number of requests |
| `rag_processor_queue_depth` | `queue` | Jobs waiting |
| `rag_processor_queue_oldest_job_age_seconds` | `queue` | Wait of the job at the front, 0 if none |
| `rag_processor_jobs_processing` | | Jobs started and not yet reported |
| `rag_processor_jobs_finished_total` | `outcome`, `error_code` | Finished jobs since Redis was set up; a retried job counts each time |
| `rag_processor_workers` | `state` | Workers heard from in the last 90 seconds |
| `rag_processor_queue_workers` | `queue` | Of those, the ones serving each queue |
| `rag_processor_workers_lost` | `queues` | Workers that went silent without being told to stop, by the queues they served |
| `rag_processor_redis_up` | | 1 if the gateway could read Redis |
| `rag_processor_redis_memory_used_bytes` | | Memory Redis has in use |
| `rag_processor_redis_memory_limit_bytes` | | Its `maxmemory`; absent if it has none |
| `rag_processor_disk_size_bytes` | `directory` | Used plus writable space on the disk of `uploads` or `results` |
| `rag_processor_disk_free_bytes` | `directory` | Space the service can still write on that disk |
| `rag_processor_build_info` | `version` | The running release |

The `queue` label is `high`, `default` or `low` for documents, and `recordings-high`, `recordings-default` or
`recordings-low` for recordings. `queues` lists the queues of one kind of worker, such as `high,default,low` for
`worker-documents`.

Labels are route templates and fixed words: no IDs, file names or addresses. A scrape reads a fixed number of Redis
keys plus a few per worker and scans nothing.

HTTP figures belong to one gateway replica, so add them across replicas (`sum`). Queue, job and worker figures come
from Redis and are the same on every replica, so use `max`. They are absent when `RAG_PROCESSOR_ENQUEUE_ENABLED` is
off.

The disk figures are measured by the gateway at each scrape and do not need Redis. Free divided by size is what `df`
shows as not used, so blocks reserved for the system count as neither. With the Compose volumes, both directories are
usually on the same disk as Redis's data and Docker's images, so both report the same numbers. A directory the gateway
cannot read is left out, and a warning in its log names it. Inodes are not measured.

### Prometheus and Grafana

`monitoring/` holds an example scrape configuration, alert rules and a dashboard. Find the stack's network and start
Prometheus on it:

```bash
docker network ls --filter name=rag_processor-network --format '{{.Name}}'
docker run -d --name rag-prometheus --network <that name> -p 127.0.0.1:9090:9090 \
  -v "$PWD/monitoring/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
  -v "$PWD/monitoring/alerts.yml:/etc/prometheus/alerts.yml:ro" \
  prom/prometheus
```

For the dashboard, start Grafana on the same network, add Prometheus (`http://rag-prometheus:9090`) as a data source,
and import `monitoring/grafana/rag-processor-dashboard.json`:

```bash
docker run -d --name rag-grafana --network <that name> -p 127.0.0.1:3001:3000 \
  -e GF_SECURITY_ADMIN_PASSWORD=<password> grafana/grafana
until curl -sf -o /dev/null http://127.0.0.1:3001/api/health; do sleep 2; done  # Grafana takes a while to start
python3 -c 'import json; print(json.dumps({"dashboard": json.load(open("monitoring/grafana/rag-processor-dashboard.json")), "overwrite": True}))' \
  | curl -u admin:<password> -H 'Content-Type: application/json' -d @- http://127.0.0.1:3001/api/dashboards/db
```

The example rules only raise alerts inside Prometheus. To be told about them, add an Alertmanager.

### Alerts

| Alert | Means | Check |
|-------|-------|-------|
| `RagProcessorGatewayDown` | No gateway has answered a scrape for 2 minutes | `docker compose ps`, `docker compose logs app` |
| `RagProcessorDiskNearlyFull` | Under 10% of the disk for uploads or results has been free for 5 minutes | See [Disk space](#disk-space) |
| `RagProcessorRedisUnreadable` | The gateway has not been able to read Redis for 2 minutes. Uploads fail | `docker compose logs redis`; disk space |
| `RagProcessorRedisMemoryHigh` | Redis has used over 80% of its memory limit for 10 minutes | See [Redis memory](#redis-memory) |
| `RagProcessorQueueHasNoWorker` | No running worker has served a queue for 5 minutes. For the `recordings-*` queues alone: no worker that takes recordings runs | `docker compose ps`, `docker compose logs worker worker-priority worker-documents` |
| `RagProcessorWorkerLost` | A worker has been lost for 5 minutes. `queues="high,recordings-high"` is the priority worker, `"high,default,low"` the documents worker | `docker compose ps -a`; the command under [Noticing a worker that stops](#noticing-a-worker-that-stops) |
| `RagProcessorQueueBacklog` | A job has waited more than 15 minutes | For a `recordings-*` queue: more recordings than the workers take; raise `WORKER_REPLICAS`. Else: raise `DOCUMENT_WORKER_REPLICAS` |
| `RagProcessorJobFailureRate` | Over a quarter of the jobs of the last 30 minutes failed (at least 4 jobs) | "Failures by reason" on the dashboard; the downstream services |
| `RagProcessorJobLostWorker` | A job failed with `worker_lost` or `not_started` | Worker restarts and memory: `docker compose ps`, `docker inspect` for `OOMKilled` |
| `RagProcessorPipelineNotConfigured` | A job needed a service that is not set up | `PREPARE_DOC_URL`, `PREPARE_AUDIO_URL` and the keys; see [Downstream services](configuration.md#downstream-services) |
| `RagProcessorHttpErrors` | Over 5% of requests got a server error for 10 minutes | `docker compose logs app`, and the error reports |

### Redis memory

Redis keeps the batches, jobs and events of the last `RAG_PROCESSOR_JOB_RETENTION_DAYS` days (7). Each file takes
about 3 KB when uploads hold many files and 6 KB when they hold one, and more with long file names or retries. At 1,000
files an hour around the clock, seven days take 0.5 to 1 GB; the default limit is 2 GB. With
`RAG_PROCESSOR_FILE_RETENTION_DAYS` set, add about 0.2 KB a file for as long as files are kept.

When the limit is reached, Redis refuses writes and drops nothing. Uploads get `503`, and workers stop with an error
and are restarted, so queued jobs do not move. Jobs that were running then fail with `worker_lost` a few minutes after
there is room again: retry them. Reading still works, so the gateway stays ready and `rag_processor_redis_up` stays 1:
watch `RagProcessorRedisMemoryHigh` instead.

To make room, raise `REDIS_MAXMEMORY` in `.env` and run `docker compose up -d redis`; the data is kept. The host needs
that much memory free, and more while Redis rewrites its append-only file. Lowering
`RAG_PROCESSOR_JOB_RETENTION_DAYS` does not free anything at once: batches already stored keep the time they were
given. A user's list of batches takes the new time at their next upload.

### Disk space

When the disk is full, uploads and jobs fail, and Redis can stop accepting writes. See what takes the space:

```bash
docker compose exec app df -h /data/uploads /data/results
docker compose exec app du -sh /data/uploads /data/results
docker system df
```

Uploads and results are kept forever unless `RAG_PROCESSOR_FILE_RETENTION_DAYS` is set
([Queue and Redis](configuration.md#queue-and-redis)). Old images and build cache go with `docker image prune` and
`docker builder prune`. Do not use `docker volume prune` or `docker system prune --volumes`: the data is in volumes.

The threshold is in `monitoring/alerts.yml`. To test a change to the rules:

```bash
docker run --rm --entrypoint promtool -v "$PWD/monitoring:/m:ro" -w /m prom/prometheus test rules alerts.test.yml
```

## Error reports

With `SENTRY_DSN` set, the gateway and the workers report errors; see
[Error reporting](configuration.md#error-reporting). Each report is tagged `component: api` or `component: worker`.

- A job that fails for an unexpected reason is one report with its traceback.
- A downstream service that rejects or cannot take a file is a job failure with an error code, not an error report.
  Watch the failure metrics for these.
- A killed job process and an abandoned job are one report each.
- A worker that stops without being told to is one report from the gateway, once it has been silent for about seven
  minutes. Its queues are in the report; the gateway's log line also names the host. This needs no Alertmanager. One
  that is back sooner is not reported: look at its container's restart count and logs.
- With authentication off (development), the gateway logs a warning at the highest level on every request, and each
  one is sent as a report.
