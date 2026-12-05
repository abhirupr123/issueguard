"""Poll the job table until the process is asked to stop.

SIGTERM finishes the job already in hand (the loop only checks the flag
between jobs) and then exits. A job still running when the process is killed
is reclaimed by the visibility timeout.
"""

import logging
import os
import signal
import socket
import time

from ipolens.config import Settings
from ipolens.db import SessionLocal
from ipolens.jobs import queue_depth, run_once

logger = logging.getLogger(__name__)


def make_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def run_forever(settings: Settings) -> None:
    worker_id = make_worker_id()
    stop = False

    def _stop(signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True
        logger.info("worker shutdown requested", extra={"signal": signum, "worker_id": worker_id})

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    logger.info("worker started", extra={"worker_id": worker_id})
    last_beat = 0.0
    while not stop:
        try:
            result = run_once(settings, worker_id=worker_id)
        except Exception:
            logger.exception("worker iteration failed", extra={"worker_id": worker_id})
            _sleep(settings.job_poll_interval_seconds, lambda: stop)
            continue
        if result.outcome == "idle":
            now_m = time.monotonic()
            if now_m - last_beat >= settings.job_heartbeat_seconds:
                depth = _safe_depth()
                logger.info("worker heartbeat", extra={"worker_id": worker_id, "queue": depth})
                last_beat = now_m
            _sleep(settings.job_poll_interval_seconds, lambda: stop)
        else:
            logger.info(
                "job finished",
                extra={
                    "worker_id": worker_id,
                    "job_id": str(result.job_id),
                    "outcome": result.outcome,
                },
            )
    logger.info("worker stopped", extra={"worker_id": worker_id})


def _sleep(seconds: float, should_stop: object) -> None:
    slept = 0.0
    while slept < seconds and not should_stop():
        step = min(0.2, seconds - slept)
        time.sleep(step)
        slept += step


def _safe_depth() -> dict[str, int]:
    session = SessionLocal()
    try:
        return queue_depth(session)
    except Exception:
        logger.exception("queue depth failed")
        return {}
    finally:
        session.close()
