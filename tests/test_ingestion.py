import hashlib
from pathlib import Path

from sqlalchemy import func, select

from ipolens.config import get_settings
from ipolens.db import SessionLocal
from ipolens.jobs import run_once
from ipolens.models import Approval, Calculation, Document, Job, Page, PolicyCheck
from ipolens.sample_pdf import make_blank_pdf, make_text_pdf
from tests.helpers import auth_headers, deal_body


def _deal(client, **overrides):
    response = client.post("/v1/deals", json=deal_body(**overrides), headers=auth_headers("analyst"))
    assert response.status_code == 201, response.text
    return response.json()


def _upload(client, deal_id, payload, **fields):
    data = {"document_type": "rhp", "source_owner": "Issuer"}
    data.update(fields)
    return client.post(
        f"/v1/deals/{deal_id}/documents",
        headers=auth_headers("analyst"),
        files={"file": ("rhp.pdf", payload, "application/pdf")},
        data=data,
    )


def test_upload_parses_pages_and_reupload_does_not_reprocess(client):
    deal = _deal(client)
    payload = make_text_pdf(
        [
            "Northwind Sensors Limited",
            "Anchor allocation is described on this page.",
        ]
    )
    first = _upload(client, deal["id"], payload)
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["idempotent_replay"] is False
    assert body["document"]["sha256"] == hashlib.sha256(payload).hexdigest()
    assert body["document"]["storage_uri"].endswith(body["document"]["sha256"])
    assert body["document"]["version"] == 1
    assert body["document"]["is_current"] is True
    assert body["document"]["usable_as_evidence"] is True
    assert body["document"]["source_rank"] == 1
    assert body["document"]["ingestion_status"] == "queued"
    assert body["job"]["status"] == "queued"

    second = _upload(client, deal["id"], payload)
    assert second.status_code == 200, second.text
    replay = second.json()
    assert replay["idempotent_replay"] is True
    assert replay["document"]["id"] == body["document"]["id"]
    assert replay["job"]["id"] == body["job"]["id"]

    result = run_once(get_settings(), worker_id="pytest-worker")
    assert result.outcome == "succeeded"
    assert str(result.job_id) == body["job"]["id"]

    # The same bytes must not enqueue another parse even after success.
    third = _upload(client, deal["id"], payload)
    assert third.status_code == 200
    assert third.json()["job"]["id"] == body["job"]["id"]

    pages = client.get(
        f"/v1/documents/{body['document']['id']}/pages",
        headers=auth_headers("approver"),
    )
    assert pages.status_code == 200
    listed = pages.json()["pages"]
    assert [item["page_number"] for item in listed] == [1, 2]
    assert listed[0]["extraction_method"] == "pdf_text"
    assert "Northwind Sensors" in listed[0]["text"]
    assert "Anchor allocation" in listed[1]["text"]

    job = client.get(f"/v1/jobs/{body['job']['id']}", headers=auth_headers("reviewer"))
    assert job.status_code == 200
    assert job.json()["status"] == "succeeded"
    assert job.json()["attempt"] == 1

    document = client.get(
        f"/v1/documents/{body['document']['id']}",
        headers=auth_headers("reviewer"),
    )
    assert document.json()["ingestion_status"] == "parsed"
    assert document.json()["page_count"] == 2

    events = client.get(
        f"/v1/deals/{deal['id']}/audit-events",
        headers=auth_headers("approver"),
    )
    actions = [event["action"] for event in events.json()["events"]]
    assert actions.count("document.created") == 1
    assert actions.count("job.queued") == 2
    assert "job.running" in actions
    assert "job.succeeded" in actions
    assert "document.parsing" in actions
    assert "document.parsed" in actions
    assert actions.count("document.ingest.idempotent_replay") == 2
    for event in events.json()["events"]:
        if event["action"] == "job.succeeded":
            assert event["actor_type"] == "system"
            assert event["actor_id"] is None
        if event["action"] == "document.created":
            assert event["actor_type"] == "user"
            assert event["actor_role"] == "analyst"
            assert event["request_id"]

    session = SessionLocal()
    try:
        assert session.scalar(select(func.count()).select_from(Job)) == 2
        assert session.scalar(select(func.count()).select_from(Page)) == 2
        assert session.scalar(select(func.count()).select_from(Approval)) == 0
        assert session.scalar(select(func.count()).select_from(PolicyCheck)) == 0
        assert session.scalar(select(func.count()).select_from(Calculation)) == 0
    finally:
        session.close()


