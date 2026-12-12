"""Point tests at a private database before the application is imported."""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

_RAW_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql+psycopg://ipolens:ipolens@localhost:5432/ipolens",
)


def _test_database_url(raw: str) -> str:
    url = make_url(raw)
    database = url.database or "ipolens"
    if database.endswith("_test"):
        return raw
    test_db = f"{database}_test"
    if not re.fullmatch(r"[A-Za-z0-9_]+", test_db):
        raise RuntimeError(f"refusing to create a database named {test_db!r}")
    admin = create_engine(raw, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as connection:
            exists = connection.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": test_db},
            ).scalar()
            if not exists:
                connection.execute(text(f'CREATE DATABASE "{test_db}"'))
    except Exception as exc:
        raise RuntimeError("Could not reach Postgres. Start it with `docker compose up -d db`.") from exc
    finally:
        admin.dispose()
    return url.set(database=test_db).render_as_string(hide_password=False)


os.environ["DATABASE_URL"] = _test_database_url(_RAW_URL)
os.environ["ENV"] = "test"
os.environ["SEED_DEV_KEYS"] = "true"
os.environ["API_KEY_PEPPER"] = "test-pepper"
os.environ["DEV_API_KEYS"] = (
    "admin:test-admin-key,analyst:test-analyst-key,reviewer:test-reviewer-key,approver:test-approver-key"
)
os.environ["STORAGE_BACKEND"] = "local"
os.environ["STORAGE_LOCAL_PATH"] = tempfile.mkdtemp(prefix="ipolens-blobs-")
os.environ["IPOLENS_SKIP_MIGRATIONS"] = "1"
os.environ["JOB_MAX_ATTEMPTS"] = "3"
os.environ["JOB_BACKOFF_SECONDS"] = "10"
os.environ["JOB_BACKOFF_CAP_SECONDS"] = "300"
os.environ["LLM_PROVIDER"] = "fake"
os.environ["LOG_LEVEL"] = "WARNING"

from ipolens.auth import seed_dev_users  # noqa: E402
from ipolens.bootstrap import prepare_database  # noqa: E402
from ipolens.config import get_settings  # noqa: E402
from ipolens.db import SessionLocal, get_engine  # noqa: E402
from ipolens.main import create_app  # noqa: E402

TABLES = (
    "outbox_events",
    "stage_timings",
    "ic_note_sections",
    "output_templates",
    "audit_events",
    "approvals",
    "output_artifacts",
    "exception_comments",
    "exceptions",
    "deal_inputs",
    "calculation_inputs",
    "policy_checks",
    "policy_runs",
    "calculations",
    "calculation_runs",
    "extraction_runs",
    "extracted_fields",
    "jobs",
    "pages",
    "documents",
    "deals",
    "policy_packs",
    "users",
)


@pytest.fixture(scope="session", autouse=True)
def migrated() -> None:
    prepare_database(get_settings(), wait=True, wait_attempts=8)


@pytest.fixture(autouse=True)
def clean_database() -> Iterator[None]:
    with get_engine().begin() as connection:
        connection.execute(text(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))
    session = SessionLocal()
    try:
        seed_dev_users(get_settings(), session)
    finally:
        session.close()
    yield


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
