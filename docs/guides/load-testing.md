---
title: "Load Testing"
schema_type: common
status: published
owner: core-maintainer
purpose: "How to run the load test of the upload gateway, what it simulates, and how to read its report."
tags:
  - guide
  - testing
  - quality
---

`scripts/load_test.py` checks the targets in
[tech spec section 7](../planning/tech-spec.md). It starts a real Redis, one gateway, RQ workers and stand-ins for
Prepare-Doc and Prepare-Audio on your machine, has simulated users upload files and follow them, and prints a table with
one row per target.

## Run it

It needs Linux, `redis-server` on the path, and the development dependencies. Use the Python version of the production
image (3.12). Nothing leaves the machine.

The full run is 100 users and 1,000 files:

```bash
uv run --python 3.12 --all-extras python scripts/load_test.py --report load-test-result.md
```

Run it on an idle machine with at least 4 CPUs and 3 GB of free disk (the uploads are about 1.5 GB and are deleted
afterwards). With the default processing time and workers it takes about 20 minutes, almost all of it waiting for
the workers to empty the queue.

A run of about a minute shows that everything works. Its figures say little about the targets, and no row of it
reads plain "met":

```bash
uv run --python 3.12 --all-extras python scripts/load_test.py --users 10 --files 60 \
  --processing-seconds 0.5 --ramp-up 5
```

The services listen on free ports between 18800 and 18899. Ctrl-C, `kill` or closing the terminal stops everything the
script started. `kill -9` cannot be caught and leaves Redis, the gateway and the workers running.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `--users`, `--files` | 100, 1000 | Users, and files in total |
| `--workers` | 2 | RQ workers for all queues, one job at a time each, as `docker-compose.yml` runs |
| `--document-workers` | 1 | RQ workers that take no recordings, as `worker-documents` there. The worker for high priority only is left out: every upload of this test has normal priority |
| `--processing-seconds` | 2.0 | How long a stand-in takes for each file |
| `--ws-listeners` | all users | Users whose pages get a WebSocket; the others poll |
| `--large-share` | 0.1 | Share of the files that are 10 MB |
| `--files-per-upload` | 5 | Most small files in one request |
| `--users-per-address` | 1 | Users behind one client address, as behind one office router |
| `--gateway-cpus` | 1 | CPUs for the gateway alone; 0 removes the limit |
| `--ramp-up`, `--think-seconds` | 30, 5 | How the users' arrivals and uploads are spread out |
| `--report` | none | Also write the report to this file |
| `--keep`, `--work-dir` | off | Keep uploads and logs; where to put them |

`--help` lists the rest. Logs are kept, and their place printed, whenever a run has errors.

### The processing time

Nobody has measured how long the real Prepare-Doc and Prepare-Audio take, so 2 s is a placeholder. It decides the
throughput: a worker handles one file at a time, so reaching 1,000 files an hour needs a file to occupy a worker for
less than 3.6 s times the number of workers. Once real times are known, pass them with `--processing-seconds` and set
`--workers` to what will be deployed. A recording takes at least 2 s whatever you pass, because the worker first asks
Prepare-Audio about it after 2 s.

## What is simulated

- **Users.** Each has its own signed Cloudflare Access token, which the gateway verifies as in production, and its own
  client address. The rate limit stays on with its real values (60 requests a minute and 10 a second for each address).
  The one setting added is that the gateway trusts `X-Forwarded-For` from loopback, as production trusts its proxy.
- **Files.** Born-digital PDFs of 100 KB, 1 MB and 10 MB, scanned PDFs of 10 MB, PNG images of 500 KB and WAV recordings
  of 1 MB and 10 MB. Office and text files are left out: no service accepts them yet, so those jobs always fail. A 10 MB
  file is always uploaded on its own.
- **The upload page.** It asks who the user is and what the upload limits are when it opens, and whether the service is
  ready every 30 s for as long as it is open. A request is given up after 10 s, an upload after 5 minutes.
- **The status panels.** Each batch has one. It asks for the status after the upload, then opens a WebSocket. It asks
  again 0.3 s after an event, and on a fixed interval: every 30 s while the socket is connected, and every 5 s while it
  is not or after a request failed. It stops when the batch has finished, or on HTTP 401, 403, 404 or 422.
- **Turns.** All panels of one user share them, as in the web UI (`frontend/src/lib/pacing.ts`). Every status request
  and every new socket waits for one: at most 45 in any 60 s and 5 in any second, up to 4 at once and then one every
  1.5 s. The first request of a panel does not wait to be spread out, only for the two limits. A request caused by an
  event takes turns with the polls and new sockets that are waiting, rather than queueing behind them, and those leave
  5 turns of each minute unused. Both leave 2 turns for what a user waits for. After a 429 on any request there is no
  turn for as long as `Retry-After` says, up to 5 minutes.
- **Where the simulation is simpler.** A user follows every batch to its end, as if all their uploads were parts of one;
  the web UI shows only the panels of the latest upload, so it has fewer of them to share its turns. A lost socket is
  not reconnected (it counts as an error). An upload refused with HTTP 429 is sent again after the wait the server asks
  for; a user would press Retry.

