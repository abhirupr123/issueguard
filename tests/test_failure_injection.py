"""Crash recovery, transient faults, and mid-transaction rollback.

A claimed job that never finishes is reaped after the visibility timeout and
run once, idempotently, by another worker. Storage, OCR, and provider errors
back off and then succeed, or fail terminally at max_attempts. A fault inside
the open transaction does not leave a document, a page, or an extra job.
"""

from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select

from ipolens.config import get_settings
from ipolens.db import SessionLocal
from ipolens.errors import PermanentJobError
from ipolens.jobs import claim_job, finalize_success, run_once
from ipolens.llm import FakeLlmProvider
from ipolens.models import AuditEvent, Document, ExtractionRun, Job, OutputArtifact, Page
from ipolens.sample_pdf import make_blank_pdf, make_text_pdf
from ipolens.storage import build_store
from tests.helpers import auth_headers, deal_body


def _upload(client, payload: bytes, *, name: str = "rhp.pdf"):
    created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    assert created.status_code == 201, created.text
    uploaded = client.post(
        f"/v1/deals/{created.json()['id']}/documents",
        headers=auth_headers("analyst"),
        files={"file": (name, payload, "application/pdf")},
        data={"document_type": "rhp", "source_owner": "Issuer"},
    )
    assert uploaded.status_code == 201, uploaded.text
    return uploaded.json()


def _pin(job_id: UUID, when):
    session = SessionLocal()
    try:
        job = session.get(Job, job_id)
        assert job is not None
        job.run_after = when
        session.commit()
    finally:
        session.close()


def _job(job_id: UUID) -> Job:
    session = SessionLocal()
    try:
        job = session.get(Job, job_id)
        assert job is not None
        session.expunge(job)
        return job
    finally:
        session.close()


def _actions(entity_id: UUID, entity_type: str) -> list[str]:
    session = SessionLocal()
    try:
        rows = session.scalars(
            select(AuditEvent.action)
            .where(AuditEvent.entity_type == entity_type, AuditEvent.entity_id == entity_id)
            .order_by(AuditEvent.seq)
        ).all()
        return list(rows)
    finally:
        session.close()


class FlakyStore:
    def __init__(self, inner, *, fail_gets: int = 0, fail_puts: int = 0) -> None:
        self.inner = inner
        self.fail_gets = fail_gets
        self.fail_puts = fail_puts

    def get(self, key: str) -> bytes:
        if self.fail_gets:
            self.fail_gets -= 1
            raise TimeoutError("storage timeout")
        return self.inner.get(key)

    def put(self, key: str, data: bytes, content_type: str) -> str:
        if self.fail_puts:
            self.fail_puts -= 1
            raise TimeoutError("storage timeout")
        return self.inner.put(key, data, content_type)

    def uri(self, key: str) -> str:
        return self.inner.uri(key)

    def verify_integrity(self, sha256: str) -> None:
        self.inner.verify_integrity(sha256)


def test_crashed_worker_is_reaped_and_the_job_finishes_once(client):
    from datetime import UTC, datetime

    t0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    payload = make_text_pdf(["Northwind Sensors Limited\nPrice band: INR 320 to INR 337 per share"])
    uploaded = _upload(client, payload)
    job_id = UUID(uploaded["job"]["id"])
    document_id = UUID(uploaded["document"]["id"])
    _pin(job_id, t0)
    settings = get_settings()

    owner = SessionLocal()
    try:
        claimed = claim_job(owner, settings, now=t0, worker_id="worker-a")
        assert claimed is not None
        owner.commit()
        owner.add(
            Page(
                document_id=document_id,
                page_number=1,
                text="should not stick",
                extraction_method="pdf_text",
                char_count=16,
                image_count=0,
            )
        )
        owner.rollback()
    finally:
        owner.close()

    reap_at = t0 + timedelta(seconds=settings.job_visibility_timeout_seconds + 1)
    reaped = run_once(settings, now=reap_at, worker_id="worker-b")
    assert reaped.outcome == "idle"
    waiting = _job(job_id)
    assert waiting.status == "queued"
    assert waiting.attempt == 1
    assert waiting.run_after == reap_at + timedelta(seconds=10)

    finished = run_once(settings, now=waiting.run_after, worker_id="worker-b")
    assert finished.outcome == "succeeded"
    done = _job(job_id)
    assert done.status == "succeeded"
    assert done.attempt == 2

    late = SessionLocal()
    try:
        assert finalize_success(late, job_id, now=reap_at, worker_id="worker-a") is False
        late.rollback()
    finally:
        late.close()

    session = SessionLocal()
    try:
        pages = session.scalars(select(Page).where(Page.document_id == document_id)).all()
        document = session.get(Document, document_id)
        successes = session.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(AuditEvent.entity_id == job_id, AuditEvent.action == "job.succeeded")
        )
    finally:
        session.close()
    assert document is not None
    assert document.ingestion_status == "parsed"
    assert [page.text for page in pages] != ["should not stick"]
    assert len(pages) == 1
    assert pages[0].page_number == 1
    assert successes == 1
    assert _actions(job_id, "job") == [
        "job.queued",
        "job.running",
        "job.reaped",
        "job.running",
        "job.succeeded",
    ]
    assert _actions(document_id, "document") == [
        "document.created",
        "document.parsing",
        "document.requeued",
        "document.parsing",
        "document.parsed",
    ]


