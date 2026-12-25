"""Standalone async dispatch worker process (and embeddable background tasks)."""

from __future__ import annotations

import asyncio
import logging
import os
import socket

from app.config import get_settings
from app.db.redis import close_redis, init_redis
from app.db.session import close_db, get_session_factory, init_db
from app.dispatch.engine import dispatch_order, expire_stale_offers, recover_queued_jobs
from app.dispatch.queue import ack_dispatch_message, read_dispatch_messages
from app.riders.geo import sweep_offline_riders

logger = logging.getLogger(__name__)


async def run_stream_consumer(stop_event: asyncio.Event, consumer_name: str) -> None:
    session_factory = get_session_factory()
    while not stop_event.is_set():
        try:
            messages = await read_dispatch_messages(consumer_name, count=20, block_ms=500)
            for message_id, fields in messages:
                order_id = fields.get("order_id")
                if order_id:
                    async with session_factory() as db:
                        await dispatch_order(db, order_id)
                await ack_dispatch_message(message_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Dispatch stream consumer error: %s", exc)
            await asyncio.sleep(1.0)


async def run_expiry_and_recovery_loop(stop_event: asyncio.Event) -> None:
    settings = get_settings()
    session_factory = get_session_factory()
    while not stop_event.is_set():
        try:
            async with session_factory() as db:
                await expire_stale_offers(db)
                await recover_queued_jobs(db)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Expiry/recovery loop error: %s", exc)
        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=settings.worker_poll_interval_seconds
            )
        except TimeoutError:
            pass


async def run_offline_rider_sweeper(stop_event: asyncio.Event) -> None:
    settings = get_settings()
    session_factory = get_session_factory()
    while not stop_event.is_set():
        try:
            async with session_factory() as db:
                removed = await sweep_offline_riders(db)
                if removed:
                    logger.info("Marked %d silent rider(s) offline", len(removed))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Offline rider sweeper error: %s", exc)
        try:
            await asyncio.wait_for(
                stop_event.wait(), timeout=settings.offline_sweep_interval_seconds
            )
        except TimeoutError:
            pass


def start_background_tasks(stop_event: asyncio.Event) -> list[asyncio.Task]:
    consumer_name = f"{socket.gethostname()}-{os.getpid()}"
    return [
        asyncio.create_task(run_stream_consumer(stop_event, consumer_name), name="dispatch-stream"),
        asyncio.create_task(run_expiry_and_recovery_loop(stop_event), name="dispatch-sweeper"),
        asyncio.create_task(run_offline_rider_sweeper(stop_event), name="rider-offline-sweeper"),
    ]


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    init_db()
    init_redis()
    stop_event = asyncio.Event()
    tasks = start_background_tasks(stop_event)
    logger.info("Tomato Live dispatch worker started with %d tasks", len(tasks))
    try:
        await asyncio.gather(*tasks)
    except KeyboardInterrupt:
        stop_event.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await close_redis()
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
