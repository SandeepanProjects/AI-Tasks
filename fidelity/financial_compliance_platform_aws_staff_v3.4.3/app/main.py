from contextlib import asynccontextmanager
from hashlib import sha256
from uuid import uuid4
import time
from fastapi import FastAPI, Depends, HTTPException, Header, Request, UploadFile, File, Form
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.db.session import get_db, get_tenant_db, engine
from app.db.models import Review, AuditEvent, OutboxEvent, IdempotencyRecord, DocumentIngestionJob
from app.domain.schemas import ReviewRequest, DecisionRequest, PolicyIngestRequest, ReviewStatus
from app.auth import Principal
from app.security.rbac import require_permission, Permission
from app.domain.state_machine import assert_transition
from app.retrieval.ingestion import ingest_policy
from app.repositories.sqlalchemy import SqlReviewRepository
from app.observability import log, configure_logging
from structlog.contextvars import bind_contextvars, clear_contextvars
from app.config import settings
from app.aws.storage import S3DocumentStore

@asynccontextmanager
async def lifespan(app):
    configure_logging(settings.log_level)
    from app.enterprise.telemetry import configure_telemetry
    telemetry_enabled = configure_telemetry(
        settings.otel_service_name, settings.otel_exporter_otlp_endpoint or None
    )
    log.info("application_startup", telemetry_enabled=telemetry_enabled,
             environment=settings.app_env)
    yield
    log.info("application_shutdown")
    await engine.dispose()

app = FastAPI(title="Financial Compliance Review Platform", version="3.4.3", lifespan=lifespan)