def test_storage_timeout_backs_off_then_parses_once(client):
    from datetime import UTC, datetime

    t0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    uploaded = _upload(client, make_text_pdf(["Northwind Sensors Limited storage retry."]))
    job_id = UUID(uploaded["job"]["id"])
    document_id = UUID(uploaded["document"]["id"])
    _pin(job_id, t0)
    store = FlakyStore(build_store(get_settings()), fail_gets=1)
    settings = get_settings()

    first = run_once(settings, now=t0, worker_id="worker-a", store=store)
    assert first.outcome == "retry_scheduled"
    assert _job(job_id).attempt == 1
    assert _job(job_id).run_after == t0 + timedelta(seconds=10)
    early = run_once(settings, now=t0 + timedelta(seconds=5), worker_id="worker-a", store=store)
    assert early.outcome == "idle"
    second = run_once(settings, now=t0 + timedelta(seconds=10), worker_id="worker-a", store=store)
    assert second.outcome == "succeeded"
    assert _job(job_id).attempt == 2
    assert _job(job_id).status == "succeeded"
    session = SessionLocal()
    try:
        pages = session.scalars(select(Page).where(Page.document_id == document_id)).all()
    finally:
        session.close()
    assert len(pages) == 1


def test_storage_timeout_fails_terminally_at_max_attempts(client):
    from datetime import UTC, datetime

    t0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    uploaded = _upload(client, make_text_pdf(["Northwind Sensors Limited storage failure."]))
    job_id = UUID(uploaded["job"]["id"])
    document_id = UUID(uploaded["document"]["id"])
    _pin(job_id, t0)
    store = FlakyStore(build_store(get_settings()), fail_gets=10)
    settings = get_settings()

    assert run_once(settings, now=t0, worker_id="worker-a", store=store).outcome == "retry_scheduled"
    assert _job(job_id).run_after == t0 + timedelta(seconds=10)
    second_at = t0 + timedelta(seconds=10)
    assert run_once(settings, now=second_at, worker_id="worker-a", store=store).outcome == "retry_scheduled"
    assert _job(job_id).attempt == 2
    assert _job(job_id).run_after == second_at + timedelta(seconds=20)
    third_at = second_at + timedelta(seconds=20)
    assert run_once(settings, now=third_at, worker_id="worker-a", store=store).outcome == "failed"
    failed = _job(job_id)
    assert failed.status == "failed"
    assert failed.attempt == 3
    assert "storage timeout" in (failed.last_error or "")
    session = SessionLocal()
    try:
        pages = session.scalars(select(Page).where(Page.document_id == document_id)).all()
        document = session.get(Document, document_id)
    finally:
        session.close()
    assert pages == []
    assert document is not None
    assert document.ingestion_status == "failed"


def test_ocr_timeout_retries_then_recovers(client, monkeypatch):
    from datetime import UTC, datetime

    t0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    calls = {"n": 0}

    class FlakyOcr:
        name = "flaky"

        def ocr_image(self, image_bytes: bytes) -> str:
            del image_bytes
            calls["n"] += 1
            if calls["n"] == 1:
                raise TimeoutError("ocr timed out")
            return "Northwind Sensors Limited recovered from the scanned page"

    monkeypatch.setattr("ipolens.parsing._image_payloads", lambda page: [b"img"])
    monkeypatch.setattr("ipolens.jobs.build_ocr", lambda enabled: FlakyOcr())
    uploaded = _upload(client, make_blank_pdf(), name="scan.pdf")
    job_id = UUID(uploaded["job"]["id"])
    document_id = UUID(uploaded["document"]["id"])
    _pin(job_id, t0)
    settings = get_settings()
    assert run_once(settings, now=t0, worker_id="worker-a").outcome == "retry_scheduled"
    assert _job(job_id).attempt == 1
    assert _job(job_id).run_after == t0 + timedelta(seconds=10)
    assert run_once(settings, now=t0 + timedelta(seconds=10), worker_id="worker-a").outcome == "succeeded"
    session = SessionLocal()
    try:
        page = session.scalar(select(Page).where(Page.document_id == document_id))
    finally:
        session.close()
    assert page is not None
    assert page.extraction_method == "ocr"
    assert "recovered" in page.text
    assert calls["n"] == 2


