"""Cited fields, formula results, and policy packs.

Revision ID: 0002_extraction
Revises: 0001_initial
Create Date: 2026-12-05

Migration 0001 is unchanged. No object in that migration was named after the
previous project name, so this revision does not rename anything.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_extraction"
down_revision: str | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UUID = postgresql.UUID(as_uuid=True)
JSONB = postgresql.JSONB(astext_type=sa.Text())
TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("extracted_fields", sa.Column("schema_version", sa.String(40), nullable=True))
    op.add_column("extracted_fields", sa.Column("stated_scale", sa.String(16), nullable=True))
    op.add_column("extracted_fields", sa.Column("canonical_unit", sa.String(40), nullable=True))
    op.add_column("extracted_fields", sa.Column("extraction_method", sa.String(16), nullable=True))
    op.add_column("extracted_fields", sa.Column("entity_label", sa.String(200), nullable=True))
    op.drop_constraint("ck_fields_validation", "extracted_fields", type_="check")
    op.create_check_constraint(
        "ck_fields_validation",
        "extracted_fields",
        "validation_status IN ('unvalidated', 'valid', 'invalid', 'missing', 'conflict', 'unverified')",
    )
    op.create_check_constraint(
        "ck_fields_extraction_method",
        "extracted_fields",
        "extraction_method IS NULL OR extraction_method IN ('regex', 'table', 'llm')",
    )
    op.create_check_constraint(
        "ck_fields_stated_scale",
        "extracted_fields",
        "stated_scale IS NULL OR stated_scale IN "
        "('crore', 'lakh', 'thousand', 'unit', 'percent', 'shares', 'text', 'date', 'ratio')",
    )
    op.create_index("ix_fields_deal_schema", "extracted_fields", ["deal_id", "schema_version"])

    op.add_column("calculations", sa.Column("formula_id", sa.String(80), nullable=True))
    op.add_column("calculations", sa.Column("formula_version", sa.String(40), nullable=True))
    op.add_column("calculations", sa.Column("blocked_reason", sa.Text(), nullable=True))
    op.add_column(
        "calculations",
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.execute("UPDATE calculations SET formula_id = 'legacy' WHERE formula_id IS NULL")
    op.execute("UPDATE calculations SET formula_version = 'legacy' WHERE formula_version IS NULL")
    op.alter_column("calculations", "formula_id", nullable=False)
    op.alter_column("calculations", "formula_version", nullable=False)
    op.drop_constraint("ck_calculations_exception", "calculations", type_="check")
    op.create_check_constraint(
        "ck_calculations_exception",
        "calculations",
        "exception_status IN ('none', 'division_by_zero', 'negative_denominator', "
        "'non_comparable_period', 'missing_input', 'blocked')",
    )
    op.create_index(
        "uq_calculations_one_current",
        "calculations",
        ["deal_id", "formula_id", "period"],
        unique=True,
        postgresql_where=sa.text("is_current"),
    )

    op.create_table(
        "extraction_runs",
        sa.Column("id", UUID, primary_key=True, nullable=False),
        sa.Column("deal_id", UUID, sa.ForeignKey("deals.id"), nullable=False),
        sa.Column("document_id", UUID, sa.ForeignKey("documents.id"), nullable=False),
        sa.Column("document_sha256", sa.String(64), nullable=False),
        sa.Column("schema_version", sa.String(40), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("job_id", UUID, sa.ForeignKey("jobs.id"), nullable=True),
        sa.Column("field_count", sa.Integer, nullable=False),
        sa.Column("conflict_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", TS, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint(
            "deal_id",
            "document_sha256",
            "schema_version",
            name="uq_extraction_runs_checksum_schema",
        ),
        sa.CheckConstraint("status IN ('succeeded')", name="ck_extraction_runs_status"),
        sa.CheckConstraint("document_sha256 ~ '^[a-f0-9]{64}$'", name="ck_extraction_runs_sha256"),
        sa.CheckConstraint("field_count >= 0", name="ck_extraction_runs_fields"),
        sa.CheckConstraint("conflict_count >= 0", name="ck_extraction_runs_conflicts"),
    )
    op.create_table(
        "calculation_inputs",
        sa.Column("id", UUID, primary_key=True, nullable=False),
        sa.Column("calculation_id", UUID, sa.ForeignKey("calculations.id"), nullable=False),
        sa.Column("field_id", UUID, sa.ForeignKey("extracted_fields.id"), nullable=False),
        sa.Column("role", sa.String(120), nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("calculation_id", "field_id", "role", name="uq_calculation_inputs_role"),
        sa.CheckConstraint("char_length(role) > 0", name="ck_calculation_inputs_role"),
    )
    op.create_table(
        "calculation_runs",
        sa.Column("id", UUID, primary_key=True, nullable=False),
        sa.Column("deal_id", UUID, sa.ForeignKey("deals.id"), nullable=False),
        sa.Column("job_id", UUID, sa.ForeignKey("jobs.id"), nullable=True),
        sa.Column("engine_version", sa.String(40), nullable=False),
        sa.Column("schema_version", sa.String(40), nullable=False),
        sa.Column("input_fingerprint", sa.String(64), nullable=False),
        sa.Column("result_count", sa.Integer, nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint(
            "deal_id",
            "engine_version",
            "schema_version",
            "input_fingerprint",
            name="uq_calculation_runs_fingerprint",
        ),
        sa.CheckConstraint("input_fingerprint ~ '^[a-f0-9]{64}$'", name="ck_calculation_runs_fingerprint"),
        sa.CheckConstraint("result_count >= 0", name="ck_calculation_runs_results"),
    )
    op.create_table(
        "policy_packs",
        sa.Column("id", UUID, primary_key=True, nullable=False),
        sa.Column("code", sa.String(80), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("version", sa.String(40), nullable=False),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("document", JSONB, nullable=False),
        sa.Column("created_at", TS, nullable=False, server_default=sa.text("now()")),
        sa.UniqueConstraint("code", "version", name="uq_policy_packs_code_version"),
        sa.CheckConstraint("char_length(code) > 0", name="ck_policy_packs_code"),
        sa.CheckConstraint("char_length(version) > 0", name="ck_policy_packs_version"),
    )
    op.add_column("policy_checks", sa.Column("policy_pack_id", UUID, nullable=True))
    op.create_foreign_key(
        "fk_policy_checks_pack",
        "policy_checks",
        "policy_packs",
        ["policy_pack_id"],
        ["id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_policy_checks_pack", "policy_checks", type_="foreignkey")
    op.drop_column("policy_checks", "policy_pack_id")
    op.drop_table("policy_packs")
    op.drop_table("calculation_runs")
    op.drop_table("calculation_inputs")
    op.drop_table("extraction_runs")
    op.drop_index("uq_calculations_one_current", table_name="calculations")
    op.drop_constraint("ck_calculations_exception", "calculations", type_="check")
    op.create_check_constraint(
        "ck_calculations_exception",
        "calculations",
        "exception_status IN ('none', 'division_by_zero', 'negative_denominator', "
        "'non_comparable_period', 'missing_input')",
    )
    op.drop_column("calculations", "is_current")
    op.drop_column("calculations", "blocked_reason")
    op.drop_column("calculations", "formula_version")
    op.drop_column("calculations", "formula_id")
    op.drop_index("ix_fields_deal_schema", table_name="extracted_fields")
    op.drop_constraint("ck_fields_stated_scale", "extracted_fields", type_="check")
    op.drop_constraint("ck_fields_extraction_method", "extracted_fields", type_="check")
    op.drop_constraint("ck_fields_validation", "extracted_fields", type_="check")
    op.create_check_constraint(
        "ck_fields_validation",
        "extracted_fields",
        "validation_status IN ('unvalidated', 'valid', 'invalid', 'missing', 'conflict')",
    )
    op.drop_column("extracted_fields", "entity_label")
    op.drop_column("extracted_fields", "extraction_method")
    op.drop_column("extracted_fields", "canonical_unit")
    op.drop_column("extracted_fields", "stated_scale")
    op.drop_column("extracted_fields", "schema_version")
