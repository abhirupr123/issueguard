# Performance

These numbers were measured by `scripts/bench.py` against a local Postgres database named `ipolens_bench`. They are the values the script printed. They are not estimates.

## How to reproduce

From the repository root, with Postgres reachable and the dev extra installed:

```bash
pip install -e ".[dev]"
DATABASE_URL=postgresql+psycopg://ipolens:ipolens@localhost:5432/ipolens \
    python scripts/bench.py --deals 20 --burst 25 --cap 10
```

The script sets `LLM_PROVIDER=fake` before it imports the application. The fake provider copies a stored sentence and does not open a socket. `LLM_PROVIDER=none` skips the model; this run did not use `none`. It also sets `OCR_ENABLED=false`. The synthetic PDFs are text, so the parser does not call the OCR engine. `JOB_POLL_INTERVAL_SECONDS` is 0.02 for this run. Throughput runs use `MAX_PENDING_JOBS=1000`. The shedding run uses `MAX_PENDING_JOBS=10`.

The benchmark database is created beside the database in `DATABASE_URL`. The role needs permission to create it.

## Host

- Recorded at: `2026-12-11T16:27:54.515821+00:00`
- Python: `3.12.3`
- Platform: `Linux-6.12.115+-x86_64-with-glibc2.39` (x86_64)
- CPU: `Intel(R) Xeon(R) Processor`
- Logical CPUs: `4`
- MemTotal: `16387320` KiB (`/proc/meminfo`)
- Postgres: `PostgreSQL 16.16 (Ubuntu 16.16-0ubuntu0.24.04.1) on x86_64-pc-linux-gnu, compiled by gcc (Ubuntu 13.3.0-6ubuntu2~24.04.1) 13.3.0, 64-bit`
- `shared_buffers`: `128MB`
- `max_connections`: `100`
- Bench database URL host/database: `localhost:5432/ipolens_bench`

## Method

End-to-end latency is wall time from the start of `ingest_document` to the `finished_at` of that deal's succeeded render row. It includes queue wait. Per-stage latency is `finished_at - started_at` on the succeeded `stage_timings` row, in milliseconds. The stored `duration_ms` column is that interval truncated to an integer; these tables use the timestamp difference. Percentiles are nearest-rank: sort the samples and take the value at rank `ceil(p/100 * n)` (1-based).

The short prospectus is the repository's 3-page synthetic RHP. The same bytes are stored once and attached to each deal. Workers are threads running the production claim loop (`FOR UPDATE SKIP LOCKED`), one job per loop. Client inserts take the queue advisory lock, so concurrent ingests serialise on that lock.

## Concurrent ingest and worker loops

Deals per configuration: **20**.

| Workers | Wall s | Deals/s | Jobs/s | E2E p50 ms | E2E p95 ms | E2E p99 ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 5.337 | 3.747 | 18.737 | 3892.65 | 5014.35 | 5114.39 |
| 2 | 4.980 | 4.016 | 20.079 | 3492.27 | 4800.10 | 4832.23 |
| 4 | 5.858 | 3.414 | 17.071 | 4520.88 | 5654.11 | 5697.59 |

On this host the shortest wall time was the 2-loop run (4.980 s, 4.016 deals/s).

Per-stage succeeded duration, milliseconds:

| Workers | Stage | n | p50 | p95 | p99 |
| --- | --- | ---: | ---: | ---: | ---: |
| 1 | ingest | 20 | 12.63 | 56.85 | 130.31 |
| 1 | extract | 20 | 22.27 | 25.48 | 42.00 |
| 1 | calc | 20 | 44.25 | 57.20 | 59.93 |
| 1 | policy | 20 | 24.59 | 34.37 | 89.93 |
| 1 | render | 20 | 129.68 | 142.34 | 155.76 |
| 2 | ingest | 20 | 21.17 | 89.62 | 99.50 |
| 2 | extract | 20 | 34.15 | 45.28 | 91.07 |
| 2 | calc | 20 | 68.79 | 78.41 | 115.86 |
| 2 | policy | 20 | 39.75 | 58.02 | 101.79 |
| 2 | render | 20 | 273.43 | 333.84 | 343.98 |
| 4 | ingest | 20 | 46.04 | 111.92 | 123.01 |
| 4 | extract | 20 | 87.27 | 164.91 | 166.92 |
| 4 | calc | 20 | 203.09 | 253.61 | 287.74 |
| 4 | policy | 20 | 66.08 | 90.40 | 97.05 |
| 4 | render | 20 | 628.95 | 966.95 | 1039.44 |

## 554-page prospectus

One deal, one worker loop, `554` pages (`documents.page_count` after the run was `554`). Payload `312725` bytes. End-to-end `707.51` ms. Time to first draft from `GET` timings logic: `681` ms.

| Stage | Attempt | Outcome | ms |
| --- | ---: | --- | ---: |
| ingest | 1 | succeeded | 438.28 |
| extract | 1 | succeeded | 44.72 |
| calc | 1 | succeeded | 37.84 |
| policy | 1 | succeeded | 26.13 |
| render | 1 | succeeded | 120.81 |

## Queue shedding

`MAX_PENDING_JOBS` was `10`. `10` render jobs were queued and no worker was running. A burst of `25` distinct uploads then hit the API.

- HTTP 503 responses: `25`
- Accepted during the burst: `0`
- `Retry-After` values observed: `['5']`
- Documents before the burst: `0`
- Documents after the burst: `0`
- Blob names added by the burst: `0`
- `document.created` audit rows added by the burst: `0`
- After `2` worker loops drained the prefilled jobs, the next upload returned HTTP `201` in `0.610` s from worker start, including the drain.

The burst was refused before those uploads were stored. The following upload was accepted once the pending count dropped below the cap.

