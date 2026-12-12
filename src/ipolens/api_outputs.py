"""List and download rendered outputs. Roles follow the rest of the API.

An analyst queues a render. Every signed-in role can list and download a
version, including one that a later render superseded.
"""

from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import Response
from sqlalchemy import select

from ipolens.api import Db, Reader, Writer, _deal_or_404
from ipolens.errors import NotFound
from ipolens.jobs import admits
from ipolens.models import IcNoteSection, OutputArtifact, utcnow
from ipolens.output_templates import resolve_output_template
from ipolens.render_job import enqueue_render
from ipolens.schemas import IcNoteSectionOut, OutputOut, TimingReport
from ipolens.storage import ObjectStore
from ipolens.timing import timing_report

router = APIRouter()

_SUFFIX = {"ipo_working": "xlsx", "ic_note": "docx", "ic_note_pdf": "pdf", "exception_report": "bin"}


@router.get("/v1/output-templates/ipo-working")
def get_output_template(user: Reader, session: Db) -> dict:
    del user
    template = resolve_output_template(session)
    return {
        "code": template.code,
        "version": template.version,
        "name": template.name,
        "description": template.description,
        "sheets": template.sheets(),
        "sections": [section.get("name") for section in template.sections()],
    }


@router.get("/v1/deals/{deal_id}/outputs", response_model=list[OutputOut])
def list_outputs(deal_id: UUID, user: Reader, session: Db) -> list[OutputArtifact]:
    del user
    _deal_or_404(session, deal_id)
    return list(
        session.scalars(
            select(OutputArtifact)
            .where(OutputArtifact.deal_id == deal_id)
            .order_by(OutputArtifact.kind, OutputArtifact.version.desc())
        ).all()
    )


@router.get("/v1/outputs/{output_id}/download")
def download_output(output_id: UUID, request: Request, user: Reader, session: Db) -> Response:
    del user
    artifact = session.get(OutputArtifact, output_id)
    if artifact is None or not artifact.storage_key:
        raise NotFound("output not found")
    store: ObjectStore = request.app.state.store
    try:
        data = store.get(artifact.storage_key)
    except FileNotFoundError as exc:
        raise NotFound("output file is missing") from exc
    suffix = _SUFFIX.get(artifact.kind, "bin")
    filename = f"{artifact.kind}-v{artifact.version}.{suffix}"
    media = artifact.content_type or "application/octet-stream"
    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/v1/deals/{deal_id}/renders", status_code=202)
@admits
def post_render(deal_id: UUID, request: Request, user: Writer, session: Db) -> dict:
    _deal_or_404(session, deal_id)
    job = enqueue_render(
        session,
        deal_id=deal_id,
        settings=request.app.state.settings,
        now=utcnow(),
        request_id=request.state.request_id,
    )
    session.commit()
    if job is None:
        return {"status": "already_queued"}
    return {"status": "queued", "job_id": str(job.id)}


@router.get("/v1/deals/{deal_id}/ic-note-sections", response_model=list[IcNoteSectionOut])
def list_sections(
    deal_id: UUID, user: Reader, session: Db, output_id: UUID | None = None
) -> list[IcNoteSection]:
    del user
    _deal_or_404(session, deal_id)
    query = select(IcNoteSection).where(IcNoteSection.deal_id == deal_id)
    if output_id is not None:
        query = query.where(IcNoteSection.output_artifact_id == output_id)
    return list(session.scalars(query.order_by(IcNoteSection.created_at)).all())


@router.get("/v1/deals/{deal_id}/timings", response_model=TimingReport)
def get_timings(deal_id: UUID, user: Reader, session: Db) -> dict:
    del user
    _deal_or_404(session, deal_id)
    return timing_report(session, deal_id)
