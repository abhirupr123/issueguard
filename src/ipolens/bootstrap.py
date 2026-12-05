"""Wait for Postgres, apply migrations, seed local API keys.

Two processes (API and worker) can start together. They take a Postgres
advisory lock so only one of them runs Alembic at a time.
"""

import time
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from ipolens.auth import seed_dev_users
from ipolens.config import Settings
from ipolens.db import SessionLocal, get_engine
from ipolens.logging_config import setup_logging

ADVISORY_LOCK_KEY = 748392016


def _alembic_ini() -> Path:
    candidates = [
        Path.cwd() / "alembic.ini",
        Path(__file__).resolve().parents[2] / "alembic.ini",
    ]
    for path in candidates:
        if path.is_file():
            return path
    raise RuntimeError("alembic.ini not found")


def wait_for_database(attempts: int = 30, delay_seconds: float = 1.0) -> None:
    last: Exception | None = None
    engine = get_engine()
    for _ in range(attempts):
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return
        except (OperationalError, OSError) as exc:
            last = exc
            time.sleep(delay_seconds)
    raise RuntimeError("database not reachable") from last


def prepare_database(settings: Settings, *, wait: bool = True, wait_attempts: int = 30) -> None:
    settings.assert_runtime_safe()
    if wait:
        wait_for_database(attempts=wait_attempts)
    engine = get_engine()
    ini = _alembic_ini()
    with engine.connect() as connection:
        connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": ADVISORY_LOCK_KEY})
        connection.commit()
        try:
            cfg = Config(str(ini))
            cfg.set_main_option("script_location", str(ini.parent / "alembic"))
            cfg.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))
            command.upgrade(cfg, "head")
            if settings.seed_dev_keys:
                session = SessionLocal()
                try:
                    seed_dev_users(settings, session)
                finally:
                    session.close()
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": ADVISORY_LOCK_KEY})
            connection.commit()
    setup_logging(settings)
