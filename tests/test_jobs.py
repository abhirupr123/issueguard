from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, text

from ipolens.config import get_settings
from ipolens.db import SessionLocal
from ipolens.errors import PermanentJobError
from ipolens.jobs import claim_job, run_once
from ipolens.models import AuditEvent, Document, Job, Page
from ipolens.sample_pdf import make_text_pdf
from tests.helpers import auth_headers, deal_body

T0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def _queued_job(client, *, due_at: datetime = T0):
    created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    assert created.status_code == 201, created.text
    payload = make_text_pdf(["A page that will not be parsed by the failing handler"])
    uploaded = client.post(
        f"/v1/deals/{created.json()['id']}/documents",
        headers=auth_headers("analyst"),
        files={"file": ("rhp.pdf", payload, "application/pdf")},
        data={"document_type": "rhp"},
    )
    assert uploaded.status_code == 201, uploaded.text
    body = uploaded.json()
    # The API stamps run_after with the wall clock. Tests drive a frozen clock,
    # so the row has to be due at that clock or the worker will correctly skip it.
    session = SessionLocal()
    try:
        job = session.get(Job, UUID(body["job"]["id"]))
        assert job is not None
        job.run_after = due_at
        session.commit()
    finally:
        session.close()
    return body


def _boom(session, job, settings, store):
    del session, job, settings, store
    raise RuntimeError("parser blew up")


def _permanent(session, job, settings, store):
    del session, job, settings, store
    raise PermanentJobError("bad pdf")


def test_transient_failure_backs_off_then_fails(client):
    uploaded = _queued_job(client)
    job_id = UUID(uploaded["job"]["id"])
    settings = get_settings()

    first = run_once(settings, now=T0, worker_id="worker-a", handler=_boom)
    assert first.outcome == "retry_scheduled"
    _assert_job(job_id, status="queued", attempt=1, run_after=T0 + timedelta(seconds=10))

    early = run_once(settings, now=T0 + timedelta(seconds=5), worker_id="worker-a", handler=_boom)
    assert early.outcome == "idle"
    _assert_job(job_id, status="queued", attempt=1, run_after=T0 + timedelta(seconds=10))

    second = run_once(settings, now=T0 + timedelta(seconds=10), worker_id="worker-a", handler=_boom)
    assert second.outcome == "retry_scheduled"
    _assert_job(job_id, status="queued", attempt=2, run_after=T0 + timedelta(seconds=30))

    third = run_once(settings, now=T0 + timedelta(seconds=30), worker_id="worker-a", handler=_boom)
    assert third.outcome == "failed"
    _assert_job(job_id, status="failed", attempt=3, run_after=T0 + timedelta(seconds=30))

    session = SessionLocal()
    try:
        job = session.get(Job, job_id)
        assert job is not None
        assert "parser blew up" in (job.last_error or "")
        document = session.get(Document, UUID(uploaded["document"]["id"]))
        assert document is not None
        assert document.ingestion_status == "failed"
        actions = session.scalars(
            select(AuditEvent.action)
            .where(AuditEvent.entity_type == "job", AuditEvent.entity_id == job_id)
            .order_by(AuditEvent.seq)
        ).all()
    finally:
        session.close()
    assert list(actions) == [
        "job.queued",
        "job.running",
        "job.retry_scheduled",
        "job.running",
        "job.retry_scheduled",
        "job.running",
        "job.failed",
    ]


def test_permanent_failure_does_not_retry(client):
    uploaded = _queued_job(client)
    job_id = UUID(uploaded["job"]["id"])
    result = run_once(get_settings(), now=T0, worker_id="worker-a", handler=_permanent)
    assert result.outcome == "failed"
    _assert_job(job_id, status="failed", attempt=1, run_after=T0)
    again = run_once(get_settings(), now=T0 + timedelta(hours=1), worker_id="worker-a", handler=_permanent)
    assert again.outcome == "idle"