@app.middleware("http")
async def request_context(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or uuid4().hex
    request.state.request_id = request_id
    clear_contextvars()
    bind_contextvars(request_id=request_id, http_method=request.method,
                     http_path=request.url.path)
    started = time.perf_counter()
    try:
        try:
            from opentelemetry import trace
            tracer = trace.get_tracer("financial-compliance-api")
            span_context = tracer.start_as_current_span("http.request")
        except ImportError:
            from contextlib import nullcontext
            span_context = nullcontext()
        with span_context as span:
            response = await call_next(request)
            if span is not None and hasattr(span, "set_attribute"):
                span.set_attribute("http.request.method", request.method)
                span.set_attribute("http.route", request.url.path)
                span.set_attribute("http.response.status_code", response.status_code)
                span.set_attribute("request.id", request_id)
            log.info("http_request_completed", status_code=response.status_code,
                     duration_ms=round((time.perf_counter() - started) * 1000, 2))
            response.headers["X-Request-ID"] = request_id
            return response
    except Exception:
        log.exception("http_request_failed",
                      duration_ms=round((time.perf_counter() - started) * 1000, 2))
        raise
    finally:
        clear_contextvars()


@app.get("/health/live")
async def live():
    return {"status": "alive"}

@app.get("/health/ready")
async def ready(db: AsyncSession = Depends(get_db)):
    await db.execute(select(1))
    return {"status": "ready"}

@app.post("/v1/reviews", status_code=202)
async def create_review(
    body: ReviewRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    p: Principal = Depends(require_permission(Permission.REVIEW_CREATE)),
    db: AsyncSession = Depends(get_tenant_db),
):
    if idempotency_key and (len(idempotency_key) > settings.idempotency_key_max_length or not idempotency_key.strip()):
        raise HTTPException(400, "Invalid Idempotency-Key")
    request_hash = sha256(body.model_dump_json().encode()).hexdigest()
    if idempotency_key:
        existing = await db.scalar(select(IdempotencyRecord).where(
            IdempotencyRecord.tenant_id == p.tenant_id,
            IdempotencyRecord.idempotency_key == idempotency_key,
        ))
        if existing:
            if existing.request_hash != request_hash:
                raise HTTPException(409, "Idempotency-Key was already used with a different request")
            review = await SqlReviewRepository(db).get(p.tenant_id, existing.resource_id)
            return {"review_id": existing.resource_id, "status": review.status if review else "queued"}

    rid = uuid4().hex
    obj = Review(id=rid, tenant_id=p.tenant_id, created_by=p.sub,
                 status=ReviewStatus.QUEUED.value, input_text=body.statement,
                 result_json=None, thread_id=f"tenant:{p.tenant_id}:review:{rid}")
    db.add(obj)
    db.add(AuditEvent(id=uuid4().hex, tenant_id=p.tenant_id, review_id=rid,
                      actor_id=p.sub, event_type="review.created", details={}))
    db.add(OutboxEvent(id=uuid4().hex, tenant_id=p.tenant_id, aggregate_id=rid,
                       event_type="reviews.execute", payload={"tenant_id": p.tenant_id, "review_id": rid}))
    if idempotency_key:
        db.add(IdempotencyRecord(id=uuid4().hex, tenant_id=p.tenant_id,
              idempotency_key=idempotency_key, request_hash=request_hash, resource_id=rid))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        if idempotency_key:
            from app.security.tenant_context import set_tenant_context
            await set_tenant_context(db, p.tenant_id)
            existing = await db.scalar(select(IdempotencyRecord).where(
                IdempotencyRecord.tenant_id == p.tenant_id,
                IdempotencyRecord.idempotency_key == idempotency_key))
            if existing and existing.request_hash == request_hash:
                existing_review = await SqlReviewRepository(db).get(p.tenant_id, existing.resource_id)
                return {"review_id": existing.resource_id,
                        "status": existing_review.status if existing_review else ReviewStatus.QUEUED.value}
        raise HTTPException(409, "Concurrent request used this Idempotency-Key")
    return {"review_id": rid, "status": ReviewStatus.QUEUED.value}

@app.get("/v1/reviews/{rid}")
async def get_review(rid: str, p: Principal = Depends(require_permission(Permission.REVIEW_READ)),
                     db: AsyncSession = Depends(get_tenant_db)):
    obj = await SqlReviewRepository(db).get(p.tenant_id, rid)
    if not obj:
        raise HTTPException(404, "Review not found")
    return {"review_id": obj.id, "status": obj.status, "result": obj.result_json}

@app.get("/v1/reviews/{rid}/audit")
async def get_review_audit(rid: str, p: Principal = Depends(require_permission(Permission.AUDIT_READ)),
                           db: AsyncSession = Depends(get_tenant_db)):
    review = await SqlReviewRepository(db).get(p.tenant_id, rid)
    if not review:
        raise HTTPException(404, "Review not found")
    events = list((await db.scalars(select(AuditEvent).where(
        AuditEvent.tenant_id == p.tenant_id, AuditEvent.review_id == rid
    ).order_by(AuditEvent.created_at))).all())
    return [{"event_id": event.id, "actor_id": event.actor_id, "event_type": event.event_type,
             "details": event.details, "created_at": event.created_at} for event in events]

@app.post("/v1/reviews/{rid}/decision", status_code=202)
async def decide(rid: str, body: DecisionRequest,
                 p: Principal = Depends(require_permission(Permission.REVIEW_APPROVE)),
                 db: AsyncSession = Depends(get_tenant_db)):
    obj = await db.scalar(select(Review).where(Review.id == rid, Review.tenant_id == p.tenant_id).with_for_update())
    if not obj:
        raise HTTPException(404, "Review not found")
    if obj.created_by == p.sub:
        raise HTTPException(403, "Review creators cannot approve or reject their own reviews")
    try:
        assert_transition(obj.status, ReviewStatus.DECISION_QUEUED)
    except ValueError:
        raise HTTPException(409, "Review is not awaiting a decision")
    obj.status = ReviewStatus.DECISION_QUEUED.value
    db.add(AuditEvent(id=uuid4().hex, tenant_id=p.tenant_id, review_id=rid,
        actor_id=p.sub, event_type="review.decision_queued", details={"decision": body.decision}))
    db.add(OutboxEvent(id=uuid4().hex, tenant_id=p.tenant_id, aggregate_id=rid,
        event_type="reviews.resume", payload={"tenant_id": p.tenant_id, "review_id": rid,
        "decision": {"decision": body.decision, "comment": body.comment, "actor_id": p.sub}}))
    await db.commit()
    return {"review_id": rid, "status": ReviewStatus.DECISION_QUEUED.value}

@app.post("/v1/policies/ingest", status_code=201)
async def policy_ingest(body: PolicyIngestRequest,
    p: Principal = Depends(require_permission(Permission.POLICY_INGEST)),
    db: AsyncSession = Depends(get_tenant_db)):
    try:
        rows = await ingest_policy(db, p.tenant_id, body.code, body.version, body.title, body.text, body.source_uri)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    db.add(AuditEvent(id=uuid4().hex, tenant_id=p.tenant_id,
        review_id="policy:" + rows[0].id, actor_id=p.sub, event_type="policy.ingested",
        details={"code": body.code, "version": body.version, "chunks": len(rows)}))
    await db.commit()
    return {"policy_code": body.code, "version": body.version, "chunks": len(rows)}

@app.post("/v1/documents/upload", status_code=202)
async def upload_policy_document(
    file: UploadFile = File(...),
    code: str = Form(...),
    version: str = Form(...),
    title: str = Form(...),
    p: Principal = Depends(require_permission(Permission.POLICY_INGEST)),
    db: AsyncSession = Depends(get_tenant_db),
):
    """Store the upload and enqueue parsing/chunking/embedding; never parse in API."""
    if not settings.aws_s3_bucket:
        raise HTTPException(503, "S3 document storage is not configured (set AWS_S3_BUCKET)")
    content = await file.read(100_000_001)
    if not content or len(content) > 100_000_000:
        raise HTTPException(413, "Document is empty or exceeds the 100 MB upload limit")
    media_type = (file.content_type or "application/octet-stream").split(";")[0].lower()
    supported = {
        "application/pdf", "text/plain", "text/html", "image/png", "image/jpeg",
        "image/tiff", "image/bmp", "video/mp4", "video/quicktime",
        "video/x-matroska", "video/webm",
    }
    if media_type not in supported:
        raise HTTPException(415, "Supported: PDF, TXT, HTML, PNG, JPEG, TIFF, BMP, MP4, MOV, MKV and WebM")

    if not code.strip() or len(code) > 128 or len(version) > 64 or len(title) > 512:
        raise HTTPException(422, "code must be 1-128 chars, version at most 64 chars, and title at most 512 chars")
    raw_hash = sha256(content).hexdigest()
    existing_job = await db.scalar(select(DocumentIngestionJob).where(
        DocumentIngestionJob.tenant_id == p.tenant_id,
        DocumentIngestionJob.logical_document_id == code,
        DocumentIngestionJob.raw_sha256 == raw_hash))
    if existing_job:
        return {"job_id": existing_job.id, "status": existing_job.status,
                "duplicate_upload": True, "result": existing_job.result_json}

    # Fast path for documents already indexed in this logical document lineage.
    from app.db.models import SourceDocument
    existing_document = await db.scalar(select(SourceDocument).where(
        SourceDocument.tenant_id == p.tenant_id,
        SourceDocument.logical_document_id == code,
        SourceDocument.raw_sha256 == raw_hash).order_by(SourceDocument.version.desc()).limit(1))
    if existing_document:
        return {"status": "duplicate_exact", "document_id": existing_document.id,
                "logical_document_id": code, "version": existing_document.version,
                "duplicate_upload": True}

    filename = file.filename or title or "policy-document"
    store = S3DocumentStore()
    stored = None
    try:
        stored = await store.put(p.tenant_id, filename, content, media_type)
        job_id = uuid4().hex
        job = DocumentIngestionJob(
            id=job_id, tenant_id=p.tenant_id, logical_document_id=code,
            external_version=version, filename=filename[:512], media_type=media_type,
            bucket=stored["bucket"], object_key=stored["key"],
            object_uri=stored["s3_uri"], raw_sha256=raw_hash,
            status="queued", attempts=0)
        db.add(job)
        db.add(OutboxEvent(
            id=uuid4().hex, tenant_id=p.tenant_id, aggregate_id=job_id,
            event_type="documents.ingest",
            payload={"job_id": job_id, "tenant_id": p.tenant_id}))
        db.add(AuditEvent(
            id=uuid4().hex, tenant_id=p.tenant_id, review_id="document-job:" + job_id,
            actor_id=p.sub, event_type="policy.document_ingestion_queued",
            details={"job_id": job_id, "logical_document_id": code,
                     "filename": filename, "media_type": media_type,
                     "raw_sha256": raw_hash, "s3_uri": stored["s3_uri"]}))
        await db.commit()
        log.info("document_ingestion_queued", job_id=job_id, tenant_id=p.tenant_id,
                 media_type=media_type, bytes=len(content), raw_sha256=raw_hash[:16])
        return {"job_id": job_id, "status": "queued", "duplicate_upload": False,
                "logical_document_id": code, "title": title,
                "document_uri": stored["s3_uri"], "media_type": media_type,
                "status_url": f"/v1/documents/ingestions/{job_id}"}
    except IntegrityError:
        await db.rollback()
        if stored:
            try:
                await store.delete(p.tenant_id, stored["key"])
            except Exception:
                log.exception("orphan_s3_upload_cleanup_failed", tenant_id=p.tenant_id)
        from app.security.tenant_context import set_tenant_context
        await set_tenant_context(db, p.tenant_id)
        duplicate = await db.scalar(select(DocumentIngestionJob).where(
            DocumentIngestionJob.tenant_id == p.tenant_id,
            DocumentIngestionJob.logical_document_id == code,
            DocumentIngestionJob.raw_sha256 == raw_hash))
        if duplicate:
            return {"job_id": duplicate.id, "status": duplicate.status,
                    "duplicate_upload": True, "result": duplicate.result_json}
        raise HTTPException(409, "Concurrent upload conflicted; retry the request")
    except Exception as exc:
        await db.rollback()
        if stored:
            try:
                await store.delete(p.tenant_id, stored["key"])
            except Exception:
                log.exception("orphan_s3_upload_cleanup_failed", tenant_id=p.tenant_id)
        log.exception("document_upload_queue_failed", tenant_id=p.tenant_id,
                      media_type=media_type, error_type=type(exc).__name__)
        raise HTTPException(503, "Unable to store the document or queue its ingestion job") from exc


@app.get("/v1/documents/ingestions/{job_id}")
async def get_document_ingestion_status(
    job_id: str,
    p: Principal = Depends(require_permission(Permission.POLICY_INGEST)),
    db: AsyncSession = Depends(get_tenant_db),
):
    """Tenant-scoped polling endpoint for asynchronous ingestion progress."""
    job = await db.scalar(select(DocumentIngestionJob).where(
        DocumentIngestionJob.id == job_id,
        DocumentIngestionJob.tenant_id == p.tenant_id))
    if not job:
        raise HTTPException(404, "Document ingestion job not found")
    return {
        "job_id": job.id, "status": job.status,
        "logical_document_id": job.logical_document_id,
        "filename": job.filename, "media_type": job.media_type,
        "attempts": job.attempts, "created_at": job.created_at,
        "started_at": job.started_at, "completed_at": job.completed_at,
        "result": job.result_json,
        "error": ({"code": job.error_code,
                   "message": "Document ingestion failed. Inspect the document-worker logs using this job ID."}
                  if job.error_code else None),
    }


@app.post("/v1/documents/ingestions/{job_id}/retry", status_code=202)
async def retry_document_ingestion(
    job_id: str,
    p: Principal = Depends(require_permission(Permission.POLICY_INGEST)),
    db: AsyncSession = Depends(get_tenant_db),
):
    """Explicitly requeue a terminally failed ingestion after its root cause is fixed."""
    job = await db.scalar(select(DocumentIngestionJob).where(
        DocumentIngestionJob.id == job_id,
        DocumentIngestionJob.tenant_id == p.tenant_id).with_for_update())
    if not job:
        raise HTTPException(404, "Document ingestion job not found")
    if job.status != "failed":
        raise HTTPException(409, "Only failed ingestion jobs can be retried")
    job.status = "queued"
    job.task_id = None
    job.error_code = None
    job.error_message = None
    job.completed_at = None
    db.add(OutboxEvent(
        id=uuid4().hex, tenant_id=p.tenant_id, aggregate_id=job.id,
        event_type="documents.ingest", payload={"job_id": job.id, "tenant_id": p.tenant_id}))
    db.add(AuditEvent(
        id=uuid4().hex, tenant_id=p.tenant_id, review_id="document-job:" + job.id,
        actor_id=p.sub, event_type="policy.document_ingestion_retried",
        details={"job_id": job.id, "attempts": job.attempts}))
    await db.commit()
    return {"job_id": job.id, "status": "queued", "status_url": f"/v1/documents/ingestions/{job.id}"}


@app.exception_handler(Exception)
async def unhandled(request, exc):
    log.exception("unhandled_api_error", path=request.url.path,
                  request_id=getattr(request.state, "request_id", None))
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})