def _blob_names() -> set[str]:
    root = Path(get_settings().storage_local_path)
    return {path.name for path in root.iterdir() if path.is_file()}


def test_a_new_checksum_is_a_new_version_and_does_not_copy_the_blob(client):
    deal = _deal(client)
    first_pdf = make_text_pdf(["Version one of the RHP"])
    second_pdf = make_text_pdf(["Version two of the RHP, different bytes"])
    before = _blob_names()
    first = _upload(client, deal["id"], first_pdf)
    second = _upload(client, deal["id"], second_pdf)
    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["document"]["version"] == 2
    assert second.json()["document"]["is_current"] is True
    assert first.json()["document"]["id"] != second.json()["document"]["id"]

    session = SessionLocal()
    try:
        older = session.get(Document, first.json()["document"]["id"])
        assert older is not None
        assert older.is_current is False
        assert str(older.superseded_by) == second.json()["document"]["id"]
        assert session.scalar(select(func.count()).select_from(Job)) == 2
    finally:
        session.close()

    created = _blob_names() - before
    assert created == {
        hashlib.sha256(first_pdf).hexdigest(),
        hashlib.sha256(second_pdf).hexdigest(),
    }


def test_same_bytes_on_two_deals_share_one_blob(client):
    payload = make_text_pdf(["Shared prospectus bytes"])
    before = _blob_names()
    first = _upload(client, _deal(client)["id"], payload)
    second = _upload(client, _deal(client, reference_code="OTHER")["id"], payload)
    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["document"]["id"] != second.json()["document"]["id"]
    assert first.json()["document"]["sha256"] == second.json()["document"]["sha256"]
    assert _blob_names() - before == {hashlib.sha256(payload).hexdigest()}


def test_market_snapshot_requires_a_retrieval_time(client):
    deal = _deal(client)
    payload = make_text_pdf(["NSE snapshot"])
    missing = _upload(client, deal["id"], payload, document_type="exchange_snapshot")
    assert missing.status_code == 400
    assert "source_retrieved_at" in missing.json()["error"]["message"]
    stored = _upload(
        client,
        deal["id"],
        payload,
        document_type="exchange_snapshot",
        source_retrieved_at="2026-10-12T09:30:00+05:30",
    )
    assert stored.status_code == 201, stored.text
    assert stored.json()["document"]["source_retrieved_at"].startswith("2026-10-12T09:30:00")
    assert stored.json()["document"]["source_rank"] == 2


def test_prior_note_is_not_evidence(client):
    deal = _deal(client)
    response = _upload(client, deal["id"], make_text_pdf(["Old IC note"]), document_type="prior_note")
    assert response.status_code == 201, response.text
    document = response.json()["document"]
    assert document["usable_as_evidence"] is False
    assert document["source_rank"] == 8


def test_blank_pdf_is_parsed_as_no_text(client):
    deal = _deal(client)
    response = _upload(client, deal["id"], make_blank_pdf(), document_type="policy")
    assert response.status_code == 201, response.text
    assert run_once(get_settings()).outcome == "succeeded"
    pages = client.get(
        f"/v1/documents/{response.json()['document']['id']}/pages",
        headers=auth_headers("analyst"),
    )
    assert pages.json()["pages"][0]["extraction_method"] == "no_text"
    assert pages.json()["pages"][0]["text"] == ""


def test_rejects_non_pdf_and_empty_files(client):
    deal = _deal(client)
    empty = client.post(
        f"/v1/deals/{deal['id']}/documents",
        headers=auth_headers("admin"),
        files={"file": ("empty.pdf", b"", "application/pdf")},
        data={"document_type": "rhp"},
    )
    assert empty.status_code == 400
    other = client.post(
        f"/v1/deals/{deal['id']}/documents",
        headers=auth_headers("admin"),
        files={"file": ("notes.txt", b"not a pdf", "text/plain")},
        data={"document_type": "rhp"},
    )
    assert other.status_code == 415