def test_corrupt_pdf_fails_closed_through_the_real_parser(client):
    created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    uploaded = client.post(
        f"/v1/deals/{created.json()['id']}/documents",
        headers=auth_headers("analyst"),
        files={"file": ("rhp.pdf", b"%PDF-1.4\nnot really", "application/pdf")},
        data={"document_type": "rhp"},
    )
    assert uploaded.status_code == 201, uploaded.text
    result = run_once(get_settings(), worker_id="worker-a")
    assert result.outcome == "failed"
    job = client.get(f"/v1/jobs/{uploaded.json()['job']['id']}", headers=auth_headers("analyst"))
    assert job.json()["status"] == "failed"
    assert job.json()["attempt"] == 1
    document = client.get(
        f"/v1/documents/{uploaded.json()['document']['id']}",
        headers=auth_headers("analyst"),
    )
    assert document.json()["ingestion_status"] == "failed"


def test_operator_retry_resets_a_failed_job(client):
    uploaded = _queued_job(client)
    assert run_once(get_settings(), now=T0, handler=_permanent).outcome == "failed"
    denied = client.post(
        f"/v1/jobs/{uploaded['job']['id']}/retry",
        headers=auth_headers("reviewer"),
    )
    assert denied.status_code == 403
    retried = client.post(
        f"/v1/jobs/{uploaded['job']['id']}/retry",
        headers=auth_headers("analyst"),
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "queued"
    assert retried.json()["attempt"] == 0
    conflict = client.post(
        f"/v1/jobs/{uploaded['job']['id']}/retry",
        headers=auth_headers("admin"),
    )
    assert conflict.status_code == 409
    events = client.get(
        f"/v1/deals/{uploaded['document']['deal_id']}/audit-events",
        headers=auth_headers("approver"),
    )
    actions = [event["action"] for event in events.json()["events"]]
    assert "job.retried" in actions
    assert "job.failed" in actions


def test_lost_lease_does_not_write_pages(client):
    uploaded = _queued_job(client)
    document_id = UUID(uploaded["document"]["id"])

    def steal(session, job, settings, store):
        del settings, store
        other = SessionLocal()
        try:
            row = other.get(Job, job.id)
            assert row is not None
            row.locked_by = "intruder"
            other.commit()
        finally:
            other.close()
        session.add(
            Page(
                document_id=document_id,
                page_number=1,
                text="should not stick",
                extraction_method="pdf_text",
                char_count=16,
                image_count=0,
            )
        )

    result = run_once(get_settings(), now=T0, worker_id="owner", handler=steal)
    assert result.outcome == "lost_lease"
    session = SessionLocal()
    try:
        job = session.get(Job, UUID(uploaded["job"]["id"]))
        assert job is not None
        assert job.status == "running"
        assert job.locked_by == "intruder"
        pages = session.scalars(select(Page).where(Page.document_id == document_id)).all()
        assert pages == []
    finally:
        session.close()


def test_a_second_worker_skips_a_locked_job(client):
    uploaded = _queued_job(client)
    settings = get_settings()
    owner = SessionLocal()
    rival = SessionLocal()
    try:
        rival.execute(text("SET lock_timeout = '2s'"))
        claimed = claim_job(owner, settings, now=T0, worker_id="owner")
        assert claimed is not None
        assert str(claimed.id) == uploaded["job"]["id"]
        skipped = claim_job(rival, settings, now=T0, worker_id="rival")
        assert skipped is None
    finally:
        owner.rollback()
        owner.close()
        rival.rollback()
        rival.close()


def test_unimplemented_job_kind_fails_closed(client, db):
    created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    deal_id = UUID(created.json()["id"])
    job = Job(
        deal_id=deal_id,
        kind="evaluate_policy",
        status="queued",
        max_attempts=3,
        attempt=0,
        run_after=T0,
        payload={},
    )
    db.add(job)
    db.commit()
    result = run_once(get_settings(), now=T0, worker_id="worker-a")
    assert result.outcome == "failed"
    db.expire_all()
    stored = db.get(Job, job.id)
    assert stored is not None
    assert stored.status == "failed"
    assert stored.last_error is not None
    assert "unsupported job kind" in stored.last_error


def _assert_job(job_id, *, status, attempt, run_after):
    session = SessionLocal()
    try:
        job = session.get(Job, job_id)
        assert job is not None
        assert job.status == status
        assert job.attempt == attempt
        assert job.run_after == run_after
    finally:
        session.close()
