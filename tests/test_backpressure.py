"""Queue cap at the ingest and enqueue routes.

A full queue returns 503 with Retry-After and leaves no document, job, blob,
or audit row for the refused request. A replay does not need a free slot.
"""

import os
import threading
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from ipolens.config import Settings, get_settings
from ipolens.db import SessionLocal
from ipolens.errors import QueueSaturated
from ipolens.ingestion import ingest_document
from ipolens.jobs import pending_job_count, run_once
from ipolens.models import AuditEvent, Document, Job, User
from ipolens.sample_pdf import make_text_pdf
from ipolens.sample_prospectus import rhp_pages
from ipolens.storage import build_store
from tests.helpers import auth_headers, deal_body


def _blobs() -> set[str]:
    root = Path(os.environ["STORAGE_LOCAL_PATH"])
    return {path.name for path in root.iterdir() if path.is_file()}


def _deal(client) -> str:
    created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _upload(client, deal_id: str, pages: list[str], name: str = "rhp.pdf"):
    return client.post(
        f"/v1/deals/{deal_id}/documents",
        headers=auth_headers("analyst"),
        files={"file": (name, make_text_pdf(pages), "application/pdf")},
        data={"document_type": "rhp", "source_owner": "Issuer"},
    )


def _set_cap(value: int) -> int:
    settings = get_settings()
    previous = settings.max_pending_jobs
    settings.max_pending_jobs = value
    return previous


def _restore_cap(previous: int) -> None:
    get_settings().max_pending_jobs = previous


def test_queue_settings_reject_zero():
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql+psycopg://ipolens:ipolens@localhost/ipolens", max_pending_jobs=0)
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql+psycopg://ipolens:ipolens@localhost/ipolens", worker_concurrency=0)


def test_full_queue_rejects_ingest_without_a_blob_or_a_row(client):
    deal_id = _deal(client)
    previous = _set_cap(1)
    try:
        first = _upload(client, deal_id, ["Northwind Sensors Limited keeps this page."])
        assert first.status_code == 201, first.text
        blobs = _blobs()
        documents = _count(Document)
        jobs = _count(Job)
        audits = _count(AuditEvent)
        refused = _upload(client, deal_id, ["A different prospectus page that must not be stored."])
        assert refused.status_code == 503, refused.text
        assert refused.headers["retry-after"] == str(get_settings().queue_retry_after_seconds)
        assert refused.json()["error"]["code"] == "queue_saturated"
        assert _blobs() == blobs
        assert _count(Document) == documents
        assert _count(Job) == jobs
        assert _count(AuditEvent) == audits
        replay = _upload(client, deal_id, ["Northwind Sensors Limited keeps this page."])
        assert replay.status_code == 200, replay.text
        assert replay.json()["idempotent_replay"] is True
        assert _count(Document) == documents
    finally:
        _restore_cap(previous)


def test_running_jobs_count_toward_the_cap(client):
    deal_id = _deal(client)
    previous = _set_cap(1)
    try:
        session = SessionLocal()
        try:
            session.add(
                Job(
                    deal_id=UUID(deal_id),
                    kind="render_outputs",
                    status="running",
                    max_attempts=3,
                    payload={},
                )
            )
            session.commit()
        finally:
            session.close()
        refused = _upload(client, deal_id, ["Running work already fills the only slot."])
        assert refused.status_code == 503, refused.text
        assert _count(Document) == 0
    finally:
        _restore_cap(previous)


