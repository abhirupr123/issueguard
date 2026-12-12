"""Render the IPO working and the IC note. Idempotent on the snapshot key.

The key is the deal version, the policy version, and the template version.
A later correction or approval produces a new version. Older files stay in
the content-addressed store and stay downloadable.
"""

import hashlib
import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ipolens.audit import record_audit
from ipolens.config import Settings
from ipolens.ic_note import build_docx, build_pdf
from ipolens.jobs import enqueue_followup
from ipolens.llm import build_llm
from ipolens.models import IcNoteSection, Job, OutputArtifact, utcnow
from ipolens.narrative import build_sections
from ipolens.outbox import emit_outbox
from ipolens.output_templates import resolve_output_template
from ipolens.storage import ObjectStore
from ipolens.workbook import build_workbook
from ipolens.working import load_snapshot

RENDER_KINDS = (
    ("ipo_working", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "xlsx"),
    ("ic_note", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "docx"),
    ("ic_note_pdf", "application/pdf", "pdf"),
)


def enqueue_render(
    session: Session,
    *,
    deal_id: uuid.UUID,
    settings: Settings,
    now: datetime,
    request_id: str | None,
) -> Job | None:
    template = resolve_output_template(session)
    return enqueue_followup(
        session,
        deal_id=deal_id,
        document_id=None,
        kind="render_outputs",
        payload={"template_code": template.code, "template_version": template.version},
        settings=settings,
        now=now,
        request_id=request_id,
    )


def handle_render(session: Session, job: Job, settings: Settings, store: ObjectStore) -> None:
    code = (job.payload or {}).get("template_code")
    version = (job.payload or {}).get("template_version")
    template = resolve_output_template(
        session,
        None if not isinstance(code, str) else code,
        None if not isinstance(version, str) else version,
    )
    snapshot = load_snapshot(session, job.deal_id)
    narrator = build_llm(
        settings.llm_provider,
        bedrock_region=settings.bedrock_region,
        bedrock_model_id=settings.bedrock_model_id,
        gemini_model=settings.gemini_model,
        gemini_api_key=settings.gemini_api_key,
    )
    sections = build_sections(snapshot, template, narrator)
    existing = _existing(session, job.deal_id, snapshot, template)
    if len(existing) == len(RENDER_KINDS):
        record_audit(
            session,
            action="render.idempotent_replay",
            entity_type="output_artifact",
            entity_id=existing[0].id,
            deal_id=job.deal_id,
            actor_type="system",
            after={
                "deal_version": snapshot.deal_version,
                "policy_version": snapshot.policy_version,
                "template_version": template.version,
                "versions": {row.kind: row.version for row in existing},
            },
            request_id=job.request_id,
        )
        job.payload = {**(job.payload or {}), "idempotent_replay": True}
        session.flush()
        return
    narrative = next((section.narrative for section in sections if section.name == "Executive Summary"), "")
    files = {
        "ipo_working": build_workbook(snapshot, template, narrative),
        "ic_note": build_docx(snapshot, template, sections),
        "ic_note_pdf": build_pdf(snapshot, template, sections),
    }
    now = utcnow()
    created: list[OutputArtifact] = []
    for kind, content_type, _suffix in RENDER_KINDS:
        prior = next((row for row in existing if row.kind == kind), None)
        if prior is not None:
            created.append(prior)
            continue
        data = files[kind]
        digest = hashlib.sha256(data).hexdigest()
        uri = store.put(digest, data, content_type)
        version_number = _next_version(session, job.deal_id, kind)
        status = "current" if snapshot.approved else "draft"
        _supersede_older(session, job.deal_id, kind)
        artifact = OutputArtifact(
            deal_id=job.deal_id,
            kind=kind,
            version=version_number,
            status=status,
            storage_uri=uri,
            storage_key=digest,
            content_labels={
                "watermark": "approved" if snapshot.approved else "draft",
                "origins": ["EXTRACTED", "CALCULATED", "NARRATIVE"],
            },
            template_code=template.code,
            template_version=template.version,
            policy_version=snapshot.policy_version,
            deal_version=snapshot.deal_version,
            content_type=content_type,
            sha256=digest,
            byte_size=len(data),
            created_at=now,
        )
        session.add(artifact)
        session.flush()
        if kind == "ic_note":
            _store_sections(session, artifact, sections, now)
        created.append(artifact)
        record_audit(
            session,
            action="render.completed",
            entity_type="output_artifact",
            entity_id=artifact.id,
            deal_id=job.deal_id,
            actor_type="system",
            after={
                "kind": kind,
                "version": version_number,
                "status": status,
                "sha256": digest,
                "template_version": template.version,
                "policy_version": snapshot.policy_version,
                "deal_version": snapshot.deal_version,
            },
            request_id=job.request_id,
            occurred_at=now,
        )
        emit_outbox(
            session,
            aggregate_type="output_artifact",
            aggregate_id=artifact.id,
            event_type="output.rendered",
            payload={
                "deal_id": str(job.deal_id),
                "output_artifact_id": str(artifact.id),
                "kind": kind,
                "version": version_number,
                "sha256": digest,
                "deal_version": snapshot.deal_version,
                "template_version": template.version,
            },
            idempotency_key=f"output.rendered:{artifact.id}",
            occurred_at=now,
        )
    job.payload = {
        **(job.payload or {}),
        "idempotent_replay": False,
        "deal_version": snapshot.deal_version,
        "output_ids": [str(row.id) for row in created],
    }
    session.flush()


def _existing(session: Session, deal_id: uuid.UUID, snapshot, template) -> list[OutputArtifact]:
    rows = list(
        session.scalars(
            select(OutputArtifact).where(
                OutputArtifact.deal_id == deal_id,
                OutputArtifact.deal_version == snapshot.deal_version,
                OutputArtifact.policy_version == snapshot.policy_version,
                OutputArtifact.template_version == template.version,
            )
        ).all()
    )
    by_kind = {row.kind: row for row in rows}
    return [by_kind[kind] for kind, _content, _suffix in RENDER_KINDS if kind in by_kind]


def _next_version(session: Session, deal_id: uuid.UUID, kind: str) -> int:
    current = session.scalar(
        select(func.max(OutputArtifact.version)).where(
            OutputArtifact.deal_id == deal_id,
            OutputArtifact.kind == kind,
        )
    )
    return int(current or 0) + 1


def _supersede_older(session: Session, deal_id: uuid.UUID, kind: str) -> None:
    rows = session.scalars(
        select(OutputArtifact).where(
            OutputArtifact.deal_id == deal_id,
            OutputArtifact.kind == kind,
            OutputArtifact.status.in_(("draft", "current")),
        )
    ).all()
    for row in rows:
        row.status = "superseded"


def _store_sections(session: Session, artifact: OutputArtifact, sections, now: datetime) -> None:
    for section in sections:
        session.add(
            IcNoteSection(
                output_artifact_id=artifact.id,
                deal_id=artifact.deal_id,
                section_name=section.name,
                verified_facts=section.verified_facts,
                calculated_facts=section.calculated_facts,
                narrative=section.narrative,
                sources=section.sources,
                reviewer_status=section.reviewer_status,
                narrative_origin=section.narrative_origin,
                created_at=now,
            )
        )
    session.flush()