## Reading the report

A percentile is the smallest sample that covers that share of them, so "p95 1.8 s" means that at least 95% took 1.8 s
or less. With fewer than 20 samples the 95th percentile is the largest one.

| Row | What is measured | Keep in mind |
| --- | --- | --- |
| Upload of a 10 MB file | From sending the request to the answer, one file per request | A failed or rejected upload counts as over the target, and the wait after a 429 is included. Loopback: no network time |
| Status change to user's screen | From a job finishing to the status answer that shows it, for users with a socket | Includes the wait for the page's turn, which grows with the number of panels. The event's own arrival time is in the same cell |
| Users at the same time | Most users active at once, with failed requests and unfinished files | Needs `--users` of 100 or more |
| Files per hour | Completed files over the time from the first upload to the last job | Depends on `--processing-seconds` and `--workers`. With few files it reflects how fast they arrived |
| Gateway processor use | Gateway and its PDF checking processes, over the busiest 10 s, as a share of one CPU | The mean of the whole run is shown beside it |
| Gateway memory use | Peak memory of the same processes, with the pages they share counted about once | Sampled five times a second, so very short peaks can be missed |

The result column says:

| Result | Meaning |
| --- | --- |
| met | The figure is within the target, in a full run with nothing against it |
| met at reduced load | Within the target, but with fewer than 100 users or 1,000 files |
| not judged | Within the target, but the run has a **Caution** (see below) |
| NOT MET | The figure is outside the target. With "(see Caution)", the conditions of the run may be the cause |
| not tested, not measured | The run could not show it |

A **Caution** line under the heading says why a run's figures must not be used: it did not finish, not every file was
completed, the machine was more than 20% busy before it or used more than 85% of its CPUs during it, the load generator
ran more than 100 ms late (which adds to every latency), or the processes were not sampled for more than 5 s. Run it
again on an idle machine.

The other figures help to find the cause of a miss: queue drain time and depth, the time each job occupied a worker,
upload time for all sizes, events expected and missed, memory of the workers and Redis, and which processes used the
CPU.

**Errors** are counted by type: refused or failed requests (with the limit, for HTTP 429), WebSocket closes and missed
events, failed jobs by error code, and error entries in the logs. The exit code is 0 only if every file completed and
there were no errors. A missed target or a Caution does not change it.

## Results on 2026-12-26

`main` after pull request 152, on a machine with 4 CPUs and 15 GB of memory, with the gateway pinned to one CPU, two
workers for all queues, one for documents only and 2 s of stand-in processing for each file. Two runs used the default
pacing, in which the 100 users upload all 1,000 files within about two minutes: some 30 times the specified rate. A
third spread them out (`--ramp-up 600 --think-seconds 1000`).

| Measure | Target | Default pacing, two runs | Spread out |
| --- | --- | --- | --- |
| Upload of a 10 MB file, p95 | Under 2 s | 9.7 and 10.3 s, **missed** | 0.2 s |
| Status change to user's screen, p95 | Under 2 s | 0.32 and 0.33 s | 0.93 s |
| Users at the same time | 100 | 100, none failed | 100, none failed |
| Files per hour | 1,000 | 4,761 and 4,772 | 978 in the first hour, as offered |
| Gateway processor use, busiest 10 s | Under 70% | 100% and 101%, **missed** | 29% |
| Gateway memory use, peak | Under 512 MB | 355 and 358 MB | 283 MB |

Spread out, so that about 1,000 files arrive in the first hour, the targets for the gateway are met with room to spare.
The tool reports files per hour as missed for this run, 699 over its 86 minutes: the users' last pauses stretched it.
The service was not the limit, as no more than 18 jobs ever waited and the queue was empty 2 s after the last upload.

Redis used about 11 MB at its peak. Measured key by key during a run (376 files in 105 batches), about 4 KB for each
file stays longer than an hour: the job itself about half of it, then the batch's events, the upload's
`Idempotency-Key` response and the batch records. That is what grows until `RAG_PROCESSOR_JOB_RETENTION_DAYS` removes
it; see [Redis memory](operations.md#redis-memory).

What the misses of the default pacing mean: every upload waits for the gateway to read the PDFs ahead of it, on one CPU.
Reading them inside the upload request is, by estimate, the largest cost there (it was not measured separately). The
specification gives a rate for an hour and no burst. To keep the 2 s target under such a burst would take one of:
classifying after the upload has been answered, which changes what that answer can say; more CPU for the gateway; or
an agreed largest burst. That is for a maintainer to decide.

## How it differs from production

- One gateway runs; `docker-compose.prod.yml` runs two replicas.
- The extra worker for high-priority jobs is not started. The simulated uploads are of normal priority.
- `--gateway-cpus` pins the gateway to CPUs that nothing else of the run uses, which approximates the container's CPU
  limit but does not enforce it. No memory limit is enforced on any process.
- There is no nginx, Cloudflare or TLS in front of the gateway, and no network between the parts.
- The stand-ins accept and answer files without processing them.
- The load generator runs on the same machine and competes for CPU.
