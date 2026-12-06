"""Celery worker for durable multimodal document ingestion."""
from __future__ import annotations
import asyncio
from datetime import datetime, timezone
import structlog
from celery.utils.log import get_task_logger
from celery.signals import worker_process_init
from sqlalchemy import select
from app.config import settings
from app.db.session import Session
from app.db.models import DocumentIngestionJob, AuditEvent
from app.security.tenant_context import set_tenant_context
from app.aws.storage import S3DocumentStore
from app.aws.textract import TextractS3OCRProvider
from app.enterprise.documents import DocumentIntake
from app.retrieval.postgres_hierarchy import PostgresParentChildIngestor
from app.workers.celery_app import celery
from app.observability import configure_logging
from app.enterprise.telemetry import configure_telemetry

log = structlog.get_logger(__name__)
task_logger = get_task_logger(__name__)

@worker_process_init.connect
def configure_document_worker(**kwargs):
    configure_logging(settings.log_level)
    configure_telemetry(settings.otel_service_name + "-document-worker",
                        settings.otel_exporter_otlp_endpoint or None)

async def _run_ingestion(job_id: str, tenant_id: str, task_id: str) -> dict:
    # Claim under a row lock. Duplicate outbox delivery is harmless.
    async with Session() as db:
        async with db.begin():
            await set_tenant_context(db, tenant_id)
            job = await db.scalar(select(DocumentIngestionJob).where(
                DocumentIngestionJob.id == job_id,
                DocumentIngestionJob.tenant_id == tenant_id).with_for_update())
            if not job:
                raise LookupError("Document ingestion job not found")
            if job.status == "completed":
                return {"job_id": job_id, "status": "completed", **(job.result_json or {})}
            if job.status == "running" and job.task_id not in (None, task_id):
                return {"job_id": job_id, "status": "already_running"}
            job.status = "running"
            job.task_id = task_id
            job.attempts += 1
            job.started_at = job.started_at or datetime.now(timezone.utc)
            job.error_code = None
            job.error_message = None
            filename, media_type, bucket, object_key = (
                job.filename, job.media_type, job.bucket, job.object_key)
            logical_document_id, external_version = job.logical_document_id, job.external_version

    try:
        raw = await S3DocumentStore(bucket).get(tenant_id, object_key)
        textract = TextractS3OCRProvider()
        class S3TextractOCR:
            async def extract(self, content: bytes, kind: str) -> str:
                if kind == "application/pdf":
                    return await textract.extract_s3(bucket, object_key)
                return await textract.extract_image(content, kind)

        intake = DocumentIntake(
            max_bytes=100_000_000,
            ocr=S3TextractOCR(),
            video_frame_interval=settings.video_frame_interval_seconds,
        )
        parsed = await intake.parse(raw, filename, media_type)
        log.info("document_job_parsed", job_id=job_id, tenant_id=tenant_id,
                 pages=parsed.page_count, segments=len(parsed.segments),
                 media_type=media_type, sha256=parsed.sha256[:16])

        async with Session() as db:
            async with db.begin():
                await set_tenant_context(db, tenant_id)
                job = await db.scalar(select(DocumentIngestionJob).where(
                    DocumentIngestionJob.id == job_id,
                    DocumentIngestionJob.tenant_id == tenant_id).with_for_update())
                if not job:
                    raise LookupError("Document ingestion job disappeared")
                if job.status == "completed":
                    return {"job_id": job_id, "status": "completed", **(job.result_json or {})}
                result = await PostgresParentChildIngestor().ingest(
                    db, tenant_id=tenant_id, logical_document_id=logical_document_id,
                    filename=filename, object_uri=job.object_uri, parsed=parsed,
                    external_version=external_version)
                job.status = "completed"
                job.result_json = {
                    **result, "pages": parsed.page_count,
                    "segments": len(parsed.segments),
                    "classification": parsed.classification,
                    "media_type": media_type,
                    "raw_sha256": parsed.sha256,
                    "retrieval": "ParentChildVectorRetriever",
                }
                job.completed_at = datetime.now(timezone.utc)
                job.error_code = None
                job.error_message = None
                db.add(AuditEvent(
                    id=job_id + "-ingested", tenant_id=tenant_id,
                    review_id="document:" + str(result.get("document_id", job_id)),
                    actor_id="document-worker", event_type="policy.document_ingestion_completed",
                    details={"job_id": job_id, "logical_document_id": logical_document_id,
                             "result": job.result_json, "s3_uri": job.object_uri}))
                return {"job_id": job_id, "status": "completed", **job.result_json}
    except Exception as exc:
        async with Session() as db:
            async with db.begin():
                await set_tenant_context(db, tenant_id)
                job = await db.scalar(select(DocumentIngestionJob).where(
                    DocumentIngestionJob.id == job_id,
                    DocumentIngestionJob.tenant_id == tenant_id).with_for_update())
                if job and job.status != "completed":
                    job.status = "queued"
                    job.error_code = type(exc).__name__
                    job.error_message = str(exc)[:2000]
        raise

@celery.task(
    name="documents.ingest", bind=True,
    autoretry_for=(Exception,), retry_backoff=True, retry_jitter=True,
    retry_backoff_max=300, max_retries=4,
)
def ingest_document(self, job_id: str, tenant_id: str):
    log.info("document_task_started", job_id=job_id, tenant_id=tenant_id,
             task_id=self.request.id, retry=self.request.retries)
    try:
        result = asyncio.run(_run_ingestion(job_id, tenant_id, self.request.id))
        log.info("document_task_completed", job_id=job_id, tenant_id=tenant_id,
                 task_id=self.request.id, status=result.get("status"))
        return result
    except Exception as exc:
        task_logger.exception("document ingestion failed", extra={"job_id": job_id})
        if self.request.retries >= self.max_retries:
            asyncio.run(_mark_failed(job_id, tenant_id, type(exc).__name__, str(exc)))
        raise

async def _mark_failed(job_id: str, tenant_id: str, code: str, message: str):
    async with Session() as db:
        async with db.begin():
            await set_tenant_context(db, tenant_id)
            job = await db.scalar(select(DocumentIngestionJob).where(
                DocumentIngestionJob.id == job_id,
                DocumentIngestionJob.tenant_id == tenant_id).with_for_update())
            if job and job.status != "completed":
                job.status = "failed"
                job.error_code = code
                job.error_message = message[:2000]
                job.completed_at = datetime.now(timezone.utc)