class FlakyProvider:
    name = "flaky"

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0
        self.inner = FakeLlmProvider()

    def propose(self, pages, missing):
        self.calls += 1
        if self.calls <= self.failures:
            raise TimeoutError("provider timed out")
        return self.inner.propose(pages, missing)

    def narrate(self, section, cards):
        return self.inner.narrate(section, cards)


def _prepare_extract(client, monkeypatch, failures: int):
    from datetime import UTC, datetime

    from ipolens.sample_prospectus import rhp_pages

    t0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    _upload(client, make_text_pdf(rhp_pages()))
    assert run_once(get_settings(), worker_id="parse").outcome == "succeeded"
    session = SessionLocal()
    try:
        extract = session.scalar(select(Job).where(Job.kind == "extract_fields", Job.status == "queued"))
        assert extract is not None
        extract.run_after = t0
        session.commit()
        job_id = extract.id
    finally:
        session.close()
    provider = FlakyProvider(failures)
    monkeypatch.setattr("ipolens.extraction.build_llm", lambda *args, **kwargs: provider)
    return t0, job_id, provider


def test_provider_timeout_on_extract_backs_off_then_recovers(client, monkeypatch):
    t0, job_id, provider = _prepare_extract(client, monkeypatch, failures=1)
    settings = get_settings()
    assert run_once(settings, now=t0, worker_id="worker-a").outcome == "retry_scheduled"
    assert _job(job_id).attempt == 1
    assert _job(job_id).run_after == t0 + timedelta(seconds=10)
    assert run_once(settings, now=t0 + timedelta(seconds=10), worker_id="worker-a").outcome == "succeeded"
    assert _job(job_id).status == "succeeded"
    assert _job(job_id).attempt == 2
    assert provider.calls >= 2
    session = SessionLocal()
    try:
        runs = session.scalars(select(ExtractionRun).where(ExtractionRun.job_id == job_id)).all()
    finally:
        session.close()
    assert len(runs) == 1


def test_provider_timeout_on_extract_fails_after_max_attempts(client, monkeypatch):
    t0, job_id, _provider = _prepare_extract(client, monkeypatch, failures=10)
    settings = get_settings()
    assert run_once(settings, now=t0, worker_id="worker-a").outcome == "retry_scheduled"
    second = t0 + timedelta(seconds=10)
    assert run_once(settings, now=second, worker_id="worker-a").outcome == "retry_scheduled"
    assert _job(job_id).run_after == second + timedelta(seconds=20)
    assert run_once(settings, now=second + timedelta(seconds=20), worker_id="worker-a").outcome == "failed"
    failed = _job(job_id)
    assert failed.status == "failed"
    assert failed.attempt == 3
    session = SessionLocal()
    try:
        runs = session.scalars(select(ExtractionRun)).all()
        document = session.scalar(select(Document))
    finally:
        session.close()
    assert runs == []
    assert document is not None
    assert document.ingestion_status == "parsed"


def test_render_storage_timeout_retries_then_writes_one_set(client):
    from datetime import UTC, datetime

    from ipolens.sample_prospectus import rhp_pages

    t0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    uploaded = _upload(client, make_text_pdf(rhp_pages()))
    deal_id = UUID(uploaded["document"]["deal_id"])
    settings = get_settings()
    for _ in range(4):
        assert run_once(settings, worker_id="prep").outcome == "succeeded"
    session = SessionLocal()
    try:
        render = session.scalar(select(Job).where(Job.kind == "render_outputs", Job.status == "queued"))
        assert render is not None
        render.run_after = t0
        session.commit()
        job_id = render.id
    finally:
        session.close()
    store = FlakyStore(build_store(settings), fail_puts=1)
    assert run_once(settings, now=t0, worker_id="worker-a", store=store).outcome == "retry_scheduled"
    assert _job(job_id).attempt == 1
    assert _job(job_id).run_after == t0 + timedelta(seconds=10)
    assert run_once(settings, now=t0 + timedelta(seconds=10), worker_id="worker-a", store=store).outcome == (
        "succeeded"
    )
    session = SessionLocal()
    try:
        artifacts = session.scalars(select(OutputArtifact).where(OutputArtifact.deal_id == deal_id)).all()
    finally:
        session.close()
    assert len(artifacts) == 3
    assert {row.kind for row in artifacts} == {"ipo_working", "ic_note", "ic_note_pdf"}


