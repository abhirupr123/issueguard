"""Transactional outbox and the relay that publishes it.

Domain code inserts a row in the same transaction as the change. A crash
before commit leaves no event. The relay claims pending rows with
FOR UPDATE SKIP LOCKED, hands each one to an OutboxSink, and either marks
it published or schedules a retry. The sink treats a repeated
idempotency_key as a delivery it has already applied.

The default sink writes a structured log line. A webhook sink is available
when a receiver exists. There is no broker client in this process.
"""

import json
import logging
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from ipolens.config import Settings
from ipolens.db import SessionLocal
from ipolens.models import OutboxEvent, utcnow

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class OutboxMessage:
    id: uuid.UUID
    aggregate_type: str
    aggregate_id: uuid.UUID
    event_type: str
    payload: dict[str, Any]
    idempotency_key: str
    created_at: datetime

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "aggregate_type": self.aggregate_type,
            "aggregate_id": str(self.aggregate_id),
            "event_type": self.event_type,
            "payload": self.payload,
            "idempotency_key": self.idempotency_key,
            "created_at": self.created_at.isoformat(),
        }


class OutboxSink(Protocol):
    def publish(self, message: OutboxMessage) -> None:
        """Deliver one event. Raise to retry. A repeated idempotency_key is a no-op."""


@dataclass(frozen=True, slots=True)
class RelayResult:
    claimed: int
    published: int
    retrying: int
    failed: int


class LoggingOutboxSink:
    """Structured log sink for local development and CI.

    The dedupe set lives in this process. A new process that receives the
    same key again writes another log line. Webhook receivers dedupe on the
    Idempotency-Key header, which survives a process restart.
    """

    def __init__(self) -> None:
        self._delivered: set[str] = set()

    def publish(self, message: OutboxMessage) -> None:
        if message.idempotency_key in self._delivered:
            logger.info(
                "outbox duplicate ignored",
                extra={
                    "event_id": str(message.id),
                    "event_type": message.event_type,
                    "idempotency_key": message.idempotency_key,
                },
            )
            return
        logger.info(
            "outbox event published",
            extra={
                "event_id": str(message.id),
                "event_type": message.event_type,
                "aggregate_type": message.aggregate_type,
                "aggregate_id": str(message.aggregate_id),
                "idempotency_key": message.idempotency_key,
            },
        )
        self._delivered.add(message.idempotency_key)

    def delivered(self, idempotency_key: str) -> bool:
        return idempotency_key in self._delivered


class WebhookOutboxSink:
    """POST one JSON body per event. The receiver owns durable dedupe."""

    def __init__(self, url: str, *, timeout: float = 10.0) -> None:
        if not url:
            raise ValueError("webhook url is required")
        self.url = url
        self.timeout = timeout
        self._delivered: set[str] = set()

    def publish(self, message: OutboxMessage) -> None:
        if message.idempotency_key in self._delivered:
            return
        body = json.dumps(message.as_dict()).encode()
        request = urllib.request.Request(
            self.url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Idempotency-Key": message.idempotency_key,
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                status = response.status
                response.read()
        except urllib.error.HTTPError as exc:
            raise TimeoutError(f"webhook returned {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise TimeoutError("webhook request failed") from exc
        if status >= 300:
            raise TimeoutError(f"webhook returned {status}")
        self._delivered.add(message.idempotency_key)


def build_sink(settings: Settings) -> OutboxSink:
    if settings.outbox_sink == "log":
        return LoggingOutboxSink()
    if settings.outbox_sink == "webhook":
        if not settings.outbox_webhook_url:
            raise RuntimeError("OUTBOX_WEBHOOK_URL is required when OUTBOX_SINK=webhook")
        return WebhookOutboxSink(
            settings.outbox_webhook_url,
            timeout=settings.outbox_webhook_timeout_seconds,
        )
    raise RuntimeError(f"unknown outbox sink {settings.outbox_sink}")


def emit_outbox(
    session: Session,
    *,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    event_type: str,
    payload: dict[str, Any],
    idempotency_key: str,
    occurred_at: datetime | None = None,
) -> OutboxEvent:
    """Stage one event. The caller commits it with the domain change."""
    now = occurred_at or utcnow()
    event = OutboxEvent(
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        event_type=event_type,
        payload=payload,
        idempotency_key=idempotency_key,
        status="pending",
        attempts=0,
        next_attempt_at=now,
        published_at=None,
        last_error=None,
        created_at=now,
    )
    session.add(event)
    session.flush()
    return event


def backoff_seconds(attempt: int, settings: Settings) -> float:
    delay = settings.outbox_backoff_seconds * (2 ** (attempt - 1))
    if delay > settings.outbox_backoff_cap_seconds:
        return settings.outbox_backoff_cap_seconds
    return delay


def _message(row: OutboxEvent) -> OutboxMessage:
    payload = row.payload if isinstance(row.payload, dict) else {}
    return OutboxMessage(
        id=row.id,
        aggregate_type=row.aggregate_type,
        aggregate_id=row.aggregate_id,
        event_type=row.event_type,
        payload=payload,
        idempotency_key=row.idempotency_key,
        created_at=row.created_at,
    )


def relay_once(
    session: Session,
    sink: OutboxSink,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> RelayResult:
    """Claim one batch, deliver it, and leave the status updates uncommitted.

    The row locks are held until the caller commits, so a second relay skips
    the same rows. The caller commits both the successes and the retries.
    """
    moment = now or utcnow()
    rows = list(
        session.scalars(
            select(OutboxEvent)
            .where(
                OutboxEvent.status == "pending",
                OutboxEvent.next_attempt_at <= moment,
            )
            .order_by(OutboxEvent.created_at, OutboxEvent.id)
            .limit(settings.outbox_batch_size)
            .with_for_update(skip_locked=True)
        ).all()
    )
    published = 0
    retrying = 0
    failed = 0
    for row in rows:
        try:
            sink.publish(_message(row))
        except Exception as exc:
            row.attempts += 1
            row.last_error = str(exc)[:2000]
            if row.attempts >= settings.outbox_max_attempts:
                row.status = "failed"
                failed += 1
            else:
                delay = backoff_seconds(row.attempts, settings)
                row.next_attempt_at = moment + timedelta(seconds=delay)
                row.status = "pending"
                retrying += 1
        else:
            row.attempts += 1
            row.status = "published"
            row.published_at = moment
            row.last_error = None
            published += 1
    return RelayResult(claimed=len(rows), published=published, retrying=retrying, failed=failed)


def dispatch_pending(
    settings: Settings,
    sink: OutboxSink | None = None,
    *,
    now: datetime | None = None,
) -> RelayResult:
    """Run one relay batch in its own transaction."""
    session = SessionLocal()
    try:
        result = relay_once(session, sink or build_sink(settings), settings, now=now)
        session.commit()
        return result
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
