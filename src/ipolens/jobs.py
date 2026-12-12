"""Postgres-backed job queue.

A worker claims one queued row with SELECT ... FOR UPDATE SKIP LOCKED, commits
that claim, then does the slow work (read the blob, parse, OCR). The row lock
is not held during parsing, so a crashed worker cannot pin a connection. If
the worker does not finish before the visibility timeout, another worker may
reap the lease. The original worker then refuses to write pages, because the
success update is conditional on still owning the lease.

Policy evaluation is not claimed while a calculation for that deal is queued
or running. A render is not claimed while either of those is still open. The
claim used to break a shared `created_at` on `jobs.id`, which is random, so a
policy job queued beside a calculation sometimes ran first and rendered a
snapshot the calculation then replaced.

Retries use exponential backoff. A PermanentJobError (corrupt PDF, missing
OCR binary for a scanned page) fails immediately: the same bytes will not
start working because we waited two seconds.

Client ingest and enqueue take a transaction-scoped advisory lock, count
queued and running rows, and refuse the request when that count is already
at MAX_PENDING_JOBS. The refusal happens before the blob is written and
before any row for that request is inserted. A worker follow-up does not
use that refusal: an accepted document is allowed to finish even if the
follow-up carries the queue over the cap. The next client request then waits.
"""

import contextvars
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from functools import wraps
from typing import Any

from sqlalchemy import and_, delete, exists, func, or_, select, text
from sqlalchemy.orm import Session, aliased

from ipolens.audit import record_audit
from ipolens.config import Settings, get_settings
from ipolens.db import SessionLocal
from ipolens.domain import EXTRACTABLE_DOCUMENT_TYPES
from ipolens.errors import Conflict, NotFound, PermanentJobError, QueueSaturated
from ipolens.field_schema import SCHEMA_VERSION
from ipolens.models import Document, Job, Page, User, utcnow
from ipolens.parsing import build_ocr
from ipolens.storage import ObjectStore, build_store
from ipolens.tabular import parse_upload
from ipolens.timing import record_stage

Handler = Callable[[Session, Job, Settings, ObjectStore], None]

# Distinct from the migration lock in bootstrap. One lock serialises every
# insert so two requests cannot both pass the depth check.
QUEUE_LOCK_KEY = 748392017
_ADMIT = contextvars.ContextVar("ipolens_admit_client_job", default=False)


@dataclass(frozen=True, slots=True)
class RunOnceResult:
    job_id: uuid.UUID | None
    outcome: str


def backoff_seconds(attempt: int, settings: Settings) -> float:
    delay = settings.job_backoff_seconds * (2 ** max(attempt - 1, 0))
    return min(delay, settings.job_backoff_cap_seconds)


def lock_queue(session: Session) -> None:
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": QUEUE_LOCK_KEY})


def pending_job_count(session: Session) -> int:
    count = session.scalar(select(func.count()).select_from(Job).where(Job.status.in_(("queued", "running"))))
    return int(count or 0)


def ensure_queue_room(session: Session, settings: Settings) -> None:
    """Hold the queue lock and reject when queued + running already fill the cap."""
    lock_queue(session)
    if pending_job_count(session) >= settings.max_pending_jobs:
        raise QueueSaturated("job queue is full", retry_after=settings.queue_retry_after_seconds)