def test_ingest_fault_rolls_back_document_job_and_audit(client, monkeypatch):
    import os
    from pathlib import Path

    from ipolens.audit import record_audit

    def boom(session, **kwargs):
        if kwargs.get("action") == "job.queued":
            raise RuntimeError("injected enqueue fault")
        return record_audit(session, **kwargs)

    monkeypatch.setattr("ipolens.jobs.record_audit", boom)
    created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    assert created.status_code == 201, created.text
    deal_id = UUID(created.json()["id"])
    root = Path(os.environ["STORAGE_LOCAL_PATH"])
    before = {path.name for path in root.iterdir() if path.is_file()}
    from fastapi.testclient import TestClient

    with TestClient(client.app, raise_server_exceptions=False) as quiet:
        refused = quiet.post(
            f"/v1/deals/{deal_id}/documents",
            headers=auth_headers("analyst"),
            files={
                "file": (
                    "rhp.pdf",
                    make_text_pdf(["Northwind Sensors Limited fault page."]),
                    "application/pdf",
                )
            },
            data={"document_type": "rhp"},
        )
    assert refused.status_code == 500, refused.text
    after = {path.name for path in root.iterdir() if path.is_file()}
    assert after == before
    session = SessionLocal()
    try:
        documents = session.scalars(select(Document).where(Document.deal_id == deal_id)).all()
        jobs = session.scalars(select(Job).where(Job.deal_id == deal_id)).all()
        actions = session.scalars(
            select(AuditEvent.action).where(AuditEvent.deal_id == deal_id).order_by(AuditEvent.seq)
        ).all()
    finally:
        session.close()
    assert documents == []
    assert jobs == []
    assert list(actions) == ["deal.created"]


def test_worker_fault_rolls_back_pages_and_does_not_insert_a_dangling_job(client):
    from datetime import UTC, datetime

    t0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    uploaded = _upload(client, make_text_pdf(["Northwind Sensors Limited rollback page."]))
    job_id = UUID(uploaded["job"]["id"])
    document_id = UUID(uploaded["document"]["id"])
    deal_id = UUID(uploaded["document"]["deal_id"])
    _pin(job_id, t0)

    def fault(session, job, settings, store):
        del settings, store
        session.add(
            Page(
                document_id=document_id,
                page_number=1,
                text="partial",
                extraction_method="pdf_text",
                char_count=7,
                image_count=0,
            )
        )
        session.add(
            Job(
                deal_id=deal_id,
                kind="calculate",
                status="queued",
                max_attempts=3,
                payload={"injected": True},
                run_after=t0,
            )
        )
        session.flush()
        raise RuntimeError("injected mid-transaction fault")

    result = run_once(get_settings(), now=t0, worker_id="worker-a", handler=fault)
    assert result.outcome == "retry_scheduled"
    session = SessionLocal()
    try:
        pages = session.scalars(select(Page).where(Page.document_id == document_id)).all()
        extras = [
            row
            for row in session.scalars(select(Job).where(Job.deal_id == deal_id)).all()
            if (row.payload or {}).get("injected") is True
        ]
        job = session.get(Job, job_id)
        document = session.get(Document, document_id)
        succeeded = session.scalar(
            select(func.count())
            .select_from(AuditEvent)
            .where(AuditEvent.entity_id == job_id, AuditEvent.action == "job.succeeded")
        )
    finally:
        session.close()
    assert pages == []
    assert extras == []
    assert job is not None
    assert job.status == "queued"
    assert job.attempt == 1
    assert document is not None
    assert document.ingestion_status == "queued"
    assert succeeded == 0
    assert "job.retry_scheduled" in _actions(job_id, "job")
    assert "job.succeeded" not in _actions(job_id, "job")


def test_permanent_marker_is_not_what_a_timeout_uses():
    assert not issubclass(TimeoutError, PermanentJobError)
