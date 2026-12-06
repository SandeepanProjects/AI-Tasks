import asyncio
from celery.utils.log import get_task_logger
from celery.signals import worker_process_init
import structlog
from app.observability import configure_logging
from app.config import settings
from app.enterprise.telemetry import configure_telemetry
from app.workers.celery_app import celery
from app.graph.runtime import invoke_review, mark_review_failed

logger = get_task_logger(__name__)
log = structlog.get_logger(__name__)

@worker_process_init.connect
def configure_worker_observability(**kwargs):
    configure_logging(settings.log_level)
    enabled = configure_telemetry(settings.otel_service_name + "-worker",
                                  settings.otel_exporter_otlp_endpoint or None)
    log.info("worker_observability_configured", telemetry_enabled=enabled)


@celery.task(
    name="reviews.execute",
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3, retry_backoff_max=60,
)
def execute_review(self, tenant_id: str, review_id: str):
    log.info("review_task_started", task_name="reviews.execute", task_id=self.request.id,
             review_id=review_id, tenant_id=tenant_id, retry=self.request.retries)
    try:
        result = asyncio.run(invoke_review(tenant_id, review_id, task_id=self.request.id))
        log.info("review_task_completed", task_name="reviews.execute",
                 task_id=self.request.id, review_id=review_id,
                 status=result.get("status") if isinstance(result, dict) else "completed")
        return result
    except Exception:
        logger.exception("review execution failed", extra={"review_id": review_id})
        if self.request.retries >= self.max_retries:
            asyncio.run(mark_review_failed(tenant_id, review_id))
        raise


@celery.task(
    name="reviews.resume",
    bind=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3, retry_backoff_max=60,
)
def resume_review(self, tenant_id: str, review_id: str, decision: dict):
    log.info("review_task_started", task_name="reviews.resume", task_id=self.request.id,
             review_id=review_id, tenant_id=tenant_id, retry=self.request.retries)
    try:
        result = asyncio.run(invoke_review(tenant_id, review_id, decision, task_id=self.request.id))
        log.info("review_task_completed", task_name="reviews.resume",
                 task_id=self.request.id, review_id=review_id,
                 status=result.get("status") if isinstance(result, dict) else "completed")
        return result
    except Exception:
        logger.exception("review resume failed", extra={"review_id": review_id})
        if self.request.retries >= self.max_retries:
            asyncio.run(mark_review_failed(tenant_id, review_id))
        raise
