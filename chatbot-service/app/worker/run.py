"""Ingest worker entrypoint.

Run with:
    python -m app.worker.run

Consumes from the chatbot queue, calling consumer.process_message for each
task. Failed tasks are retried up to WORKER_MAX_RETRIES times, then passed
to consumer.handle_dead_letter.
"""
import asyncio
import logging

from app.config import get_settings
from app.observability import apply_log_levels, setup_logging
from app.services.db.database_factory import create_database_service
from app.services.embedding.embedding_factory import create_embedding_service
from app.services.queue.queue_factory import create_queue_service
from app.services.storage.storage_factory import create_storage_service
from app.services.vector.vector_store_factory import create_vector_store
from app.worker.consumer import handle_dead_letter, process_message

setup_logging()
logger = logging.getLogger("worker")


async def main() -> None:
    settings = get_settings()
    apply_log_levels(settings)

    logger.info("Ingest worker starting up.")

    db_service = create_database_service(settings)
    await db_service.initialize()

    storage = create_storage_service(settings)
    await storage.initialize()

    embedding = create_embedding_service(settings)

    queue = create_queue_service(settings)
    await queue.initialize()

    # VisionService is optional; imported lazily to avoid a hard dependency.
    vision = None
    try:
        from app.ingestion.vision.factory import create_vision_service
        vision = create_vision_service(settings)
    except Exception:
        logger.warning("Vision service unavailable; image-only PDFs will be skipped.", exc_info=True)

    # Pass all dependencies into the handler via kwargs bound at startup.
    async def _process(payload: dict, operation_id: str, **_) -> None:
        async with create_vector_store(settings) as vector_store:
            await process_message(
                payload, operation_id,
                settings=settings,
                db_service=db_service,
                storage=storage,
                embedding=embedding,
                vision=vision,
                vector_store=vector_store,
            )

    async def _dead_letter(payload: dict, operation_id: str, error_message: str, **_) -> None:
        await handle_dead_letter(
            payload, operation_id, error_message,
            db_service=db_service,
            settings=settings,
        )

    logger.info("Ingest worker ready. Listening on queue '%s'.", settings.CHATBOT_QUEUE_NAME)
    try:
        await queue.run_worker(
            process_func=_process,
            brpop_timeout=settings.WORKER_BRPOP_TIMEOUT,
            error_retry_delay=settings.WORKER_ERROR_RETRY_DELAY,
            on_dead_letter=_dead_letter,
        )
    finally:
        await queue.close()
        await storage.close()
        await db_service.close()
        logger.info("Ingest worker shut down.")


if __name__ == "__main__":
    asyncio.run(main())
