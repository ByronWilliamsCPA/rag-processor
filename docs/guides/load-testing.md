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
afterwards). With the default processing time and two workers it takes about 20 minutes, almost all of it waiting for
the workers to empty the queue.

A run of about a minute shows that everything works. Its figures say little about the targets:

```bash
uv run --python 3.12 --all-extras python scripts/load_test.py --users 10 --files 60 \
  --processing-seconds 0.5 --ramp-up 5 --ws-listeners 5
```

The services listen on free ports between 18800 and 18899. Ctrl-C, or `kill` on the script, stops everything it started.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `--users`, `--files` | 100, 1000 | Users, and files in total |
| `--workers` | 2 | RQ workers for all queues, one job at a time each, as `docker-compose.yml` runs |
| `--processing-seconds` | 2.0 | How long a stand-in takes for each file |
| `--ws-listeners` | 10 | Users who follow their batches over a WebSocket |
| `--poll-each-batch` | off | Users without a socket ask about every batch every 5 s |
| `--large-share` | 0.1 | Share of the files that are 10 MB |
| `--files-per-upload` | 5 | Most small files in one request |
| `--users-per-address` | 1 | Users behind one client address, as behind one office router |
| `--gateway-cpus` | 1 | CPUs the gateway may use; 0 removes the limit |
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
- **Users with a WebSocket** behave like the status page of the web UI: they refetch a batch after an event, at most once
  in 3 s, and poll every 30 s as a backstop.
- **The other users** poll. Each asks about one of its unfinished batches every 5 s. The web UI without a WebSocket
  asks about every batch panel every 5 s instead, which `--poll-each-batch` reproduces.

## Reading the report

| Row | What is measured | Keep in mind |
| --- | --- | --- |
| Upload of a 10 MB file | From sending the request to the answer, one file per request | Loopback: no network time |
| Status change to user's screen | From a job finishing to the status answer that shows it, for users with a socket | Includes the UI's wait between requests. The event's own arrival time is in the same cell |
| Users at the same time | Most users active at once, with failed requests and unfinished files | Needs `--users` of 100 or more |
| Files per hour | Completed files over the time from the first upload to the last job | Depends on `--processing-seconds` and `--workers`. With few files it reflects how fast they arrived |
| Gateway processor use | Gateway and its PDF checking processes, over the busiest 10 s, as a share of one CPU | The mean of the whole run is shown beside it |
| Gateway memory use | Peak memory of the same processes | Sampled twice a second, so very short peaks can be missed |

The other figures help to find the cause of a miss: queue drain time and depth, the time each job occupied a worker,
upload time for all sizes, events expected and missed, memory of the workers and Redis, and which processes used the
CPU.

**Errors** are counted by type: refused or failed requests (with the limit, for HTTP 429), WebSocket closes and missed
events, failed jobs by error code, and error entries in the logs. The exit code is 0 only if every file completed and
there were no errors. A missed target does not change it.

A **Caution** line under the heading means the machine was busy before the run or ran out of CPU during it. Do not use
such figures.

## How it differs from production

- One gateway runs; `docker-compose.prod.yml` runs two replicas.
- The extra worker for high-priority jobs is not started. The simulated uploads are of normal priority.
- `--gateway-cpus` pins the processes to a CPU, which approximates the container's CPU limit but does not enforce it.
  No memory limit is enforced on any process.
- There is no nginx, Cloudflare or TLS in front of the gateway, and no network between the parts.
- The stand-ins accept and answer files without processing them.
- The load generator runs on the same machine and competes for CPU.
