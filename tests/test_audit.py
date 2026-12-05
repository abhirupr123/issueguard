from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from ipolens.db import Base
from ipolens.models import (
    Approval,
    AuditEvent,
    Calculation,
    Deal,
    Document,
    ExceptionReport,
    ExtractedField,
    OutputArtifact,
    Page,
    PolicyCheck,
    User,
    utcnow,
)
from ipolens.sample_pdf import make_text_pdf
from tests.helpers import auth_headers, deal_body


def test_audit_rows_cannot_be_updated_or_deleted(client, db):
    created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    assert created.status_code == 201
    event_id = db.scalar(select(AuditEvent.id).limit(1))
    assert event_id is not None
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text("UPDATE audit_events SET action = 'tamper' WHERE id = :id"), {"id": event_id})
        db.commit()
    db.rollback()
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text("DELETE FROM audit_events WHERE id = :id"), {"id": event_id})
        db.commit()
    db.rollback()
    still = db.get(AuditEvent, event_id)
    assert still is not None
    assert still.action == "deal.created"


def test_model_columns_match_the_migration(db):
    del db
    from ipolens.db import get_engine

    inspector = inspect(get_engine())
    for table in Base.metadata.sorted_tables:
        database_columns = {column["name"] for column in inspector.get_columns(table.name)}
        model_columns = {column.name for column in table.columns}
        assert database_columns == model_columns, table.name


def test_sample_institutional_policy_names_seven_rules():
    from ipolens.policies import load_sample_policy

    pack = load_sample_policy()
    assert pack.code == "sample_institutional"
    assert pack.name == "Sample institutional policy"
    codes = [rule.id for rule in pack.rules]
    assert codes == [
        "RATING_FLOOR",
        "POST_ISSUE_MCAP_MIN",
        "PROFITABILITY_YEARS",
        "FREE_FLOAT_MIN_PCT",
        "HOLDING_LIMIT_PCT",
        "GROUP_CONCENTRATION_MAX",
        "STOP_LOSS_PCT",
    ]
    assert "BANK" not in "".join(codes)
    assert all(rule.threshold for rule in pack.rules)


def test_pipeline_tables_round_trip_and_approvals_need_a_human(client, db):
    created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    deal_id = UUID(created.json()["id"])
    analyst = db.scalar(select(User).where(User.role == "analyst"))
    assert analyst is not None
    payload = make_text_pdf(["Cited page"])
    uploaded = client.post(
        f"/v1/deals/{deal_id}/documents",
        headers=auth_headers("analyst"),
        files={"file": ("policy.pdf", payload, "application/pdf")},
        data={"document_type": "policy"},
    )
    document = db.get(Document, UUID(uploaded.json()["document"]["id"]))
    assert document is not None
    page = Page(
        document_id=document.id,
        page_number=1,
        text="Minimum rating BBB-",
        extraction_method="pdf_text",
        char_count=19,
        image_count=0,
    )
    db.add(page)
    db.flush()
    field = ExtractedField(
        deal_id=deal_id,
        document_id=document.id,
        page_id=page.id,
        field_name="credit_rating",
        value_text="BBB-",
        unit="rating",
        period="current",
        confidence=Decimal("0.9100"),
        validation_status="unvalidated",
        citation_page_number=1,
        citation_bbox={"x0": 72, "y0": 700, "x1": 180, "y1": 720},
        span_start=0,
        span_end=3,
        citation_excerpt="BBB-",
        extractor="llm",
        llm_provider=None,
    )
    calculation = Calculation(
        deal_id=deal_id,
        metric="post_issue_mcap",
        result_numeric=Decimal("2000.000000"),
        formula="price * shares / 10000000",
        formula_id="round_trip",
        formula_version="0",
        inputs={"price": "100"},
        unit="INR crore",
        period="post-issue",
        exception_status="none",
        engine_version="0",
    )
    policy = PolicyCheck(
        deal_id=deal_id,
        rule_code="RATING_FLOOR",
        policy_clause="Minimum accepted rating is BBB- with a stable outlook.",
        policy_version="redacted-extract",
        threshold_text="BBB- stable",
        actual_value_text=None,
        status="blocked",
    )
    db.add_all([field, calculation, policy])
    db.flush()
    exception = ExceptionReport(
        deal_id=deal_id,
        kind="missing_field",
        severity="critical",
        status="open",
        summary="Post-issue free float was not found.",
        details={"field": "free_float"},
        related_document_id=document.id,
    )
    output = OutputArtifact(
        deal_id=deal_id,
        kind="ic_note",
        version=1,
        status="draft",
        content_labels={"executive_summary": "narrative"},
        created_by=analyst.id,
    )
    approval = Approval(deal_id=deal_id, decision="pending")
    db.add_all([exception, output, approval])
    db.commit()

    db.expire_all()
    stored_calc = db.scalar(select(Calculation).where(Calculation.deal_id == deal_id))
    assert stored_calc is not None
    assert stored_calc.result_numeric == Decimal("2000.000000")
    stored_field = db.scalar(select(ExtractedField).where(ExtractedField.deal_id == deal_id))
    assert stored_field is not None
    assert stored_field.citation_bbox["x0"] == 72
    assert stored_field.span_end == 3
    assert db.get(Approval, approval.id).decision == "pending"

    illegal = Approval(
        deal_id=deal_id,
        decision="approved",
        approver_id=None,
        decided_at=None,
    )
    db.add(illegal)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # A decided row is allowed only when it names the person and the time.
    legal = Approval(
        deal_id=deal_id,
        decision="approved",
        approver_id=analyst.id,
        decided_at=datetime(2026, 12, 4, 15, 0, tzinfo=UTC),
        comment="Reviewed the cited working.",
    )
    db.add(legal)
    db.commit()
    assert db.get(Approval, legal.id).approver_id == analyst.id


def test_non_evidence_flag_is_enforced_by_the_database(client, db):
    created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    deal = db.get(Deal, UUID(created.json()["id"]))
    analyst = db.scalar(select(User).where(User.role == "analyst"))
    assert deal is not None and analyst is not None
    document = Document(
        deal_id=deal.id,
        document_type="template",
        filename="working.xlsx.pdf",
        content_type="application/pdf",
        sha256="b" * 64,
        version=1,
        is_current=True,
        usable_as_evidence=True,
        source_rank=9,
        confidentiality="internal",
        storage_key="b" * 64,
        storage_uri="local://" + ("b" * 64),
        byte_size=12,
        ingestion_status="queued",
        created_by=analyst.id,
        created_at=utcnow(),
    )
    db.add(document)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
