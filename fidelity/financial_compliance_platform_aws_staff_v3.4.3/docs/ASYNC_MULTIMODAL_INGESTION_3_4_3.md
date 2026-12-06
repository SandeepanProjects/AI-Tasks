# v3.4.3 — asynchronous multimodal ingestion and exhaustive video analysis

## Upload request contract

`POST /v1/documents/upload` now performs only bounded request validation, tenant-scoped raw-hash duplicate lookup, S3 upload using the configured bucket encryption/KMS policy, and a PostgreSQL transaction that creates `document_ingestion_jobs` plus an `outbox_events` row. It returns HTTP 202 with a `job_id` and `status_url`. It does not parse, call OCR/vision, chunk, or embed in the API process.

Poll `GET /v1/documents/ingestions/{job_id}` for `queued`, `running`, `completed`, or `failed`, retry attempts, result counts, and a sanitized error. The endpoint applies tenant context and a tenant predicate.

The transactional outbox publisher sends `documents.ingest` only after the upload transaction commits. The task is idempotent by job ID and Celery task ID; late acknowledgements and worker-loss redelivery are enabled. Retries use exponential backoff and terminal failures are persisted to the job row.

## Runtime topology

- `api`: upload, auth, duplicate preflight, S3 and job/outbox persistence.
- `beat` + `outbox` queue: publish committed events.
- `document-worker` + `documents` queue: S3 download, Textract/OCR, vision, transcription, chunking, embeddings, parent/child persistence.
- `worker` + `reviews,outbox` queues: review execution and outbox publisher work.

Scale document processing independently with `DOCUMENT_WORKER_CONCURRENCY` and the Celery queue. Do not run multiple Celery Beat instances unless publisher locking is redesigned.

## Video processing semantics

`VIDEO_FRAME_MODE=all` is the default. Every frame successfully decoded by OpenCV is encoded and passed to the vision provider in timestamp-ordered batches of `VIDEO_VISION_BATCH_FRAMES`. There is no cadence sampling and no scene-cut-based frame dropping. Each batch creates a `video_scene` segment with frame-number and timestamp-range provenance. The provider then map-reduces batch descriptions into a `video_timeline_summary`, while the original batch descriptions remain individually retrievable.

Audio is extracted separately and transcribed with faster-whisper when installed. OCR is attempted on every processed frame; repeated adjacent identical OCR strings are collapsed to avoid redundant text segments. OCR failure is logged and does not silently replace visual understanding.

`MAX_VIDEO_FRAMES` is a hard safety ceiling. In `all` mode, if the source metadata or decoded stream exceeds the ceiling, ingestion fails with an actionable error; it never quietly drops frames. Set a higher ceiling after capacity testing. `VIDEO_FRAME_MODE=interval` is an explicit opt-in cost/latency trade-off and is not exhaustive.

Exhaustive vision is expensive: a 30 fps, 15-minute video has up to 27,000 frame images and about 3,375 vision calls at eight frames per batch, plus timeline summarization. Enforce tenant quotas, provider spend budgets, job timeouts, and worker concurrency in production.

## Database

Migration `0007_async_document_jobs` adds `document_ingestion_jobs`, a tenant/logical-document/raw-hash uniqueness constraint, indexes, and forced tenant RLS. Apply with:

```bash
alembic upgrade head
```

The worker stores the source document and source-specific parent/child provenance in the existing hierarchy. `chunk_contents` remains tenant + normalized content fingerprint + embedding model scoped, so identical child text reuses the vector payload while each source has its own child-to-parent edge and page/timestamp provenance.

## Generated-fixture regression

The fast regression creates an 8-frame 4 fps MP4 and asserts all 8 decoded timestamps are sent to vision in chronological order, with a video-level timeline summary. It also tests fail-closed behavior when the configured frame ceiling is too small:

```bash
pytest -q tests/test_video_exhaustive.py tests/test_multimodal_documents.py
```

The real-provider/PostgreSQL E2E test generates a four-page PDF containing a vector chart, a compliance table continued over pages 2–3, and a vector workflow diagram, plus an MP4 video. It parses both with the configured vision provider, persists parent/child chunks and deduplicated embeddings in PostgreSQL, then queries `ParentChildVectorRetriever` and asserts page, segment-kind, parent-text, and video timestamp provenance:

```bash
# Start PostgreSQL/Redis and configure a real vision + embedding provider.
# Apply all migrations first.
RUN_MULTIMODAL_E2E=1 pytest -m integration -q tests/integration
```

This test requires model API credentials and a live PostgreSQL/pgvector instance. It is intentionally not replaced with fake model output in the integration suite.

## Operational checks

```bash
docker compose up --build -d
docker compose ps
docker compose logs -f api document-worker beat
```

A successful upload returns 202 immediately. Poll the returned status URL. If status remains queued, inspect the outbox publisher and `documents` queue. If running for too long, inspect worker logs, provider latency, Textract polling, and the job's attempts/error fields. A terminally failed job can be requeued with `POST /v1/documents/ingestions/{job_id}/retry` after the root cause is fixed; the same exact file/logical ID remains protected from duplicate job creation.

## Boundaries

- Exhaustive means every decoded video frame reaches a vision batch, not that the model receives a single unbounded all-video prompt. The frame batches and map-reduced timeline preserve temporal order and provenance.
- The real E2E test has to be run in the adopter's AWS/OpenAI/PostgreSQL environment. A local parser test cannot certify model quality, cloud permissions, vector recall, or RLS configuration.
- Add malware scanning, per-tenant file/video quotas, queue-age alerts, S3 lifecycle retention, and provider circuit breakers before exposing the upload API publicly.
