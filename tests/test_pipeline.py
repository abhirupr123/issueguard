"""Extraction and calculation through the queue, using a generated prospectus."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select

from ipolens.calc_job import resolve_facts
from ipolens.config import get_settings
from ipolens.db import SessionLocal
from ipolens.field_schema import fact_key
from ipolens.jobs import run_once
from ipolens.models import Approval, Document, ExtractedField, PolicyCheck
from ipolens.sample_pdf import make_text_pdf
from ipolens.sample_prospectus import conflicting_price_page, long_rhp_pages, rhp_pages
from tests.helpers import auth_headers, deal_body


def _drain() -> list[str]:
    outcomes: list[str] = []
    for _ in range(8):
        result = run_once(get_settings(), worker_id="pytest-pipeline")
        outcomes.append(result.outcome)
        if result.outcome == "idle":
            return outcomes
    raise AssertionError(outcomes)


def _deal(client) -> str:
    response = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _upload(client, deal_id: str, pages: list[str], document_type: str = "rhp"):
    payload = make_text_pdf(pages)
    return client.post(
        f"/v1/deals/{deal_id}/documents",
        headers=auth_headers("analyst"),
        files={"file": ("prospectus.pdf", payload, "application/pdf")},
        data={"document_type": document_type, "source_owner": "Issuer"},
    )


def _calc_map(client, deal_id: str) -> dict[tuple[str, str | None], dict]:
    response = client.get(
        f"/v1/deals/{deal_id}/calculations",
        headers=auth_headers("approver"),
    )
    assert response.status_code == 200, response.text
    return {(item["formula_id"], item["period"]): item for item in response.json()}


def test_queue_extracts_citations_and_calculates_without_running_policy(client):
    deal_id = _deal(client)
    uploaded = _upload(client, deal_id, rhp_pages())
    assert uploaded.status_code == 201, uploaded.text
    document_id = uploaded.json()["document"]["id"]
    outcomes = _drain()
    assert outcomes == ["succeeded", "succeeded", "succeeded", "idle"]

    denied = client.post(
        f"/v1/deals/{deal_id}/documents/{document_id}/extract",
        headers=auth_headers("reviewer"),
    )
    assert denied.status_code == 403
    replay = client.post(
        f"/v1/deals/{deal_id}/documents/{document_id}/extract",
        headers=auth_headers("analyst"),
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["idempotent_replay"] is True

    fields = client.get(f"/v1/deals/{deal_id}/fields", headers=auth_headers("reviewer"))
    assert fields.status_code == 200, fields.text
    rows = fields.json()
    pages = client.get(
        f"/v1/documents/{document_id}/pages",
        headers=auth_headers("reviewer"),
    ).json()["pages"]
    page_text = {page["page_number"]: page["text"] for page in pages}
    by_name = {}
    for row in rows:
        assert row["validation_status"] == "valid"
        assert row["schema_version"] == "ipo-note-1"
        quoted = page_text[row["citation_page_number"]]
        assert quoted[row["span_start"] : row["span_end"]] == row["citation_excerpt"]
        by_name[(row["field_name"], row["period"], row["entity_label"])] = row
    assert by_name[("price_band_lower", None, None)]["value_numeric"] == "320.000000"
    assert by_name[("issue_size", None, None)]["stated_scale"] == "crore"
    assert by_name[("issue_size", None, None)]["value_numeric"] == "12000000000.000000"
    assert by_name[("revenue", "FY2024", None)]["extraction_method"] == "table"
    risk = by_name[("key_risk_factor", None, "Customer concentration could reduce revenue.")]
    assert risk["extraction_method"] == "llm"
    assert risk["llm_provider"] == "fake"
    assert risk["citation_excerpt"] == "Customer concentration could reduce revenue."

    calcs = _calc_map(client, deal_id)
    lower = calcs[("post_issue_mcap_lower", "post-issue")]
    assert lower["exception_status"] == "none"
    assert lower["result_numeric"] == "24000000000.000000"
    assert lower["formula_id"] == "post_issue_mcap_lower"
    assert lower["formula_version"] == "1"
    assert lower["input_fields"]
    field_ids = {row["id"] for row in rows}
    assert {item["field_id"] for item in lower["input_fields"]} <= field_ids
    assert calcs[("pe_upper", "FY2024")]["result_numeric"] == "42.125000"
    assert calcs[("revenue_cagr_3y", "FY2022-FY2024")]["result_numeric"] == "25.000000"
    assert calcs[("pat_cagr_3y", "FY2022-FY2024")]["result_numeric"] == "54.919334"
    assert calcs[("post_issue_free_float_pct", "post-issue")]["result_numeric"] == "46.666667"
    assert calcs[("promoter_dilution_pp", "post-issue")]["result_numeric"] == "26.670000"
    assert calcs[("fresh_issue_share_pct", "issue")]["result_numeric"] == "66.666667"
    assert calcs[("pe_premium_to_peer_median_lower", "FY2024")]["result_numeric"] == "45.454545"

    field_count = len(rows)
    assert _drain() == ["idle"]
    again = client.get(f"/v1/deals/{deal_id}/fields", headers=auth_headers("analyst"))
    assert len(again.json()) == field_count

    conflict = _upload(client, deal_id, [conflicting_price_page()], document_type="issuer_filing")
    assert conflict.status_code == 201, conflict.text
    assert _drain() == ["succeeded", "succeeded", "succeeded", "idle"]
    current = client.get(f"/v1/deals/{deal_id}/fields", headers=auth_headers("reviewer")).json()
    lowers = [row for row in current if row["field_name"] == "price_band_lower"]
    assert sorted(row["value_numeric"] for row in lowers) == ["300.000000", "320.000000"]
    assert {row["validation_status"] for row in lowers} == {"conflict"}
    exceptions = client.get(
        f"/v1/deals/{deal_id}/exceptions",
        headers=auth_headers("approver"),
    )
    assert exceptions.status_code == 200
    conflicts = [item for item in exceptions.json() if item["kind"] == "conflict"]
    assert len(conflicts) == 1
    assert conflicts[0]["status"] == "open"
    assert len(conflicts[0]["details"]["candidates"]) == 2
    blocked = _calc_map(client, deal_id)[("post_issue_mcap_lower", "post-issue")]
    assert blocked["exception_status"] == "blocked"
    assert blocked["result_numeric"] is None
    assert "conflict" in blocked["blocked_reason"]
    # The upper price was the same in both documents, so that result still stands.
    assert _calc_map(client, deal_id)[("post_issue_mcap_upper", "post-issue")]["result_numeric"] == (
        "25275000000.000000"
    )

    pack = client.get("/v1/policy-packs/sample-institutional", headers=auth_headers("reviewer"))
    assert pack.status_code == 200, pack.text
    assert pack.json()["evaluated"] is False
    assert pack.json()["code"] == "sample_institutional"
    assert "HOLDING_LIMIT_PCT" in [rule["id"] for rule in pack.json()["rules"]]

    session = SessionLocal()
    try:
        assert session.scalar(select(func.count()).select_from(PolicyCheck)) == 0
        assert session.scalar(select(func.count()).select_from(Approval)) == 0
    finally:
        session.close()

    events = client.get(f"/v1/deals/{deal_id}/audit-events", headers=auth_headers("approver"))
    actions = [event["action"] for event in events.json()["events"]]
    assert "extraction.completed" in actions
    assert "calculation.completed" in actions
    assert "exception.opened" in actions


def test_sources_inside_tolerance_stay_valid_and_the_better_rank_is_used(client, db):
    deal_id = _deal(client)
    first = _upload(client, deal_id, ["Price band: INR 320 to INR 337 per share"])
    assert first.status_code == 201, first.text
    assert _drain()[-1] == "idle"
    second = _upload(
        client,
        deal_id,
        ["Price band: INR 320.20 to INR 337 per share"],
        document_type="issuer_filing",
    )
    assert second.status_code == 201, second.text
    assert _drain()[-1] == "idle"
    fields = client.get(f"/v1/deals/{deal_id}/fields", headers=auth_headers("reviewer")).json()
    lowers = [row for row in fields if row["field_name"] == "price_band_lower"]
    assert len(lowers) == 2
    assert {row["validation_status"] for row in lowers} == {"valid"}
    exceptions = client.get(f"/v1/deals/{deal_id}/exceptions", headers=auth_headers("reviewer")).json()
    assert [item for item in exceptions if item["kind"] == "conflict"] == []
    stored = list(db.scalars(select(ExtractedField).where(ExtractedField.deal_id == UUID(deal_id))).all())
    documents = {
        document.id: document
        for document in db.scalars(select(Document).where(Document.deal_id == UUID(deal_id))).all()
    }
    facts = resolve_facts([row for row in stored if row.is_current], documents)
    chosen = facts[fact_key("price_band_lower")]
    assert chosen.status == "usable"
    assert chosen.numeric == Decimal("320.000000")
    assert len(chosen.field_ids) == 2


def test_a_long_prospectus_finishes_and_its_citations_verify(client):
    pages = long_rhp_pages()
    assert len(pages) >= 500
    assert sum(len(page) for page in pages) > 80_000
    deal_id = _deal(client)
    uploaded = _upload(client, deal_id, pages)
    assert uploaded.status_code == 201, uploaded.text
    document_id = uploaded.json()["document"]["id"]
    assert _drain() == ["succeeded", "succeeded", "succeeded", "idle"]

    fields = client.get(f"/v1/deals/{deal_id}/fields", headers=auth_headers("reviewer"))
    assert fields.status_code == 200, fields.text
    rows = fields.json()
    stored_pages = client.get(
        f"/v1/documents/{document_id}/pages",
        headers=auth_headers("reviewer"),
    ).json()["pages"]
    assert len(stored_pages) == len(pages)
    page_text = {page["page_number"]: page["text"] for page in stored_pages}
    by_name = {}
    for row in rows:
        assert row["validation_status"] == "valid"
        quoted = page_text[row["citation_page_number"]]
        assert quoted[row["span_start"] : row["span_end"]] == row["citation_excerpt"]
        by_name[(row["field_name"], row["period"], row["entity_label"])] = row
    assert by_name[("price_band_lower", None, None)]["citation_page_number"] == 2
    assert by_name[("pre_issue_shares", None, None)]["citation_page_number"] == 8
    assert by_name[("revenue", "FY2024", None)]["citation_page_number"] == 40
    assert by_name[("revenue", "FY2024", None)]["extraction_method"] == "table"
    risk = by_name[("key_risk_factor", None, "Customer concentration could reduce revenue.")]
    assert risk["citation_page_number"] == 500
    assert risk["extraction_method"] == "llm"
    assert risk["citation_excerpt"] == "Customer concentration could reduce revenue."
    assert "credit_rating" not in {row["field_name"] for row in rows}

    exceptions = client.get(f"/v1/deals/{deal_id}/exceptions", headers=auth_headers("approver")).json()
    missing = [item for item in exceptions if item["kind"] == "missing_field"]
    assert [item["details"]["field_name"] for item in missing] == ["credit_rating"]
    assert missing[0]["status"] == "open"
    assert _calc_map(client, deal_id)[("post_issue_mcap_lower", "post-issue")]["result_numeric"] == (
        "24000000000.000000"
    )