def test_a_worker_followup_is_not_shed_and_ingest_recovers_after_drain(client):
    deal_id = _deal(client)
    previous = _set_cap(1)
    try:
        uploaded = _upload(client, deal_id, rhp_pages())
        assert uploaded.status_code == 201, uploaded.text
        held = _upload(client, deal_id, ["Held until the first document finishes."])
        assert held.status_code == 503, held.text
        parsed = run_once(get_settings(), worker_id="drain")
        assert parsed.outcome == "succeeded"
        session = SessionLocal()
        try:
            kinds = set(
                session.scalars(
                    select(Job.kind).where(Job.deal_id == UUID(deal_id), Job.status == "queued")
                ).all()
            )
        finally:
            session.close()
        assert "extract_fields" in kinds
        still = _upload(client, deal_id, ["Still held while extraction is queued."])
        assert still.status_code == 503
        for _ in range(8):
            result = run_once(get_settings(), worker_id="drain")
            if result.outcome == "idle":
                break
        else:
            raise AssertionError("pipeline did not drain")
        accepted = _upload(client, deal_id, ["Held until the first document finishes."])
        assert accepted.status_code == 201, accepted.text
    finally:
        _restore_cap(previous)


def test_enqueue_routes_reject_when_full_and_accept_after_the_slot_frees(client):
    deal_id = _deal(client)
    uploaded = _upload(client, deal_id, rhp_pages())
    assert uploaded.status_code == 201, uploaded.text
    assert run_once(get_settings(), worker_id="parse-only").outcome == "succeeded"
    session = SessionLocal()
    try:
        queued = session.scalars(select(Job).where(Job.status == "queued")).all()
        for job in queued:
            session.delete(job)
        session.commit()
    finally:
        session.close()
    document_id = uploaded.json()["document"]["id"]
    previous = _set_cap(1)
    try:
        _hold(deal_id)
        blobs = _blobs()
        jobs_before = _count(Job)
        extract = client.post(
            f"/v1/deals/{deal_id}/documents/{document_id}/extract",
            headers=auth_headers("analyst"),
        )
        calculate = client.post(f"/v1/deals/{deal_id}/calculations", headers=auth_headers("analyst"))
        policy = client.post(
            f"/v1/deals/{deal_id}/policy-evaluations",
            headers=auth_headers("analyst"),
            json={"policy_code": "sample_institutional", "policy_version": "1"},
        )
        render = client.post(f"/v1/deals/{deal_id}/renders", headers=auth_headers("analyst"))
        for response in (extract, calculate, policy, render):
            assert response.status_code == 503, response.text
            assert response.headers["retry-after"] == str(get_settings().queue_retry_after_seconds)
            assert response.json()["error"]["code"] == "queue_saturated"
        assert _blobs() == blobs
        assert _count(Job) == jobs_before
        _release_hold()
        extract = client.post(
            f"/v1/deals/{deal_id}/documents/{document_id}/extract",
            headers=auth_headers("analyst"),
        )
        assert extract.status_code == 202, extract.text
    finally:
        _restore_cap(previous)


def test_retry_is_refused_without_changing_the_failed_job(client):
    deal_id = _deal(client)
    uploaded = _upload(client, deal_id, ["Northwind Sensors Limited retry page."])
    assert uploaded.status_code == 201, uploaded.text
    job_id = uploaded.json()["job"]["id"]

    def _permanent(session, job, settings, store):
        del session, job, settings, store
        from ipolens.errors import PermanentJobError

        raise PermanentJobError("bad pdf")

    assert run_once(get_settings(), handler=_permanent).outcome == "failed"
    previous = _set_cap(1)
    try:
        _hold(deal_id)
        audits = _count(AuditEvent)
        refused = client.post(f"/v1/jobs/{job_id}/retry", headers=auth_headers("analyst"))
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"]["code"] == "queue_saturated"
        assert _count(AuditEvent) == audits
        job = client.get(f"/v1/jobs/{job_id}", headers=auth_headers("analyst"))
        assert job.json()["status"] == "failed"
        assert job.json()["attempt"] == 1
        _release_hold()
        retried = client.post(f"/v1/jobs/{job_id}/retry", headers=auth_headers("analyst"))
        assert retried.status_code == 200, retried.text
        assert retried.json()["status"] == "queued"
        assert retried.json()["attempt"] == 0
    finally:
        _restore_cap(previous)