def admits(func):
    """Mark one request handler as client work that must respect the queue cap.

    The flag is set and cleared on the handler's thread. A FastAPI dependency
    cannot do that: its cleanup runs in a different context and the token
    reset fails. Worker follow-ups never use this wrapper, so an accepted
    document can still enqueue the next stage when the queue is already full.
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        token = _ADMIT.set(True)
        try:
            return func(*args, **kwargs)
        finally:
            _ADMIT.reset(token)

    return wrapper


def enqueue_parse_job(
    session: Session,
    *,
    document: Document,
    user: User,
    settings: Settings,
    now: datetime,
    request_id: str | None,
) -> Job:
    # The caller already holds the queue lock when this insert is a new ingest.
    # Taking it again is a no-op in the same transaction and covers any other caller.
    lock_queue(session)
    job = Job(
        deal_id=document.deal_id,
        document_id=document.id,
        kind="parse_document",
        status="queued",
        payload={"document_id": str(document.id)},
        attempt=0,
        max_attempts=settings.job_max_attempts,
        run_after=now,
        request_id=request_id,
        enqueued_by=user.id,
        created_at=now,
    )
    session.add(job)
    session.flush()
    record_audit(
        session,
        action="job.queued",
        entity_type="job",
        entity_id=job.id,
        deal_id=document.deal_id,
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        after={"status": "queued", "kind": job.kind, "document_id": str(document.id), "attempt": 0},
        request_id=request_id,
        occurred_at=now,
    )
    return job


def latest_parse_job(session: Session, document_id: uuid.UUID) -> Job | None:
    return session.scalar(
        select(Job)
        .where(Job.document_id == document_id, Job.kind == "parse_document")
        .order_by(Job.created_at.desc())
        .limit(1)
    )


def _set_document_status(
    session: Session,
    document: Document | None,
    new_status: str,
    *,
    action: str,
    actor_type: str,
    actor_id: uuid.UUID | None,
    actor_role: str | None,
    request_id: str | None,
    now: datetime,
    reason: str | None = None,
) -> None:
    if document is None or document.ingestion_status == new_status:
        return
    before = document.ingestion_status
    document.ingestion_status = new_status
    record_audit(
        session,
        action=action,
        entity_type="document",
        entity_id=document.id,
        deal_id=document.deal_id,
        actor_type=actor_type,
        actor_id=actor_id,
        actor_role=actor_role,
        before={"ingestion_status": before},
        after={"ingestion_status": new_status},
        reason=reason,
        request_id=request_id,
        occurred_at=now,
    )


def _lock_job(session: Session, job_id: uuid.UUID) -> Job | None:
    # populate_existing reloads the row. The worker's session may already hold
    # a stale copy from before another worker stole the lease.
    return session.execute(
        select(Job).where(Job.id == job_id).with_for_update(),
        execution_options={"populate_existing": True},
    ).scalar_one_or_none()


def _ready_to_claim():
    """Policy waits for calculation. Render waits for both.

    The snapshot a render writes is loaded when the job runs, not when it was
    queued. Holding the render until the upstream jobs finish means an early
    queue row still publishes the settled deal version.
    """
    earlier = aliased(Job)
    calculation_open = exists(
        select(earlier.id).where(
            earlier.deal_id == Job.deal_id,
            earlier.kind == "calculate",
            earlier.status.in_(("queued", "running")),
        )
    )
    policy_open = exists(
        select(earlier.id).where(
            earlier.deal_id == Job.deal_id,
            earlier.kind == "evaluate_policy",
            earlier.status.in_(("queued", "running")),
        )
    )
    return or_(
        Job.kind.notin_(("evaluate_policy", "render_outputs")),
        and_(Job.kind == "evaluate_policy", ~calculation_open),
        and_(Job.kind == "render_outputs", ~calculation_open, ~policy_open),
    )


def claim_job(
    session: Session,
    settings: Settings,
    *,
    now: datetime,
    worker_id: str,
) -> Job | None:
    del settings  # claim uses the row's own max_attempts; settings kept for a stable signature
    job = session.scalar(
        select(Job)
        .where(Job.status == "queued", Job.run_after <= now, _ready_to_claim())
        .order_by(Job.created_at, Job.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if job is None:
        return None
    job.status = "running"
    job.attempt += 1
    job.locked_at = now
    job.locked_by = worker_id
    job.started_at = now
    record_audit(
        session,
        action="job.running",
        entity_type="job",
        entity_id=job.id,
        deal_id=job.deal_id,
        actor_type="system",
        after={"status": "running", "attempt": job.attempt, "locked_by": worker_id},
        request_id=job.request_id,
        occurred_at=now,
    )
    if job.kind == "parse_document":
        document = session.get(Document, job.document_id) if job.document_id else None
        _set_document_status(
            session,
            document,
            "parsing",
            action="document.parsing",
            actor_type="system",
            actor_id=None,
            actor_role=None,
            request_id=job.request_id,
            now=now,
        )
    return job


def reap_stale_jobs(
    session: Session,
    settings: Settings,
    *,
    now: datetime,
) -> int:
    cutoff = now - timedelta(seconds=settings.job_visibility_timeout_seconds)
    stale = session.scalars(
        select(Job)
        .where(
            Job.status == "running",
            or_(Job.locked_at.is_(None), Job.locked_at < cutoff),
        )
        .with_for_update(skip_locked=True)
    ).all()
    for job in stale:
        _fail_or_requeue(
            session,
            job,
            settings,
            now=now,
            message="visibility timeout: worker stopped before finishing",
            permanent=False,
            audit_action_retry="job.reaped",
        )
    return len(stale)


def _fail_or_requeue(
    session: Session,
    job: Job,
    settings: Settings,
    *,
    now: datetime,
    message: str,
    permanent: bool,
    audit_action_retry: str = "job.retry_scheduled",
) -> str:
    job.last_error = message[:2000]
    terminal = permanent or job.attempt >= job.max_attempts
    document = _parse_document(session, job)
    if terminal:
        job.status = "failed"
        job.finished_at = now
        outcome = "failed"
        action = "job.failed"
        doc_status = "failed"
        doc_action = "document.failed"
    else:
        delay = backoff_seconds(job.attempt, settings)
        job.status = "queued"
        job.run_after = now + timedelta(seconds=delay)
        job.locked_at = None
        job.locked_by = None
        outcome = "retry_scheduled"
        action = audit_action_retry
        doc_status = "queued"
        doc_action = "document.requeued"
    record_audit(
        session,
        action=action,
        entity_type="job",
        entity_id=job.id,
        deal_id=job.deal_id,
        actor_type="system",
        after={
            "status": job.status,
            "attempt": job.attempt,
            "run_after": job.run_after.isoformat() if job.run_after else None,
            "last_error": job.last_error,
        },
        reason=message[:500],
        request_id=job.request_id,
        occurred_at=now,
    )
    record_stage(session, job, outcome=outcome, finished_at=now)
    _set_document_status(
        session,
        document,
        doc_status,
        action=doc_action,
        actor_type="system",
        actor_id=None,
        actor_role=None,
        request_id=job.request_id,
        now=now,
        reason=message[:500],
    )
    return outcome


def apply_failure(
    session: Session,
    job_id: uuid.UUID,
    settings: Settings,
    *,
    now: datetime,
    worker_id: str,
    error: BaseException,
    permanent: bool,
) -> str | None:
    job = _lock_job(session, job_id)
    if job is None or job.status != "running" or job.locked_by != worker_id:
        return None
    return _fail_or_requeue(
        session,
        job,
        settings,
        now=now,
        message=str(error),
        permanent=permanent,
    )


def _parse_document(session: Session, job: Job) -> Document | None:
    if job.kind != "parse_document" or job.document_id is None:
        return None
    return session.get(Document, job.document_id)


def enqueue_followup(
    session: Session,
    *,
    deal_id: uuid.UUID,
    document_id: uuid.UUID | None,
    kind: str,
    payload: dict[str, Any],
    settings: Settings,
    now: datetime,
    request_id: str | None,
) -> Job | None:
    """Queue one follow-up job. A second queued job for the same target is not added.

    A client request (see admit_client_job) is rejected when the queue is full.
    A worker follow-up is inserted anyway so the accepted document can finish.
    """
    lock_queue(session)
    document_match = Job.document_id.is_(None) if document_id is None else Job.document_id == document_id
    existing = session.scalar(
        select(Job).where(
            Job.deal_id == deal_id,
            Job.kind == kind,
            Job.status == "queued",
            document_match,
        )
    )
    if existing is not None:
        return None
    if _ADMIT.get():
        ensure_queue_room(session, settings)
    job = Job(
        deal_id=deal_id,
        document_id=document_id,
        kind=kind,
        status="queued",
        payload=payload,
        attempt=0,
        max_attempts=settings.job_max_attempts,
        run_after=now,
        request_id=request_id,
        created_at=now,
    )
    session.add(job)
    session.flush()
    record_audit(
        session,
        action="job.queued",
        entity_type="job",
        entity_id=job.id,
        deal_id=deal_id,
        actor_type="system",
        after={
            "status": "queued",
            "kind": kind,
            "document_id": None if document_id is None else str(document_id),
        },
        request_id=request_id,
        occurred_at=now,
    )
    return job


def handle_parse_document(
    session: Session,
    job: Job,
    settings: Settings,
    store: ObjectStore,
) -> None:
    if job.document_id is None:
        raise PermanentJobError("parse job has no document")
    document = session.get(Document, job.document_id)
    if document is None:
        raise PermanentJobError("document missing")
    try:
        data = store.get(document.storage_key)
    except FileNotFoundError as exc:
        raise PermanentJobError("stored file is missing") from exc
    parsed = parse_upload(
        data,
        ocr=build_ocr(settings.ocr_enabled),
        min_text_chars=settings.ocr_min_text_chars,
    )
    session.execute(delete(Page).where(Page.document_id == document.id))
    for item in parsed:
        width = None if item.width is None else Decimal(str(round(item.width, 2)))
        height = None if item.height is None else Decimal(str(round(item.height, 2)))
        session.add(
            Page(
                document_id=document.id,
                page_number=item.page_number,
                text=item.text,
                extraction_method=item.extraction_method,
                ocr_engine=item.ocr_engine,
                char_count=item.char_count,
                image_count=item.image_count,
                width=width,
                height=height,
            )
        )
    session.flush()
    document = session.get(Document, job.document_id)
    if (
        document is not None
        and document.usable_as_evidence
        and document.document_type in EXTRACTABLE_DOCUMENT_TYPES
    ):
        enqueue_followup(
            session,
            deal_id=document.deal_id,
            document_id=document.id,
            kind="extract_fields",
            payload={"document_id": str(document.id), "schema_version": SCHEMA_VERSION},
            settings=settings,
            now=utcnow(),
            request_id=job.request_id,
        )


def dispatch(session: Session, job: Job, settings: Settings, store: ObjectStore) -> None:
    if job.kind == "parse_document":
        handle_parse_document(session, job, settings, store)
        return
    if job.kind == "extract_fields":
        from ipolens.extraction import handle_extract_fields

        handle_extract_fields(session, job, settings, store)
        return
    if job.kind == "calculate":
        from ipolens.calc_job import handle_calculate

        handle_calculate(session, job, settings, store)
        return
    if job.kind == "evaluate_policy":
        from ipolens.policy_job import handle_evaluate_policy

        handle_evaluate_policy(session, job, settings, store)
        return
    if job.kind == "render_outputs":
        from ipolens.render_job import handle_render

        handle_render(session, job, settings, store)
        return
    raise PermanentJobError(f"unsupported job kind: {job.kind}")


def finalize_success(
    session: Session,
    job_id: uuid.UUID,
    *,
    now: datetime,
    worker_id: str,
) -> bool:
    job = _lock_job(session, job_id)
    if job is None or job.status != "running" or job.locked_by != worker_id:
        return False
    document = _parse_document(session, job)
    page_count = 0
    if document is not None:
        page_count = (
            session.scalar(select(func.count()).select_from(Page).where(Page.document_id == document.id)) or 0
        )
        document.page_count = int(page_count)
    job.status = "succeeded"
    job.finished_at = now
    job.last_error = None
    record_audit(
        session,
        action="job.succeeded",
        entity_type="job",
        entity_id=job.id,
        deal_id=job.deal_id,
        actor_type="system",
        after={"status": "succeeded", "attempt": job.attempt, "page_count": int(page_count)},
        request_id=job.request_id,
        occurred_at=now,
    )
    record_stage(session, job, outcome="succeeded", finished_at=now)
    _set_document_status(
        session,
        document,
        "parsed",
        action="document.parsed",
        actor_type="system",
        actor_id=None,
        actor_role=None,
        request_id=job.request_id,
        now=now,
    )
    return True


def run_once(
    settings: Settings,
    *,
    now: datetime | None = None,
    worker_id: str = "test-worker",
    handler: Handler | None = None,
    store: ObjectStore | None = None,
) -> RunOnceResult:
    moment = now or utcnow()
    store = store or build_store(settings)
    work = handler or dispatch

    session = SessionLocal()
    try:
        reap_stale_jobs(session, settings, now=moment)
        job = claim_job(session, settings, now=moment, worker_id=worker_id)
        if job is None:
            session.commit()
            return RunOnceResult(None, "idle")
        job_id = job.id
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

    session = SessionLocal()
    try:
        job = session.get(Job, job_id)
        if job is None:
            return RunOnceResult(job_id, "lost_lease")

        def clock() -> datetime:
            # A caller that passes ``now`` keeps one frozen clock (the tests).
            # A live loop stamps the finish after the handler returns, so the
            # stage duration is the time the handler actually ran.
            return moment if now is not None else utcnow()

        try:
            work(session, job, settings, store)
        except PermanentJobError as exc:
            session.rollback()
            return _record_failure(
                job_id, settings, now=clock(), worker_id=worker_id, error=exc, permanent=True
            )
        except Exception as exc:
            session.rollback()
            return _record_failure(
                job_id, settings, now=clock(), worker_id=worker_id, error=exc, permanent=False
            )
        owned = finalize_success(session, job_id, now=clock(), worker_id=worker_id)
        if not owned:
            session.rollback()
            return RunOnceResult(job_id, "lost_lease")
        session.commit()
        return RunOnceResult(job_id, "succeeded")
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _record_failure(
    job_id: uuid.UUID,
    settings: Settings,
    *,
    now: datetime,
    worker_id: str,
    error: BaseException,
    permanent: bool,
) -> RunOnceResult:
    session = SessionLocal()
    try:
        outcome = apply_failure(
            session,
            job_id,
            settings,
            now=now,
            worker_id=worker_id,
            error=error,
            permanent=permanent,
        )
        if outcome is None:
            session.rollback()
            return RunOnceResult(job_id, "lost_lease")
        session.commit()
        return RunOnceResult(job_id, outcome)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def retry_failed_job(
    session: Session,
    job_id: uuid.UUID,
    *,
    user: User,
    now: datetime,
    request_id: str | None,
    settings: Settings | None = None,
) -> Job:
    job = _lock_job(session, job_id)
    if job is None:
        raise NotFound("job not found")
    if job.status != "failed":
        raise Conflict(f"job is {job.status}; only a failed job can be retried")
    if _ADMIT.get():
        # A failed row is not pending. Requeueing it takes a slot, so the cap
        # is checked after we know this call would actually queue work, and
        # before any column changes. A full queue leaves the failed row as it was.
        ensure_queue_room(session, settings or get_settings())
    job.status = "queued"
    job.attempt = 0
    job.last_error = None
    job.finished_at = None
    job.started_at = None
    job.locked_at = None
    job.locked_by = None
    job.run_after = now
    record_audit(
        session,
        action="job.retried",
        entity_type="job",
        entity_id=job.id,
        deal_id=job.deal_id,
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        after={"status": "queued", "attempt": 0},
        reason="operator retry",
        request_id=request_id,
        occurred_at=now,
    )
    document = _parse_document(session, job)
    _set_document_status(
        session,
        document,
        "queued",
        action="document.requeued",
        actor_type="user",
        actor_id=user.id,
        actor_role=user.role,
        request_id=request_id,
        now=now,
        reason="operator retry",
    )
    session.commit()
    return job


def queue_depth(session: Session) -> dict[str, int]:
    rows = session.execute(select(Job.status, func.count()).group_by(Job.status)).all()
    counts = {status: int(count) for status, count in rows}
    queued = counts.get("queued", 0)
    running = counts.get("running", 0)
    return {
        "queued": queued,
        "running": running,
        "failed": counts.get("failed", 0),
        "succeeded": counts.get("succeeded", 0),
        "pending": queued + running,
    }


def job_snapshot(job: Job) -> dict[str, Any]:
    return {
        "id": str(job.id),
        "status": job.status,
        "attempt": job.attempt,
        "kind": job.kind,
    }
