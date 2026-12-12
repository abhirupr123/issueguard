"""Poll the job table until the process is asked to stop.

SIGTERM finishes the job already in hand (each loop only checks the flag
between jobs) and then exits. A job still running when the process is killed
is reclaimed by the visibility timeout.

WORKER_CONCURRENCY is the number of loops in this process. Each loop holds
at most one job. Loops and processes share the table through SKIP LOCKED,
so two loops cannot finish the same row.
"""

import logging
import os
import signal
import socket
import threading
import time
from collections.abc import Callable

from ipolens.config import Settings
from ipolens.db import SessionLocal
from ipolens.jobs import Handler, queue_depth, run_once
from ipolens.outbox import build_sink, dispatch_pending
from ipolens.storage import ObjectStore

logger = logging.getLogger(__name__)


def make_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def run_loop(
    settings: Settings,
    worker_id: str,
    stop: threading.Event,
    *,
    handler: Handler | None = None,
    store: ObjectStore | None = None,
) -> None:
    last_beat = 0.0
    sink = build_sink(settings)
    while not stop.is_set():
        try:
            result = run_once(settings, worker_id=worker_id, handler=handler, store=store)
        except Exception:
            logger.exception("worker iteration failed", extra={"worker_id": worker_id})
            _sleep(settings.job_poll_interval_seconds, stop.is_set)
            continue
        if result.outcome == "idle":
            now_m = time.monotonic()
            if now_m - last_beat >= settings.job_heartbeat_seconds:
                depth = _safe_depth()
                logger.info("worker heartbeat", extra={"worker_id": worker_id, "queue": depth})
                last_beat = now_m
            _sleep(settings.job_poll_interval_seconds, stop.is_set)
        else:
            logger.info(
                "job finished",
                extra={
                    "worker_id": worker_id,
                    "job_id": str(result.job_id),
                    "outcome": result.outcome,
                },
            )
        try:
            dispatch_pending(settings, sink)
        except Exception:
            logger.exception("outbox relay failed", extra={"worker_id": worker_id})


def start_workers(
    settings: Settings,
    stop: threading.Event,
    *,
    concurrency: int | None = None,
    handler: Handler | None = None,
    store: ObjectStore | None = None,
    name_prefix: str | None = None,
) -> list[threading.Thread]:
    """Start one thread per loop. The caller sets stop and joins the threads."""
    count = settings.worker_concurrency if concurrency is None else concurrency
    if count < 1:
        raise ValueError("worker concurrency must be at least 1")
    base = name_prefix or make_worker_id()
    threads: list[threading.Thread] = []
    for index in range(count):
        worker_id = base if count == 1 else f"{base}:{index}"
        thread = threading.Thread(
            target=run_loop,
            args=(settings, worker_id, stop),
            kwargs={"handler": handler, "store": store},
            name=f"ipolens-worker-{index}",
        )
        thread.start()
        threads.append(thread)
    return threads


def run_forever(settings: Settings) -> None:
    worker_id = make_worker_id()
    stop = threading.Event()

    def _stop(signum: int, _frame: object) -> None:
        stop.set()
        logger.info("worker shutdown requested", extra={"signal": signum, "worker_id": worker_id})

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    logger.info(
        "worker started",
        extra={"worker_id": worker_id, "concurrency": settings.worker_concurrency},
    )
    threads = start_workers(settings, stop, name_prefix=worker_id)
    try:
        while not stop.is_set():
            if not any(thread.is_alive() for thread in threads):
                break
            stop.wait(0.2)
    finally:
        stop.set()
        for thread in threads:
            thread.join()
    logger.info("worker stopped", extra={"worker_id": worker_id})


def _sleep(seconds: float, should_stop: Callable[[], bool]) -> None:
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