def test_a_correction_rolls_back_when_the_followup_cannot_be_queued(client):
    deal_id = _deal(client)
    uploaded = _upload(client, deal_id, rhp_pages())
    assert uploaded.status_code == 201, uploaded.text
    for _ in range(8):
        if run_once(get_settings(), worker_id="correct").outcome == "idle":
            break
    fields = client.get(f"/v1/deals/{deal_id}/fields", headers=auth_headers("reviewer"))
    assert fields.status_code == 200, fields.text
    field = next(row for row in fields.json() if row["field_name"] == "price_band_lower")
    previous = _set_cap(1)
    try:
        _hold(deal_id)
        before_fields = _count_fields(deal_id)
        refused = client.post(
            f"/v1/deals/{deal_id}/fields/{field['id']}/corrections",
            headers=auth_headers("reviewer"),
            json={"reason": "issuer restated the band", "value_numeric": "1"},
        )
        assert refused.status_code == 503, refused.text
        assert _count_fields(deal_id) == before_fields
        current = client.get(
            f"/v1/deals/{deal_id}/fields/{field['id']}",
            headers=auth_headers("reviewer"),
        )
        assert current.status_code == 200, current.text
        assert current.json()["is_current"] is True
        assert current.json()["value_numeric"] == field["value_numeric"]
    finally:
        _restore_cap(previous)


def test_one_free_slot_admits_exactly_one_concurrent_ingest(client):
    deal_id = _deal(client)
    previous = _set_cap(1)
    try:
        session = SessionLocal()
        try:
            user = session.scalar(select(User).where(User.role == "analyst"))
            assert user is not None
            user_id = user.id
        finally:
            session.close()
        settings = get_settings()
        store = build_store(settings)
        barrier = threading.Barrier(6)
        outcomes: list[str] = []
        lock = threading.Lock()

        def attempt(index: int) -> None:
            barrier.wait(timeout=5)
            local = SessionLocal()
            try:
                actor = local.get(User, user_id)
                assert actor is not None
                from ipolens.models import Deal

                deal = local.get(Deal, UUID(deal_id))
                assert deal is not None
                ingest_document(
                    local,
                    deal=deal,
                    user=actor,
                    filename=f"race-{index}.pdf",
                    data=make_text_pdf([f"Race page {index} for Northwind Sensors Limited."]),
                    document_type="rhp",
                    confidentiality="internal",
                    source_owner="Issuer",
                    source_retrieved_at=None,
                    version_date=None,
                    settings=settings,
                    store=store,
                    request_id=f"race-{index}",
                )
                result = "ok"
            except QueueSaturated:
                local.rollback()
                result = "full"
            finally:
                local.close()
            with lock:
                outcomes.append(result)

        threads = [threading.Thread(target=attempt, args=(index,)) for index in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert outcomes.count("ok") == 1
        assert outcomes.count("full") == 5
        assert _count(Document) == 1
        session = SessionLocal()
        try:
            assert pending_job_count(session) == 1
        finally:
            session.close()
    finally:
        _restore_cap(previous)


def _hold(deal_id: str) -> None:
    """A running row fills the cap without looking like an already-queued follow-up."""
    session = SessionLocal()
    try:
        session.add(
            Job(
                deal_id=UUID(deal_id),
                kind="calculate",
                status="running",
                max_attempts=3,
                payload={"hold": True},
                locked_by="hold",
            )
        )
        session.commit()
    finally:
        session.close()


def _release_hold() -> None:
    session = SessionLocal()
    try:
        held = session.scalars(select(Job).where(Job.locked_by == "hold")).all()
        for job in held:
            session.delete(job)
        session.commit()
    finally:
        session.close()


def _count(model: type) -> int:
    session = SessionLocal()
    try:
        return int(session.scalar(select(func.count()).select_from(model)) or 0)
    finally:
        session.close()


def _count_fields(deal_id: str) -> int:
    from ipolens.models import ExtractedField

    session = SessionLocal()
    try:
        return int(
            session.scalar(
                select(func.count())
                .select_from(ExtractedField)
                .where(ExtractedField.deal_id == UUID(deal_id))
            )
            or 0
        )
    finally:
        session.close()
