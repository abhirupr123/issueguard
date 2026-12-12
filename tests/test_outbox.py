"""Transactional outbox: atomic with the domain write, retried, and claimed once."""

import threading
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from sqlalchemy import func, select

from ipolens.config import get_settings
from ipolens.db import SessionLocal
from ipolens.ingestion import ingest_document
from ipolens.jobs import run_once
from ipolens.models import Deal, Document, OutboxEvent, User
from ipolens.outbox import (
    LoggingOutboxSink,
    OutboxMessage,
    WebhookOutboxSink,
    build_sink,
    emit_outbox,
    relay_once,
)
from ipolens.sample_pdf import make_text_pdf
from ipolens.sample_prospectus import rhp_pages
from ipolens.storage import build_store
from tests.helpers import auth_headers, deal_body


class _FlakySink:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.applied: list[str] = []
        self.seen: set[str] = set()

    def publish(self, message: OutboxMessage) -> None:
        if message.idempotency_key in self.seen:
            return
        if self.failures:
            self.failures -= 1
            raise TimeoutError("sink unavailable")
        self.seen.add(message.idempotency_key)
        self.applied.append(message.idempotency_key)


def _stage(session, key: str, when: datetime) -> None:
    emit_outbox(
        session,
        aggregate_type="document",
        aggregate_id=uuid.uuid4(),
        event_type="document.ingested",
        payload={"idempotency_key": key},
        idempotency_key=key,
        occurred_at=when,
    )


def _relay(sink, settings, when: datetime):
    session = SessionLocal()
    try:
        result = relay_once(session, sink, settings, now=when)
        session.commit()
        return result
    finally:
        session.close()


def _settings(**updates):
    base = {
        "outbox_batch_size": 10,
        "outbox_max_attempts": 5,
        "outbox_backoff_seconds": 10.0,
        "outbox_backoff_cap_seconds": 300.0,
    }
    base.update(updates)
    return get_settings().model_copy(update=base)


def test_a_rolled_back_ingest_writes_no_outbox_events(client):
    created = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst"))
    assert created.status_code == 201, created.text
    deal_id = uuid.UUID(created.json()["id"])
    session = SessionLocal()
    staged = {"count": -1}

    def fail_commit() -> None:
        staged["count"] = session.scalar(select(func.count()).select_from(OutboxEvent))
        raise RuntimeError("commit failed")

    try:
        deal = session.get(Deal, deal_id)
        user = session.scalar(select(User).where(User.role == "analyst"))
        assert deal is not None and user is not None
        session.commit = fail_commit  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="commit failed"):
            ingest_document(
                session,
                deal=deal,
                user=user,
                filename="rhp.pdf",
                data=b"%PDF-1.7\nrolled-back",
                document_type="rhp",
                confidentiality="internal",
                source_owner="Issuer",
                source_retrieved_at=None,
                version_date=None,
                settings=get_settings(),
                store=build_store(get_settings()),
                request_id="rollback-test",
            )
    finally:
        session.rollback()
        session.close()

    assert staged["count"] == 1
    check = SessionLocal()
    try:
        assert check.scalar(select(func.count()).select_from(OutboxEvent)) == 0
        assert (
            check.scalar(select(func.count()).select_from(Document).where(Document.deal_id == deal_id)) == 0
        )
    finally:
        check.close()


def test_transient_sink_failures_retry_without_losing_or_duplicating_the_event(db):
    moment = datetime(2026, 12, 12, 15, 0, tzinfo=UTC)
    _stage(db, "event-1", moment)
    db.commit()
    settings = _settings()
    sink = _FlakySink(failures=2)

    first = _relay(sink, settings, moment)
    assert first.claimed == 1
    assert first.retrying == 1
    assert first.published == 0
    assert sink.applied == []

    early = _relay(sink, settings, moment + timedelta(seconds=9))
    assert early.claimed == 0

    second = _relay(sink, settings, moment + timedelta(seconds=10))
    assert second.retrying == 1
    assert sink.applied == []

    third = _relay(sink, settings, moment + timedelta(seconds=30))
    assert third.published == 1
    assert sink.applied == ["event-1"]

    check = SessionLocal()
    try:
        row = check.scalar(select(OutboxEvent).where(OutboxEvent.idempotency_key == "event-1"))
        assert row is not None
        assert row.status == "published"
        assert row.attempts == 3
        row.status = "pending"
        row.next_attempt_at = moment
        check.commit()
    finally:
        check.close()

    again = _relay(sink, settings, moment + timedelta(seconds=30))
    assert again.published == 1
    assert sink.applied == ["event-1"]


def test_logging_sink_dedupes_on_the_idempotency_key():
    sink = LoggingOutboxSink()
    message = OutboxMessage(
        id=uuid.uuid4(),
        aggregate_type="document",
        aggregate_id=uuid.uuid4(),
        event_type="document.ingested",
        payload={"sha256": "abc"},
        idempotency_key="document.ingested:once",
        created_at=datetime(2026, 12, 12, tzinfo=UTC),
    )
    sink.publish(message)
    sink.publish(message)
    assert sink.delivered(message.idempotency_key)


def test_sink_failures_become_terminal_after_max_attempts(db):
    moment = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)
    _stage(db, "event-fail", moment)
    db.commit()
    settings = _settings(outbox_max_attempts=2, outbox_backoff_seconds=5.0)
    sink = _FlakySink(failures=10)

    assert _relay(sink, settings, moment).retrying == 1
    assert _relay(sink, settings, moment + timedelta(seconds=5)).failed == 1
    assert _relay(sink, settings, moment + timedelta(hours=1)).claimed == 0
    check = SessionLocal()
    try:
        row = check.scalar(select(OutboxEvent).where(OutboxEvent.idempotency_key == "event-fail"))
        assert row is not None
        assert row.status == "failed"
        assert row.attempts == 2
        assert row.last_error == "sink unavailable"
    finally:
        check.close()


