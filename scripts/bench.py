#!/usr/bin/env python3
"""Measure ingest, the worker pool, a long prospectus, and queue shedding.

The script talks to local Postgres. It creates a database named ipolens_bench
so it does not empty the application database. It forces LLM_PROVIDER=fake.
That provider does not open a socket. LLM_PROVIDER=none skips the model and
is not what this script records.

Run it from the repository root, with the dev extra installed:

    DATABASE_URL=postgresql+psycopg://ipolens:ipolens@localhost:5432/ipolens \\
        python scripts/bench.py

The role in DATABASE_URL must be allowed to create a database.
"""

from __future__ import annotations

import argparse
import math
import os
import platform
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path


def _percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile. Rank is ceil(pct/100 * n), 1-based, clamped."""
    ordered = sorted(values)
    if not ordered:
        raise RuntimeError("no samples")
    rank = math.ceil((pct / 100.0) * len(ordered))
    index = min(len(ordered), max(rank, 1)) - 1
    return float(ordered[index])


def _bench_database(raw: str) -> str:
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    url = make_url(raw)
    name = "ipolens_bench"
    if not name.replace("_", "").isalnum():
        raise RuntimeError(name)
    admin = create_engine(raw, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            exists = connection.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": name},
            ).scalar()
            if not exists:
                connection.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        admin.dispose()
    return url.set(database=name).render_as_string(hide_password=False)


def _configure(raw_url: str) -> str:
    bench = _bench_database(raw_url)
    blob_root = tempfile.mkdtemp(prefix="ipolens-bench-")
    os.environ["DATABASE_URL"] = bench
    os.environ["LLM_PROVIDER"] = "fake"
    os.environ["OCR_ENABLED"] = "false"
    os.environ["SEED_DEV_KEYS"] = "true"
    os.environ["ENV"] = "development"
    os.environ["API_KEY_PEPPER"] = "bench-pepper"
    os.environ["DEV_API_KEYS"] = (
        "admin:dev-admin-key,analyst:dev-analyst-key,reviewer:dev-reviewer-key,approver:dev-approver-key"
    )
    os.environ["STORAGE_BACKEND"] = "local"
    os.environ["STORAGE_LOCAL_PATH"] = blob_root
    os.environ["JOB_POLL_INTERVAL_SECONDS"] = "0.02"
    os.environ["MAX_PENDING_JOBS"] = "1000"
    os.environ["WORKER_CONCURRENCY"] = "2"
    os.environ["QUEUE_RETRY_AFTER_SECONDS"] = "5"
    os.environ["LOG_LEVEL"] = "WARNING"
    os.environ["IPOLENS_SKIP_MIGRATIONS"] = "1"
    return bench


TABLES = (
    "stage_timings",
    "ic_note_sections",
    "output_templates",
    "audit_events",
    "approvals",
    "output_artifacts",
    "exception_comments",
    "exceptions",
    "deal_inputs",
    "calculation_inputs",
    "policy_checks",
    "policy_runs",
    "calculations",
    "calculation_runs",
    "extraction_runs",
    "extracted_fields",
    "jobs",
    "pages",
    "documents",
    "deals",
    "policy_packs",
    "users",
)

STAGES = ("ingest", "extract", "calc", "policy", "render")


def _hardware(session_factory: Callable) -> dict[str, str]:
    model = "unknown"
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        for line in cpuinfo.read_text().splitlines():
            if line.lower().startswith("model name"):
                model = line.split(":", 1)[1].strip()
                break
    mem_kb = "unknown"
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemTotal:"):
                mem_kb = line.split()[1]
                break
    session = session_factory()
    try:
        from sqlalchemy import text

        version, buffers, connections = session.execute(
            text("SELECT version(), current_setting('shared_buffers'), current_setting('max_connections')")
        ).one()
    finally:
        session.close()
    return {
        "python": platform.python_version(),
        "system": platform.platform(),
        "machine": platform.machine(),
        "cpu_model": model,
        "logical_cpus": str(os.cpu_count()),
        "mem_total_kib": mem_kb,
        "postgres": str(version),
        "shared_buffers": str(buffers),
        "max_connections": str(connections),
    }


def _elapsed_ms(started, finished) -> float:
    return (finished - started).total_seconds() * 1000.0


def _fmt(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return f"{value:.2f}"


def _summary(values: list[float]) -> dict[str, float | int]:
    return {
        "n": len(values),
        "p50": _percentile(values, 50),
        "p95": _percentile(values, 95),
        "p99": _percentile(values, 99),
    }


def _write(path: Path, report: dict) -> None:
    lines: list[str] = []
    add = lines.append
    hw = report["hardware"]
    add("# Performance")
    add("")
    add(
        "These numbers were measured by `scripts/bench.py` against a local Postgres "
        "database named `ipolens_bench`. They are the values the script printed. "
        "They are not estimates."
    )
    add("")
    add("## How to reproduce")
    add("")
    add("From the repository root, with Postgres reachable and the dev extra installed:")
    add("")
    add("```bash")
    add('pip install -e ".[dev]"')
    add(report["command"])
    add("```")
    add("")
    add(
        "The script sets `LLM_PROVIDER=fake` before it imports the application. "
        "The fake provider copies a stored sentence and does not open a socket. "
        "`LLM_PROVIDER=none` skips the model; this run did not use `none`. "
        "It also sets `OCR_ENABLED=false`. The synthetic PDFs are text, so the "
        "parser does not call the OCR engine. `JOB_POLL_INTERVAL_SECONDS` is 0.02 "
        "for this run. Throughput runs use `MAX_PENDING_JOBS=1000`. The shedding "
        f"run uses `MAX_PENDING_JOBS={report['backpressure']['cap']}`."
    )
    add("")
    add(
        "The benchmark database is created beside the database in `DATABASE_URL`. "
        "The role needs permission to create it."
    )
    add("")
    add("## Host")
    add("")
    add(f"- Recorded at: `{report['recorded_at']}`")
    add(f"- Python: `{hw['python']}`")
    add(f"- Platform: `{hw['system']}` ({hw['machine']})")
    add(f"- CPU: `{hw['cpu_model']}`")
    add(f"- Logical CPUs: `{hw['logical_cpus']}`")
    add(f"- MemTotal: `{hw['mem_total_kib']}` KiB (`/proc/meminfo`)")
    add(f"- Postgres: `{hw['postgres']}`")
    add(f"- `shared_buffers`: `{hw['shared_buffers']}`")
    add(f"- `max_connections`: `{hw['max_connections']}`")
    add(f"- Bench database URL host/database: `{report['database']}`")
    add("")
    add("## Method")
    add("")
    add(
        "End-to-end latency is wall time from the start of `ingest_document` to the "
        "`finished_at` of that deal's succeeded render row. It includes queue wait. "
        "Per-stage latency is `finished_at - started_at` on the succeeded "
        "`stage_timings` row, in milliseconds. The stored `duration_ms` column is "
        "that interval truncated to an integer; these tables use the timestamp "
        "difference. Percentiles are nearest-rank: sort the samples and take the "
        "value at rank `ceil(p/100 * n)` (1-based)."
    )
    add("")
    add(
        "The short prospectus is the repository's 3-page synthetic RHP. The same "
        "bytes are stored once and attached to each deal. Workers are threads "
        "running the production claim loop (`FOR UPDATE SKIP LOCKED`), one job "
        "per loop. Client inserts take the queue advisory lock, so concurrent "
        "ingests serialise on that lock."
    )
    add("")
    add("## Concurrent ingest and worker loops")
    add("")
    add(f"Deals per configuration: **{report['deals']}**.")
    add("")
    add("| Workers | Wall s | Deals/s | Jobs/s | E2E p50 ms | E2E p95 ms | E2E p99 ms |")
    add("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in report["throughput"]:
        e2e = row["e2e"]
        add(
            "| {workers} | {wall} | {deals_s} | {jobs_s} | {p50} | {p95} | {p99} |".format(
                workers=row["workers"],
                wall=f"{row['wall_seconds']:.3f}",
                deals_s=f"{row['deals_per_second']:.3f}",
                jobs_s=f"{row['jobs_per_second']:.3f}",
                p50=_fmt(e2e["p50"]),
                p95=_fmt(e2e["p95"]),
                p99=_fmt(e2e["p99"]),
            )
        )
    fastest = min(report["throughput"], key=lambda row: row["wall_seconds"])
    add("")
    add(
        f"On this host the shortest wall time was the {fastest['workers']}-loop run "
        f"({fastest['wall_seconds']:.3f} s, {fastest['deals_per_second']:.3f} deals/s)."
    )
    add("")
    add("Per-stage succeeded duration, milliseconds:")
    add("")
    header = "| Workers | Stage | n | p50 | p95 | p99 |"
    add(header)
    add("| --- | --- | ---: | ---: | ---: | ---: |")
    for row in report["throughput"]:
        for stage in STAGES:
            stats = row["stages"][stage]
            add(
                f"| {row['workers']} | {stage} | {stats['n']} | {_fmt(stats['p50'])} | "
                f"{_fmt(stats['p95'])} | {_fmt(stats['p99'])} |"
            )
    add("")
    add("## 554-page prospectus")
    add("")
    long = report["long"]
    add(
        f"One deal, one worker loop, `{long['pages']}` pages "
        f"(`documents.page_count` after the run was `{long['page_count']}`). "
        f"Payload `{long['bytes']}` bytes. "
        f"End-to-end `{_fmt(long['e2e_ms'])}` ms. "
        f"Time to first draft from `GET` timings logic: `{long['time_to_first_draft_ms']}` ms."
    )
    add("")
    add("| Stage | Attempt | Outcome | ms |")
    add("| --- | ---: | --- | ---: |")
    for stage in long["stages"]:
        add(f"| {stage['stage']} | {stage['attempt']} | {stage['outcome']} | {_fmt(stage['duration_ms'])} |")
    add("")
    add("## Queue shedding")
    add("")
    shed = report["backpressure"]
    add(
        f"`MAX_PENDING_JOBS` was `{shed['cap']}`. `{shed['prefilled']}` render jobs were "
        f"queued and no worker was running. A burst of `{shed['burst']}` distinct uploads "
        f"then hit the API."
    )
    add("")
    add(f"- HTTP 503 responses: `{shed['rejected']}`")
    add(f"- Accepted during the burst: `{shed['accepted_during_burst']}`")
    add(f"- `Retry-After` values observed: `{shed['retry_after']}`")
    add(f"- Documents before the burst: `{shed['documents_before']}`")
    add(f"- Documents after the burst: `{shed['documents_after']}`")
    add(f"- Blob names added by the burst: `{shed['blobs_added']}`")
    add(f"- `document.created` audit rows added by the burst: `{shed['audits_added']}`")
    add(
        f"- After `{shed['workers']}` worker loops drained the prefilled jobs, "
        f"the next upload returned HTTP `{shed['recovery_status']}` "
        f"in `{shed['recovery_seconds']:.3f}` s from worker start, "
        f"including the drain."
    )
    add("")
    add(
        "The burst was refused before those uploads were stored. The following "
        "upload was accepted once the pending count dropped below the cap."
    )
    add("")
    path.write_text("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Measure IPOLens worker throughput on local Postgres.")
    parser.add_argument("--deals", type=int, default=20, help="deals per worker configuration")
    parser.add_argument("--burst", type=int, default=25, help="uploads fired while the queue is full")
    parser.add_argument("--cap", type=int, default=10, help="MAX_PENDING_JOBS during the shedding run")
    args = parser.parse_args(argv)
    if args.deals < 1 or args.burst < 1 or args.cap < 1:
        raise SystemExit("deals, burst, and cap must be at least 1")

    raw = os.environ.get(
        "DATABASE_URL",
        "postgresql+psycopg://ipolens:ipolens@localhost:5432/ipolens",
    )
    bench_url = _configure(raw)

    from uuid import UUID

    from fastapi.testclient import TestClient
    from sqlalchemy import func, select, text

    from ipolens.auth import seed_dev_users
    from ipolens.bootstrap import prepare_database
    from ipolens.config import get_settings
    from ipolens.db import SessionLocal, get_engine
    from ipolens.deals import create_deal
    from ipolens.ingestion import ingest_document
    from ipolens.jobs import pending_job_count
    from ipolens.main import create_app
    from ipolens.models import AuditEvent, Deal, Document, Job, StageTiming, User
    from ipolens.sample_pdf import make_text_pdf
    from ipolens.sample_prospectus import long_rhp_pages, rhp_pages
    from ipolens.storage import build_store
    from ipolens.timing import timing_report
    from ipolens.worker import start_workers

    settings = get_settings()
    if settings.llm_provider != "fake":
        raise SystemExit(f"expected LLM_PROVIDER=fake, got {settings.llm_provider}")
    prepare_database(settings, wait=True, wait_attempts=30)
    hardware = _hardware(SessionLocal)

    def reset() -> None:
        with get_engine().begin() as connection:
            connection.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))
        session = SessionLocal()
        try:
            seed_dev_users(settings, session)
        finally:
            session.close()

    def analyst() -> User:
        session = SessionLocal()
        try:
            user = session.scalar(select(User).where(User.role == "analyst"))
            if user is None:
                raise RuntimeError("analyst user was not seeded")
            session.expunge(user)
            return user
        finally:
            session.close()

    def wait_until_drained(timeout: float) -> None:
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            session = SessionLocal()
            try:
                pending = pending_job_count(session)
            finally:
                session.close()
            if pending == 0:
                return
            time.sleep(0.02)
        raise RuntimeError("timed out waiting for the queue to drain")

    def halt(stop: threading.Event, threads: list[threading.Thread]) -> None:
        stop.set()
        for thread in threads:
            thread.join(timeout=10)

    def run_throughput(workers: int, deals: int) -> dict:
        reset()
        actor = analyst()
        session = SessionLocal()
        deal_ids: list[UUID] = []
        try:
            for index in range(deals):
                deal = create_deal(
                    session,
                    user=actor,
                    name=f"Bench {workers}-{index}",
                    issuer_name="Northwind Sensors Limited",
                    issue_type="mainboard",
                    confidentiality="internal",
                    reference_code=f"BENCH-{workers}-{index}",
                    request_id=f"bench-{workers}-{index}",
                )
                deal_ids.append(deal.id)
        finally:
            session.close()
        payload = make_text_pdf(rhp_pages())
        store = build_store(settings)
        starts: dict[UUID, datetime] = {}
        errors: list[BaseException] = []
        lock = threading.Lock()
        stop = threading.Event()
        threads = start_workers(settings, stop, concurrency=workers, name_prefix=f"bench-{workers}")
        wall_start = time.perf_counter()

        def one(deal_id: UUID) -> None:
            local = SessionLocal()
            try:
                deal = local.get(Deal, deal_id)
                user = local.get(User, actor.id)
                if deal is None or user is None:
                    raise RuntimeError("deal or user missing")
                started = datetime.now(UTC)
                ingest_document(
                    local,
                    deal=deal,
                    user=user,
                    filename="rhp.pdf",
                    data=payload,
                    document_type="rhp",
                    confidentiality="internal",
                    source_owner="Issuer",
                    source_retrieved_at=None,
                    version_date=None,
                    settings=settings,
                    store=store,
                    request_id=f"bench-{deal_id}",
                )
                with lock:
                    starts[deal_id] = started
            except BaseException as exc:
                with lock:
                    errors.append(exc)
            finally:
                local.close()

        with ThreadPoolExecutor(max_workers=min(8, deals)) as pool:
            list(pool.map(one, deal_ids))
        if errors:
            halt(stop, threads)
            raise errors[0]
        try:
            wait_until_drained(max(120.0, deals * 20.0))
        finally:
            wall = time.perf_counter() - wall_start
            halt(stop, threads)
        session = SessionLocal()
        try:
            e2e: list[float] = []
            stage_samples: dict[str, list[float]] = {stage: [] for stage in STAGES}
            succeeded_jobs = int(
                session.scalar(select(func.count()).select_from(Job).where(Job.status == "succeeded")) or 0
            )
            for deal_id, started in starts.items():
                finished = session.scalar(
                    select(StageTiming.finished_at)
                    .where(
                        StageTiming.deal_id == deal_id,
                        StageTiming.stage == "render",
                        StageTiming.outcome == "succeeded",
                    )
                    .order_by(StageTiming.finished_at)
                    .limit(1)
                )
                if finished is None:
                    raise RuntimeError(f"deal {deal_id} did not render")
                e2e.append((finished - started).total_seconds() * 1000.0)
                rows = session.scalars(
                    select(StageTiming).where(
                        StageTiming.deal_id == deal_id,
                        StageTiming.outcome == "succeeded",
                    )
                ).all()
                for row in rows:
                    stage_samples[row.stage].append(_elapsed_ms(row.started_at, row.finished_at))
        finally:
            session.close()
        for stage, samples in stage_samples.items():
            if len(samples) != deals:
                raise RuntimeError(f"{stage} produced {len(samples)} samples, expected {deals}")
        print(
            f"workers={workers} wall_s={wall:.3f} deals/s={deals / wall:.3f} "
            f"e2e_p50={_percentile(e2e, 50):.2f}",
            file=sys.stderr,
        )
        return {
            "workers": workers,
            "wall_seconds": wall,
            "deals_per_second": deals / wall,
            "jobs_per_second": succeeded_jobs / wall,
            "e2e": _summary(e2e),
            "stages": {stage: _summary(samples) for stage, samples in stage_samples.items()},
        }

    def run_long() -> dict:
        reset()
        actor = analyst()
        pages = long_rhp_pages()
        payload = make_text_pdf(pages)
        session = SessionLocal()
        try:
            deal = create_deal(
                session,
                user=actor,
                name="Bench long prospectus",
                issuer_name="Northwind Sensors Limited",
                issue_type="mainboard",
                confidentiality="internal",
                reference_code="BENCH-LONG",
                request_id="bench-long",
            )
            deal_id = deal.id
        finally:
            session.close()
        store = build_store(settings)
        stop = threading.Event()
        threads = start_workers(settings, stop, concurrency=1, name_prefix="bench-long")
        started = datetime.now(UTC)
        session = SessionLocal()
        try:
            deal = session.get(Deal, deal_id)
            user = session.get(User, actor.id)
            assert deal is not None and user is not None
            ingest_document(
                session,
                deal=deal,
                user=user,
                filename="long-rhp.pdf",
                data=payload,
                document_type="rhp",
                confidentiality="internal",
                source_owner="Issuer",
                source_retrieved_at=None,
                version_date=None,
                settings=settings,
                store=store,
                request_id="bench-long-doc",
            )
        finally:
            session.close()
        try:
            wait_until_drained(180.0)
        finally:
            halt(stop, threads)
        session = SessionLocal()
        try:
            document = session.scalar(select(Document).where(Document.deal_id == deal_id))
            if document is None or document.page_count != len(pages):
                raise RuntimeError("long prospectus page count did not match")
            finished = session.scalar(
                select(StageTiming.finished_at)
                .where(
                    StageTiming.deal_id == deal_id,
                    StageTiming.stage == "render",
                    StageTiming.outcome == "succeeded",
                )
                .limit(1)
            )
            if finished is None:
                raise RuntimeError("long prospectus did not render")
            rows = session.scalars(
                select(StageTiming).where(StageTiming.deal_id == deal_id).order_by(StageTiming.started_at)
            ).all()
            draft = timing_report(session, deal_id)["time_to_first_draft_ms"]
            page_count = int(document.page_count or 0)
        finally:
            session.close()
        e2e_ms = (finished - started).total_seconds() * 1000.0
        print(f"long pages={len(pages)} e2e_ms={e2e_ms:.2f}", file=sys.stderr)
        return {
            "pages": len(pages),
            "page_count": page_count,
            "bytes": len(payload),
            "e2e_ms": e2e_ms,
            "time_to_first_draft_ms": draft,
            "stages": [
                {
                    "stage": row.stage,
                    "attempt": row.attempt,
                    "outcome": row.outcome,
                    "duration_ms": _elapsed_ms(row.started_at, row.finished_at),
                }
                for row in rows
            ],
        }

    def run_backpressure(cap: int, burst: int) -> dict:
        reset()
        settings.max_pending_jobs = cap
        actor = analyst()
        session = SessionLocal()
        try:
            deals = []
            for index in range(cap):
                deal = create_deal(
                    session,
                    user=actor,
                    name=f"Hold {index}",
                    issuer_name="Northwind Sensors Limited",
                    issue_type="mainboard",
                    confidentiality="internal",
                    reference_code=f"HOLD-{index}",
                    request_id=f"hold-{index}",
                )
                deals.append(deal.id)
                session.add(
                    Job(
                        deal_id=deal.id,
                        kind="render_outputs",
                        status="queued",
                        max_attempts=3,
                        payload={"template_code": "ipo-working", "template_version": "1"},
                        run_after=datetime.now(UTC),
                    )
                )
            session.commit()
        finally:
            session.close()
        root = Path(settings.storage_local_path)
        before_blobs = {path.name for path in root.iterdir() if path.is_file()}
        session = SessionLocal()
        try:
            documents_before = int(session.scalar(select(func.count()).select_from(Document)) or 0)
            audits_before = int(
                session.scalar(
                    select(func.count())
                    .select_from(AuditEvent)
                    .where(AuditEvent.action == "document.created")
                )
                or 0
            )
            if pending_job_count(session) != cap:
                raise RuntimeError("prefill did not fill the cap")
        finally:
            session.close()
        app = create_app()
        rejected = 0
        accepted = 0
        retry_after: set[str] = set()
        with TestClient(app) as client:
            created = client.post(
                "/v1/deals",
                headers={"X-API-Key": "dev-analyst-key"},
                json={
                    "name": "Burst deal",
                    "issuer_name": "Northwind Sensors Limited",
                    "issue_type": "mainboard",
                    "confidentiality": "internal",
                    "reference_code": "BURST",
                },
            )
            if created.status_code != 201:
                raise RuntimeError(created.text)
            deal_id = created.json()["id"]
            for index in range(burst):
                response = client.post(
                    f"/v1/deals/{deal_id}/documents",
                    headers={"X-API-Key": "dev-analyst-key"},
                    files={
                        "file": (
                            f"burst-{index}.pdf",
                            make_text_pdf([f"Burst page {index} for Northwind Sensors Limited."]),
                            "application/pdf",
                        )
                    },
                    data={"document_type": "rhp"},
                )
                if response.status_code == 503:
                    rejected += 1
                    retry_after.add(response.headers.get("retry-after", ""))
                elif response.status_code in {200, 201}:
                    accepted += 1
                else:
                    raise RuntimeError(f"unexpected status {response.status_code}: {response.text}")
            after_blobs = {path.name for path in root.iterdir() if path.is_file()}
            session = SessionLocal()
            try:
                documents_after = int(session.scalar(select(func.count()).select_from(Document)) or 0)
                audits_after = int(
                    session.scalar(
                        select(func.count())
                        .select_from(AuditEvent)
                        .where(AuditEvent.action == "document.created")
                    )
                    or 0
                )
            finally:
                session.close()
            stop = threading.Event()
            started = time.perf_counter()
            threads = start_workers(settings, stop, concurrency=2, name_prefix="bench-shed")
            try:
                wait_until_drained(120.0)
            finally:
                halt(stop, threads)
            recovery = client.post(
                f"/v1/deals/{deal_id}/documents",
                headers={"X-API-Key": "dev-analyst-key"},
                files={
                    "file": (
                        "after.pdf",
                        make_text_pdf(["Accepted after the queue drained. Northwind Sensors Limited."]),
                        "application/pdf",
                    )
                },
                data={"document_type": "rhp"},
            )
            recovery_seconds = time.perf_counter() - started
        if rejected != burst or accepted != 0:
            raise RuntimeError(f"shedding mismatch rejected={rejected} accepted={accepted}")
        if recovery.status_code != 201:
            raise RuntimeError(f"recovery status {recovery.status_code}: {recovery.text}")
        print(
            f"shed rejected={rejected} recovery_s={recovery_seconds:.3f} status={recovery.status_code}",
            file=sys.stderr,
        )
        return {
            "cap": cap,
            "prefilled": cap,
            "burst": burst,
            "workers": 2,
            "rejected": rejected,
            "accepted_during_burst": accepted,
            "retry_after": sorted(retry_after),
            "documents_before": documents_before,
            "documents_after": documents_after,
            "blobs_added": len(after_blobs - before_blobs),
            "audits_added": audits_after - audits_before,
            "recovery_status": recovery.status_code,
            "recovery_seconds": recovery_seconds,
        }

    throughput = [run_throughput(workers, args.deals) for workers in (1, 2, 4)]
    long = run_long()
    backpressure = run_backpressure(args.cap, args.burst)
    visible = bench_url.split("@")[-1]
    command = (
        "DATABASE_URL=postgresql+psycopg://ipolens:ipolens@localhost:5432/ipolens \\\n"
        f"    python scripts/bench.py --deals {args.deals} --burst {args.burst} --cap {args.cap}"
    )
    report = {
        "recorded_at": datetime.now(UTC).isoformat(),
        "command": command,
        "database": visible,
        "hardware": hardware,
        "deals": args.deals,
        "throughput": throughput,
        "long": long,
        "backpressure": backpressure,
    }
    destination = Path("docs/PERF.md")
    _write(destination, report)
    print(f"wrote {destination}", file=sys.stderr)


if __name__ == "__main__":
    main()
