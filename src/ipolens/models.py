"""Relational model for the whole IPO-working pipeline.

Milestone 1 writes deals, documents, pages, jobs, users, and audit events.
The other tables are created now so later milestones add behavior, not a
redesign. Money-like values are Numeric. Status values are strings with
check constraints so a new status is a migration we can read, not a Postgres
enum that is painful to alter.

audit_events has no updated_at on purpose. A trigger rejects UPDATE and DELETE.
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from ipolens.db import Base


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id() -> uuid.UUID:
    return uuid.uuid4()


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("email", name="uq_users_email"),
        UniqueConstraint("api_key_hash", name="uq_users_api_key_hash"),
        CheckConstraint(
            "role IN ('admin', 'analyst', 'reviewer', 'approver')",
            name="ck_users_role",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    api_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    api_key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Deal(Base):
    """One IPO case. The issuer is whoever the analyst is reviewing."""

    __tablename__ = "deals"
    __table_args__ = (
        CheckConstraint("issue_type IN ('mainboard', 'sme')", name="ck_deals_issue_type"),
        CheckConstraint("status IN ('open', 'in_review', 'closed')", name="ck_deals_status"),
        CheckConstraint(
            "confidentiality IN ('public', 'internal', 'confidential', 'restricted')",
            name="ck_deals_confidentiality",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(300), nullable=False)
    issuer_name: Mapped[str] = mapped_column(String(300), nullable=False)
    issue_type: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    confidentiality: Mapped[str] = mapped_column(String(32), nullable=False)
    reference_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("deal_id", "sha256", name="uq_documents_deal_sha256"),
        UniqueConstraint("deal_id", "document_type", "version", name="uq_documents_deal_type_version"),
        CheckConstraint("version >= 1", name="ck_documents_version"),
        CheckConstraint("byte_size > 0", name="ck_documents_byte_size"),
        CheckConstraint("sha256 ~ '^[a-f0-9]{64}$'", name="ck_documents_sha256"),
        CheckConstraint("storage_key ~ '^[a-f0-9]{64}$'", name="ck_documents_storage_key"),
        CheckConstraint(
            "document_type IN ('rhp', 'exchange_snapshot', 'issuer_filing', 'anchor', "
            "'policy', 'public_snapshot', 'exposure_summary', 'template', 'prior_note', 'other')",
            name="ck_documents_type",
        ),
        CheckConstraint(
            "confidentiality IN ('public', 'internal', 'confidential', 'restricted')",
            name="ck_documents_confidentiality",
        ),
        CheckConstraint(
            "ingestion_status IN ('queued', 'parsing', 'parsed', 'failed')",
            name="ck_documents_ingestion_status",
        ),
        CheckConstraint(
            "document_type NOT IN ('exchange_snapshot', 'public_snapshot') "
            "OR source_retrieved_at IS NOT NULL",
            name="ck_documents_snapshot_timestamp",
        ),
        CheckConstraint(
            "document_type NOT IN ('template', 'prior_note', 'other') OR usable_as_evidence = false",
            name="ck_documents_non_evidence",
        ),
        CheckConstraint("page_count IS NULL OR page_count >= 0", name="ck_documents_page_count"),
        CheckConstraint("source_rank >= 1", name="ck_documents_source_rank"),
        Index(
            "uq_documents_one_current",
            "deal_id",
            "document_type",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    document_type: Mapped[str] = mapped_column(String(40), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    version_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    usable_as_evidence: Mapped[bool] = mapped_column(Boolean, nullable=False)
    source_rank: Mapped[int] = mapped_column(Integer, nullable=False)
    confidentiality: Mapped[str] = mapped_column(String(32), nullable=False)
    source_owner: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_retrieved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    storage_key: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_uri: Mapped[str] = mapped_column(String(500), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    ingestion_status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id"), nullable=True
    )
    created_by: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Page(Base):
    __tablename__ = "pages"
    __table_args__ = (
        UniqueConstraint("document_id", "page_number", name="uq_pages_document_page"),
        CheckConstraint("page_number >= 1", name="ck_pages_number"),
        CheckConstraint("char_count >= 0", name="ck_pages_char_count"),
        CheckConstraint("image_count >= 0", name="ck_pages_image_count"),
        CheckConstraint(
            "extraction_method IN ('pdf_text', 'ocr', 'no_text', 'tabular')",
            name="ck_pages_method",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id"), nullable=False
    )
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    extraction_method: Mapped[str] = mapped_column(String(16), nullable=False)
    ocr_engine: Mapped[str | None] = mapped_column(String(32), nullable=True)
    char_count: Mapped[int] = mapped_column(Integer, nullable=False)
    image_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    width: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    height: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Job(Base):
    """Current state of one unit of background work.

    History of the state machine lives in audit_events. This row is only the
    latest state, which is why an operator retry may reset `attempt`.
    """

    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('parse_document', 'extract_fields', 'calculate', 'evaluate_policy', 'render_outputs')",
            name="ck_jobs_kind",
        ),
        CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')",
            name="ck_jobs_status",
        ),
        CheckConstraint("attempt >= 0", name="ck_jobs_attempt"),
        CheckConstraint("max_attempts >= 1", name="ck_jobs_max_attempts"),
        CheckConstraint(
            "kind <> 'parse_document' OR document_id IS NOT NULL",
            name="ck_jobs_parse_has_document",
        ),
        Index(
            "ix_jobs_claimable",
            "run_after",
            "created_at",
            postgresql_where=text("status = 'queued'"),
        ),
        Index("ix_jobs_document_id", "document_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    locked_by: Mapped[str | None] = mapped_column(String(200), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enqueued_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ExtractedField(Base):
    """A cited fact. Later milestones insert these. Nothing fabricates one here.

    A human correction inserts a new row that points at the old one. The
    original value stays, which is what the audit export needs.
    """

    __tablename__ = "extracted_fields"
    __table_args__ = (
        CheckConstraint(
            "validation_status IN ('unvalidated', 'valid', 'invalid', 'missing', 'conflict', 'unverified')",
            name="ck_fields_validation",
        ),
        CheckConstraint(
            "extractor IN ('llm', 'human', 'rule')",
            name="ck_fields_extractor",
        ),
        CheckConstraint(
            "extraction_method IS NULL OR extraction_method IN ('regex', 'table', 'llm')",
            name="ck_fields_extraction_method",
        ),
        CheckConstraint(
            "stated_scale IS NULL OR stated_scale IN "
            "('crore', 'lakh', 'thousand', 'unit', 'percent', 'shares', 'text', 'date', 'ratio')",
            name="ck_fields_stated_scale",
        ),
        CheckConstraint(
            "value_text IS NOT NULL OR value_numeric IS NOT NULL",
            name="ck_fields_has_value",
        ),
        CheckConstraint(
            "page_id IS NOT NULL OR citation_section IS NOT NULL",
            name="ck_fields_citation",
        ),
        CheckConstraint(
            "page_id IS NULL OR citation_page_number IS NOT NULL",
            name="ck_fields_page_number",
        ),
        CheckConstraint(
            "span_start IS NULL OR span_end IS NULL OR span_end >= span_start",
            name="ck_fields_span",
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_fields_confidence",
        ),
        CheckConstraint("char_length(field_name) > 0", name="ck_fields_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id"), nullable=False
    )
    page_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("pages.id"), nullable=True
    )
    field_name: Mapped[str] = mapped_column(String(120), nullable=False)
    value_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    value_numeric: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    unit: Mapped[str | None] = mapped_column(String(40), nullable=True)
    period: Mapped[str | None] = mapped_column(String(40), nullable=True)
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(5, 4), nullable=True)
    validation_status: Mapped[str] = mapped_column(String(32), nullable=False, default="unvalidated")
    citation_page_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    citation_section: Mapped[str | None] = mapped_column(String(200), nullable=True)
    citation_bbox: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    span_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    span_end: Mapped[int | None] = mapped_column(Integer, nullable=True)
    citation_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    extractor: Mapped[str] = mapped_column(String(16), nullable=False)
    llm_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    supersedes_field_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("extracted_fields.id"), nullable=True
    )
    correction_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    schema_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    stated_scale: Mapped[str | None] = mapped_column(String(16), nullable=True)
    canonical_unit: Mapped[str | None] = mapped_column(String(40), nullable=True)
    extraction_method: Mapped[str | None] = mapped_column(String(16), nullable=True)
    entity_label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ExtractionRun(Base):
    """One successful extraction of a document at a schema version.

    The same checksum and schema version does not write a second set of fields.
    """

    __tablename__ = "extraction_runs"
    __table_args__ = (
        UniqueConstraint(
            "deal_id",
            "document_sha256",
            "schema_version",
            name="uq_extraction_runs_checksum_schema",
        ),
        CheckConstraint("status IN ('succeeded')", name="ck_extraction_runs_status"),
        CheckConstraint("document_sha256 ~ '^[a-f0-9]{64}$'", name="ck_extraction_runs_sha256"),
        CheckConstraint("field_count >= 0", name="ck_extraction_runs_fields"),
        CheckConstraint("conflict_count >= 0", name="ck_extraction_runs_conflicts"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id"), nullable=False
    )
    document_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(40), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("jobs.id"), nullable=True)
    field_count: Mapped[int] = mapped_column(Integer, nullable=False)
    conflict_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Calculation(Base):
    """A formula result. The number is produced by code, never by a model."""

    __tablename__ = "calculations"
    __table_args__ = (
        CheckConstraint(
            "exception_status IN ('none', 'division_by_zero', 'negative_denominator', "
            "'non_comparable_period', 'missing_input', 'blocked')",
            name="ck_calculations_exception",
        ),
        CheckConstraint(
            "(exception_status = 'none' AND result_numeric IS NOT NULL) OR exception_status <> 'none'",
            name="ck_calculations_result",
        ),
        Index(
            "uq_calculations_one_current",
            "deal_id",
            "formula_id",
            "period",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    metric: Mapped[str] = mapped_column(String(120), nullable=False)
    result_numeric: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    result_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    formula: Mapped[str] = mapped_column(Text, nullable=False)
    formula_id: Mapped[str] = mapped_column(String(80), nullable=False)
    formula_version: Mapped[str] = mapped_column(String(40), nullable=False)
    inputs: Mapped[dict] = mapped_column(JSONB, nullable=False)
    unit: Mapped[str | None] = mapped_column(String(40), nullable=True)
    period: Mapped[str | None] = mapped_column(String(40), nullable=True)
    exception_status: Mapped[str] = mapped_column(String(40), nullable=False)
    blocked_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    engine_version: Mapped[str] = mapped_column(String(40), nullable=False)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class CalculationInput(Base):
    """One cited field that a formula read. The field row holds the page quote."""

    __tablename__ = "calculation_inputs"
    __table_args__ = (
        UniqueConstraint("calculation_id", "field_id", "role", name="uq_calculation_inputs_role"),
        CheckConstraint("char_length(role) > 0", name="ck_calculation_inputs_role"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    calculation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calculations.id"), nullable=False
    )
    field_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("extracted_fields.id"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class CalculationRun(Base):
    """One engine pass over a frozen set of current fields."""

    __tablename__ = "calculation_runs"
    __table_args__ = (
        UniqueConstraint(
            "deal_id",
            "engine_version",
            "schema_version",
            "input_fingerprint",
            name="uq_calculation_runs_fingerprint",
        ),
        CheckConstraint("input_fingerprint ~ '^[a-f0-9]{64}$'", name="ck_calculation_runs_fingerprint"),
        CheckConstraint("result_count >= 0", name="ck_calculation_runs_results"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("jobs.id"), nullable=True)
    engine_version: Mapped[str] = mapped_column(String(40), nullable=False)
    schema_version: Mapped[str] = mapped_column(String(40), nullable=False)
    input_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    result_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class PolicyRun(Base):
    """One evaluation of a pack version against a frozen input snapshot.

    The same deal, pack version, and snapshot hash does not insert a second set.
    """

    __tablename__ = "policy_runs"
    __table_args__ = (
        UniqueConstraint(
            "deal_id",
            "policy_code",
            "policy_version",
            "input_fingerprint",
            name="uq_policy_runs_snapshot",
        ),
        CheckConstraint("input_fingerprint ~ '^[a-f0-9]{64}$'", name="ck_policy_runs_fingerprint"),
        CheckConstraint(
            "overall_status IN ('pass', 'fail', 'conditional', 'manual_review', 'blocked')",
            name="ck_policy_runs_status",
        ),
        CheckConstraint("check_count >= 0", name="ck_policy_runs_checks"),
        CheckConstraint("char_length(policy_code) > 0", name="ck_policy_runs_code"),
        CheckConstraint("char_length(policy_version) > 0", name="ck_policy_runs_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    policy_pack_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("policy_packs.id"), nullable=True
    )
    job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("jobs.id"), nullable=True)
    policy_code: Mapped[str] = mapped_column(String(80), nullable=False)
    policy_version: Mapped[str] = mapped_column(String(40), nullable=False)
    input_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    overall_status: Mapped[str] = mapped_column(String(32), nullable=False)
    overall_reason: Mapped[str] = mapped_column(Text, nullable=False)
    check_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class PolicyCheck(Base):
    """A compliance test record. One row per rule for one evaluation."""

    __tablename__ = "policy_checks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pass', 'fail', 'conditional', 'manual_review', 'blocked')",
            name="ck_policy_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    rule_code: Mapped[str] = mapped_column(String(80), nullable=False)
    policy_clause: Mapped[str] = mapped_column(Text, nullable=False)
    policy_version: Mapped[str] = mapped_column(String(40), nullable=False)
    threshold_text: Mapped[str] = mapped_column(Text, nullable=False)
    actual_value_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    actual_value_numeric: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    reviewer_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    policy_pack_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("policy_packs.id"), nullable=True
    )
    policy_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("policy_runs.id"), nullable=True
    )
    comparator: Mapped[str | None] = mapped_column(String(40), nullable=True)
    unit: Mapped[str | None] = mapped_column(String(40), nullable=True)
    applicability: Mapped[str | None] = mapped_column(Text, nullable=True)
    input_lineage: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    details: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class PolicyPack(Base):
    """A named set of rules and thresholds, stored as data."""

    __tablename__ = "policy_packs"
    __table_args__ = (
        UniqueConstraint("code", "version", name="uq_policy_packs_code_version"),
        CheckConstraint("char_length(code) > 0", name="ck_policy_packs_code"),
        CheckConstraint("char_length(version) > 0", name="ck_policy_packs_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(String(80), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    version: Mapped[str] = mapped_column(String(40), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    document: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class DealInput(Base):
    """A figure the offer document does not contain, such as a proposed allocation.

    A correction inserts a new row. The previous number stays on the old row.
    """

    __tablename__ = "deal_inputs"
    __table_args__ = (
        CheckConstraint("char_length(name) > 0", name="ck_deal_inputs_name"),
        CheckConstraint(
            "value_text IS NOT NULL OR value_numeric IS NOT NULL",
            name="ck_deal_inputs_value",
        ),
        Index(
            "uq_deal_inputs_one_current",
            "deal_id",
            "name",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    value_numeric: Mapped[Decimal | None] = mapped_column(Numeric(24, 6), nullable=True)
    value_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    unit: Mapped[str | None] = mapped_column(String(40), nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("deal_inputs.id"), nullable=True
    )
    correction_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ExceptionReport(Base):
    """Named `exceptions` in the database. `Exception` is a Python builtin."""

    __tablename__ = "exceptions"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('missing_field', 'conflict', 'stale_market', "
            "'unsupported_calculation', 'low_confidence', 'policy_breach')",
            name="ck_exceptions_kind",
        ),
        CheckConstraint("severity IN ('critical', 'non_critical')", name="ck_exceptions_severity"),
        CheckConstraint(
            "status IN ('open', 'resolved', 'waived', 'superseded')",
            name="ck_exceptions_status",
        ),
        CheckConstraint(
            "(status = 'open' AND resolved_at IS NULL AND resolved_by IS NULL) OR "
            "(status = 'superseded' AND resolved_at IS NOT NULL AND resolved_by IS NULL "
            "AND resolution_rationale IS NOT NULL) OR "
            "(status IN ('resolved', 'waived') AND resolved_at IS NOT NULL "
            "AND resolved_by IS NOT NULL AND resolution_rationale IS NOT NULL)",
            name="ck_exceptions_resolution",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    related_document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("documents.id"), nullable=True
    )
    related_field_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("extracted_fields.id"), nullable=True
    )
    related_policy_check_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("policy_checks.id"), nullable=True
    )
    related_calculation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calculations.id"), nullable=True
    )
    resolution_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolution_rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ExceptionComment(Base):
    """A reviewer note on an open exception. The exception row is not the history."""

    __tablename__ = "exception_comments"
    __table_args__ = (CheckConstraint("char_length(body) > 0", name="ck_exception_comments_body"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    exception_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("exceptions.id"), nullable=False
    )
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    author_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class OutputArtifact(Base):
    """One rendered file. Older versions stay downloadable."""

    __tablename__ = "output_artifacts"
    __table_args__ = (
        UniqueConstraint("deal_id", "kind", "version", name="uq_outputs_deal_kind_version"),
        CheckConstraint(
            "kind IN ('ipo_working', 'ic_note', 'ic_note_pdf', 'exception_report')",
            name="ck_outputs_kind",
        ),
        CheckConstraint(
            "status IN ('draft', 'current', 'superseded')",
            name="ck_outputs_status",
        ),
        CheckConstraint("version >= 1", name="ck_outputs_version"),
        CheckConstraint("byte_size IS NULL OR byte_size > 0", name="ck_outputs_byte_size"),
        CheckConstraint(
            "sha256 IS NULL OR sha256 ~ '^[a-f0-9]{64}$'",
            name="ck_outputs_sha256",
        ),
        CheckConstraint(
            "deal_version IS NULL OR deal_version ~ '^[a-f0-9]{64}$'",
            name="ck_outputs_deal_version",
        ),
        Index(
            "uq_outputs_render_key",
            "deal_id",
            "kind",
            "deal_version",
            "policy_version",
            "template_version",
            unique=True,
            postgresql_where=text("deal_version IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    storage_uri: Mapped[str | None] = mapped_column(String(500), nullable=True)
    storage_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_labels: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    supersedes_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("output_artifacts.id"), nullable=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    template_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    template_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    policy_version: Mapped[str | None] = mapped_column(String(80), nullable=True)
    deal_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_type: Mapped[str | None] = mapped_column(String(120), nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    byte_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class OutputTemplate(Base):
    """A versioned section list, sheet layout, and labels. One row can serve both issue types."""

    __tablename__ = "output_templates"
    __table_args__ = (
        UniqueConstraint("code", "version", name="uq_output_templates_code_version"),
        CheckConstraint("char_length(code) > 0", name="ck_output_templates_code"),
        CheckConstraint("char_length(version) > 0", name="ck_output_templates_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    code: Mapped[str] = mapped_column(String(80), nullable=False)
    version: Mapped[str] = mapped_column(String(40), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    document: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class IcNoteSection(Base):
    """One section of one IC-note render. The recommendation stays blank of a decision."""

    __tablename__ = "ic_note_sections"
    __table_args__ = (
        UniqueConstraint(
            "output_artifact_id",
            "section_name",
            name="uq_ic_note_sections_output_name",
        ),
        CheckConstraint("char_length(section_name) > 0", name="ck_ic_note_sections_name"),
        CheckConstraint(
            "reviewer_status IN ('unreviewed', 'accepted', 'edited')",
            name="ck_ic_note_sections_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    output_artifact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("output_artifacts.id"), nullable=False
    )
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    section_name: Mapped[str] = mapped_column(String(120), nullable=False)
    verified_facts: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    calculated_facts: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    narrative: Mapped[str] = mapped_column(Text, nullable=False, default="")
    sources: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    reviewer_status: Mapped[str] = mapped_column(String(32), nullable=False, default="unreviewed")
    narrative_origin: Mapped[str] = mapped_column(String(16), nullable=False, default="none")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class StageTiming(Base):
    """How long one stage of a deal took. Used later for time to a first draft."""

    __tablename__ = "stage_timings"
    __table_args__ = (
        CheckConstraint(
            "stage IN ('ingest', 'extract', 'calc', 'policy', 'render')",
            name="ck_stage_timings_stage",
        ),
        CheckConstraint(
            "outcome IN ('succeeded', 'failed', 'retry_scheduled')",
            name="ck_stage_timings_outcome",
        ),
        CheckConstraint("duration_ms >= 0", name="ck_stage_timings_duration"),
        Index("ix_stage_timings_deal", "deal_id", "started_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    job_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("jobs.id"), nullable=True)
    stage: Mapped[str] = mapped_column(String(16), nullable=False)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Approval(Base):
    """A human decision. draft and in_review name no approver.

    approved and rejected must name the approver and the time. `pending` stays
    in the check so a row from before this workflow still loads. The API writes
    draft, in_review, approved, and rejected.
    """

    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint(
            "decision IN ('draft', 'in_review', 'pending', 'approved', 'rejected')",
            name="ck_approvals_decision",
        ),
        CheckConstraint(
            "(decision IN ('draft', 'in_review', 'pending') AND approver_id IS NULL "
            "AND decided_at IS NULL) OR "
            "(decision IN ('approved', 'rejected') AND approver_id IS NOT NULL "
            "AND decided_at IS NOT NULL)",
            name="ck_approvals_human",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    deal_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("deals.id"), nullable=False)
    output_artifact_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("output_artifacts.id"), nullable=True
    )
    decision: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    approver_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint("actor_type IN ('user', 'system')", name="ck_audit_actor_type"),
        CheckConstraint(
            "(actor_type = 'system' AND actor_id IS NULL) OR (actor_type = 'user' AND actor_id IS NOT NULL)",
            name="ck_audit_actor",
        ),
        CheckConstraint("char_length(action) > 0", name="ck_audit_action"),
        CheckConstraint("char_length(entity_type) > 0", name="ck_audit_entity_type"),
        Index("ix_audit_deal_seq", "deal_id", "seq"),
        Index("ix_audit_entity", "entity_type", "entity_id"),
        {"comment": "Append-only. A trigger rejects UPDATE and DELETE."},
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    # Insertion order. occurred_at can tie inside one request, and a uuid is not an order.
    seq: Mapped[int] = mapped_column(BigInteger, Identity(), unique=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    actor_role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(40), nullable=False)
    entity_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    deal_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("deals.id"), nullable=True
    )
    before: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class OutboxEvent(Base):
    """One domain event, inserted in the same transaction as the change.

    The relay publishes `pending` rows. `published` and `failed` stay so a
    delivery can be audited and a duplicate idempotency key is rejected.
    """

    __tablename__ = "outbox_events"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_outbox_events_idempotency_key"),
        CheckConstraint(
            "status IN ('pending', 'published', 'failed')",
            name="ck_outbox_events_status",
        ),
        CheckConstraint("attempts >= 0", name="ck_outbox_events_attempts"),
        CheckConstraint("char_length(aggregate_type) > 0", name="ck_outbox_aggregate_type"),
        CheckConstraint("char_length(event_type) > 0", name="ck_outbox_event_type"),
        CheckConstraint("char_length(idempotency_key) > 0", name="ck_outbox_idempotency_key"),
        Index(
            "ix_outbox_events_pending",
            "next_attempt_at",
            "created_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=new_id)
    aggregate_type: Mapped[str] = mapped_column(String(40), nullable=False)
    aggregate_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