def test_two_relay_loops_do_not_claim_the_same_rows(db):
    moment = datetime(2026, 12, 12, 17, 0, tzinfo=UTC)
    for index in range(8):
        _stage(db, f"concurrent-{index}", moment)
    db.commit()
    settings = _settings(outbox_batch_size=4)
    gate = threading.Barrier(2)
    claimed: dict[str, list[str]] = {}
    errors: list[BaseException] = []

    class _BarrierSink:
        def __init__(self) -> None:
            self.keys: list[str] = []
            self._waited = False

        def publish(self, message: OutboxMessage) -> None:
            self.keys.append(message.idempotency_key)
            if not self._waited:
                self._waited = True
                gate.wait(timeout=10)

    def run(name: str) -> None:
        session = SessionLocal()
        sink = _BarrierSink()
        try:
            relay_once(session, sink, settings, now=moment)
            claimed[name] = list(sink.keys)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            session.rollback()
            session.close()

    threads = [threading.Thread(target=run, args=(name,)) for name in ("relay-a", "relay-b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert errors == []
    assert set(claimed) == {"relay-a", "relay-b"}
    first = set(claimed["relay-a"])
    second = set(claimed["relay-b"])
    assert len(first) == 4
    assert len(second) == 4
    assert first.isdisjoint(second)
    assert first | second == {f"concurrent-{index}" for index in range(8)}


def test_webhook_sink_posts_each_idempotency_key_once():
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            seen.append(self.headers["Idempotency-Key"])
            self.send_response(200)
            self.end_headers()

        def log_message(self, fmt: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        sink = WebhookOutboxSink(f"http://{host}:{port}/events", timeout=5)
        message = OutboxMessage(
            id=uuid.uuid4(),
            aggregate_type="deal",
            aggregate_id=uuid.uuid4(),
            event_type="deal.approved",
            payload={"decision": "approved"},
            idempotency_key="deal.approved:once",
            created_at=datetime(2026, 12, 12, tzinfo=UTC),
        )
        sink.publish(message)
        sink.publish(message)
    finally:
        server.shutdown()
        thread.join(timeout=5)
    assert seen == ["deal.approved:once"]


def test_webhook_sink_requires_a_url_when_selected():
    settings = get_settings().model_copy(update={"outbox_sink": "webhook", "outbox_webhook_url": ""})
    with pytest.raises(RuntimeError, match="OUTBOX_WEBHOOK_URL"):
        build_sink(settings)


def test_domain_mutations_emit_one_outbox_event_each(client):
    deal_id = client.post("/v1/deals", json=deal_body(), headers=auth_headers("analyst")).json()["id"]
    payload = make_text_pdf(rhp_pages())
    uploaded = client.post(
        f"/v1/deals/{deal_id}/documents",
        headers=auth_headers("analyst"),
        files={"file": ("prospectus.pdf", payload, "application/pdf")},
        data={"document_type": "rhp", "source_owner": "Issuer"},
    )
    assert uploaded.status_code == 201, uploaded.text
    replay = client.post(
        f"/v1/deals/{deal_id}/documents",
        headers=auth_headers("analyst"),
        files={"file": ("prospectus.pdf", payload, "application/pdf")},
        data={"document_type": "rhp", "source_owner": "Issuer"},
    )
    assert replay.status_code == 200, replay.text

    def event_types() -> list[str]:
        session = SessionLocal()
        try:
            return list(session.scalars(select(OutboxEvent.event_type).order_by(OutboxEvent.created_at)))
        finally:
            session.close()

    assert event_types() == ["document.ingested"]
    outcomes: list[str] = []
    for _ in range(12):
        result = run_once(get_settings(), worker_id="pytest-outbox")
        outcomes.append(result.outcome)
        if result.outcome == "idle":
            break
    assert outcomes[-1] == "idle"
    assert "extraction.completed" in event_types()
    assert "policy.evaluated" in event_types()
    assert event_types().count("output.rendered") == 3

    fields = client.get(f"/v1/deals/{deal_id}/fields", headers=auth_headers("reviewer")).json()
    original = next(row for row in fields if row["field_name"] == "pat" and row["period"] == "FY2024")
    corrected = client.post(
        f"/v1/deals/{deal_id}/fields/{original['id']}/corrections",
        headers=auth_headers("reviewer"),
        json={"reason": "management confirmed a restated loss", "value_numeric": "-1000000"},
    )
    assert corrected.status_code == 201, corrected.text
    draft = client.post(
        f"/v1/deals/{deal_id}/approvals",
        headers=auth_headers("analyst"),
        json={"decision": "in_review"},
    )
    assert draft.status_code == 201, draft.text
    assert "deal.approved" not in event_types()
    assert "deal.rejected" not in event_types()
    rejected = client.post(
        f"/v1/deals/{deal_id}/approvals",
        headers=auth_headers("approver"),
        json={"decision": "rejected", "comment": "the working is not ready"},
    )
    assert rejected.status_code == 201, rejected.text
    kinds = event_types()
    assert "reviewer.correction" in kinds
    assert "deal.rejected" in kinds
    assert "deal.approved" not in kinds
    session = SessionLocal()
    try:
        rows = list(session.scalars(select(OutboxEvent)))
        assert len(rows) == len({row.idempotency_key for row in rows})
        assert {row.status for row in rows} == {"pending"}
    finally:
        session.close()
