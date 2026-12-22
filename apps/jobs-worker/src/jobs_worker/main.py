"""Jobs Worker Application Main Entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
from collections.abc import Callable

from jobs_worker.invitation_consumer import InvitationOutboxConsumer
from jobs_worker.worker import JobWorker, parse_bool_env

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("jobs_worker")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Enterprise Agent Platform background worker.")
    parser.add_argument(
        "--mode",
        choices=("all", "jobs", "invitations", "knowledge-kafka"),
        default=os.environ.get("WORKER_MODE", "all").strip().lower() or "all",
        help="Worker loop mode: 'all', 'jobs', or 'invitations'.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process currently due work once and exit cleanly.",
    )
    return parser


def main(
    argv: list[str] | None = None, *, job_worker_factory: Callable[[], JobWorker] | None = None
) -> None:
    args = _build_parser().parse_args(argv)
    if args.mode == "knowledge-kafka":
        from jobs_worker.knowledge.publication_relay import run_publication_relay

        try:
            run_publication_relay(once=args.once)
        except KeyboardInterrupt:
            logger.info("Knowledge publication relay stopped")
        return
    invitations_enabled = parse_bool_env("INVITATIONS_ENABLED", default=False)
    run_jobs = args.mode in {"all", "jobs"}
    run_invitations = args.mode == "invitations" or (args.mode == "all" and invitations_enabled)

    if args.mode == "invitations" and not invitations_enabled:
        raise RuntimeError("WORKER_MODE=invitations requires INVITATIONS_ENABLED=true")

    logger.info("Starting Background Jobs Worker Engine v2.0 (mode=%s)...", args.mode)

    async def run() -> None:
        from contextlib import AsyncExitStack

        from jobs_worker.knowledge.composition import worker_resources

        async with AsyncExitStack() as resources:
            job_worker = None
            if run_jobs:
                if job_worker_factory is not None:
                    # Retain explicit host/test injection, on the owning loop.
                    job_worker = job_worker_factory()
                    resources.push_async_callback(job_worker.aclose)
                else:
                    job_worker = await resources.enter_async_context(worker_resources())
                logger.info(
                    "JobWorker initialized with ID: %s (run_consumer_enabled=%s)",
                    job_worker.worker_id,
                    job_worker.has_run_executor,
                )
            invitation_consumer = (
                InvitationOutboxConsumer.from_environment() if run_invitations else None
            )
            if invitation_consumer is not None:
                logger.info(
                    "InvitationOutboxConsumer initialized with ID: %s",
                    invitation_consumer.worker_id,
                )

            def stop_workers() -> None:
                if job_worker is not None:
                    job_worker.stop()
                if invitation_consumer is not None:
                    invitation_consumer.stop()

            shutdown_requested = False

            def handle_shutdown(signum: int, _frame: object) -> None:
                nonlocal shutdown_requested
                shutdown_requested = True
                logger.info("Received termination signal %s, draining workers...", signum)
                stop_workers()

            previous_handlers = {}
            for signum in (signal.SIGINT, signal.SIGTERM):
                try:
                    previous_handlers[signum] = signal.signal(signum, handle_shutdown)
                except (ValueError, AttributeError):
                    pass  # Signals are not available outside the process main thread.
            tasks: list[asyncio.Task[None]] = []
            try:
                if args.once:
                    if job_worker is not None:
                        await asyncio.to_thread(job_worker.reclaim_expired_leases)
                        while True:
                            job = await asyncio.to_thread(job_worker.lease_next_job)
                            if job is None:
                                if await job_worker.process_ingest_once():
                                    continue
                                break
                            await job_worker.process_job_async(job)
                    if invitation_consumer is not None:
                        processed = invitation_consumer.run_once()
                        logger.info(
                            "InvitationOutboxConsumer --once processed %d event(s)", processed
                        )
                else:
                    if job_worker is not None:
                        tasks.append(asyncio.create_task(job_worker.run_forever()))
                    if invitation_consumer is not None:
                        tasks.append(asyncio.create_task(invitation_consumer.run_forever()))
                    if tasks:
                        await asyncio.gather(*tasks)
            except asyncio.CancelledError:
                if not shutdown_requested:
                    raise
            finally:
                stop_workers()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                for signum, handler in previous_handlers.items():
                    signal.signal(signum, handler)

    try:
        asyncio.run(run())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Worker stopped by user/system signal")


if __name__ == "__main__":
    main()
