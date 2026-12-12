"""Several loops claim together without running one job twice.

Per deal, calculation still finishes before policy, and policy finishes before
render. A process starts only WORKER_CONCURRENCY loops, so in-flight work stays
inside that bound.
"""

import threading
import time
from uuid import UUID

from sqlalchemy import func, select

from ipolens.config import get_settings
from ipolens.db import SessionLocal
from ipolens.jobs import dispatch, pending_job_count
from ipolens.models import (
    AuditEvent,
    CalculationRun,
    ExtractionRun,
    Job,
    OutputArtifact,
    Page,
    PolicyRun,
)
from ipolens.sample_pdf import make_text_pdf
from ipolens.sample_prospectus import rhp_pages
from ipolens.worker import start_workers
from tests.helpers import auth_headers, deal_body


def _upload(client, text: str) -> str:
    created = client.post(
        "/v1/deals",
        json=deal_body(reference_code=text),
        headers=auth_headers("analyst"),
    )
    assert created.status_code == 201, created.text
    deal_id = created.json()["id"]
    uploaded = client.post(
        f"/v1/deals/{deal_id}/documents",
        headers=auth_headers("analyst"),
        files={"file": ("rhp.pdf", make_text_pdf(rhp_pages()), "application/pdf")},
        data={"document_type": "rhp", "source_owner": "Issuer"},
    )
    assert uploaded.status_code == 201, uploaded.text
    return deal_id


def _wait_until_idle(stop: threading.Event, threads: list[threading.Thread], timeout: float) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        session = SessionLocal()
        try:
            pending = pending_job_count(session)
        finally:
            session.close()
        if pending == 0:
            break
        time.sleep(0.05)
    else:
        stop.set()
        for thread in threads:
            thread.join(timeout=2)
        raise AssertionError("queue did not drain")
    stop.set()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()


def test_two_workers_run_each_job_once_and_keep_stage_order(client):
    settings = get_settings()
    previous = settings.job_poll_interval_seconds
    settings.job_poll_interval_seconds = 0.02
    seen: list[str] = []
    lock = threading.Lock()

    def track(session, job, active, store):
        with lock:
            seen.append(str(job.id))
        dispatch(session, job, active, store)

    try:
        deal_ids = [_upload(client, f"NW-{index}") for index in range(2)]
        stop = threading.Event()
        threads = start_workers(settings, stop, concurrency=2, handler=track, name_prefix="pool")
        _wait_until_idle(stop, threads, timeout=90)
        assert len(seen) == len(set(seen)) == 10
        session = SessionLocal()
        try:
            for deal_id in deal_ids:
                jobs = session.scalars(
                    select(Job).where(Job.deal_id == UUID(deal_id)).order_by(Job.started_at, Job.created_at)
                ).all()
                assert [job.kind for job in jobs] == [
                    "parse_document",
                    "extract_fields",
                    "calculate",
                    "evaluate_policy",
                    "render_outputs",
                ]
                assert {job.status for job in jobs} == {"succeeded"}
                for earlier, later in zip(jobs, jobs[1:]):
                    assert earlier.finished_at is not None
                    assert later.started_at is not None
                    assert earlier.finished_at <= later.started_at
                assert (
                    session.scalar(
                        select(func.count())
                        .select_from(ExtractionRun)
                        .where(ExtractionRun.deal_id == UUID(deal_id))
                    )
                    == 1
                )
                assert (
                    session.scalar(
                        select(func.count())
                        .select_from(CalculationRun)
                        .where(CalculationRun.deal_id == UUID(deal_id))
                    )
                    == 1
                )
                assert (
                    session.scalar(
                        select(func.count()).select_from(PolicyRun).where(PolicyRun.deal_id == UUID(deal_id))
                    )
                    == 1
                )
                artifacts = session.scalars(
                    select(OutputArtifact).where(OutputArtifact.deal_id == UUID(deal_id))
                ).all()
                assert {row.kind for row in artifacts} == {"ipo_working", "ic_note", "ic_note_pdf"}
                document_ids = {job.document_id for job in jobs if job.document_id is not None}
                pages = session.scalars(select(Page).where(Page.document_id.in_(document_ids))).all()
                numbers = [page.page_number for page in pages]
                assert numbers == [1, 2, 3]
            duplicates = session.execute(
                select(AuditEvent.entity_id, func.count())
                .where(AuditEvent.action == "job.succeeded")
                .group_by(AuditEvent.entity_id)
                .having(func.count() > 1)
            ).all()
        finally:
            session.close()
        assert duplicates == []
    finally:
        settings.job_poll_interval_seconds = previous


def test_the_pool_does_not_exceed_its_concurrency(client):
    settings = get_settings()
    previous_poll = settings.job_poll_interval_seconds
    previous_concurrency = settings.worker_concurrency
    settings.job_poll_interval_seconds = 0.02
    settings.worker_concurrency = 2
    entered: list[str] = []
    lock = threading.Lock()
    release = threading.Event()
    hold = threading.Event()

    def slow(session, job, active, store):
        del session, active, store
        with lock:
            entered.append(str(job.id))
            if len(entered) >= 2:
                release.set()
        assert hold.wait(timeout=5)

    try:
        created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
        assert created.status_code == 201, created.text
        deal_id = created.json()["id"]
        for index in range(4):
            uploaded = client.post(
                f"/v1/deals/{deal_id}/documents",
                headers=auth_headers("analyst"),
                files={
                    "file": (
                        f"{index}.pdf",
                        make_text_pdf([f"Northwind Sensors Limited pool page {index}."]),
                        "application/pdf",
                    )
                },
                data={"document_type": "rhp"},
            )
            assert uploaded.status_code == 201, uploaded.text
        stop = threading.Event()
        threads = start_workers(settings, stop, handler=slow, name_prefix="bound")
        assert len(threads) == 2
        assert release.wait(timeout=5)
        time.sleep(0.4)
        with lock:
            assert len(entered) == 2
        hold.set()
        _wait_until_idle(stop, threads, timeout=30)
        assert len(entered) == 4
        assert len(set(entered)) == 4
    finally:
        settings.job_poll_interval_seconds = previous_poll
        settings.worker_concurrency = previous_concurrency


def test_start_workers_matches_the_configured_loop_count(monkeypatch):
    settings = get_settings()
    previous = settings.worker_concurrency
    settings.worker_concurrency = 4
    started: list[str] = []

    def fake_loop(active, worker_id, stop, *, handler=None, store=None):
        del active, handler, store
        started.append(worker_id)
        stop.wait(timeout=2)

    monkeypatch.setattr("ipolens.worker.run_loop", fake_loop)
    stop = threading.Event()
    try:
        threads = start_workers(settings, stop)
        deadline = time.time() + 2
        while len(started) < 4 and time.time() < deadline:
            time.sleep(0.01)
        assert len(threads) == 4
        assert len(started) == 4
        assert len(set(started)) == 4
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=2)
        settings.worker_concurrency = previous
