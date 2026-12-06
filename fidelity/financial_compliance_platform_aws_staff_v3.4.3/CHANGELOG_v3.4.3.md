# Changelog — v3.4.3

## Added
- Dedicated Celery `documents` queue and independently scalable `document-worker` Compose service.
- Durable `document_ingestion_jobs` table with tenant RLS, status, attempts, task ID, result and error fields.
- Upload API now stores the original object and commits job + transactional outbox event; returns HTTP 202 without parsing or embedding inline.
- Tenant-scoped ingestion status endpoint and explicit retry endpoint for terminal failures.
- Idempotent Celery ingestion task with late acknowledgement, worker-loss redelivery, exponential retry and persisted terminal failure.
- S3 download support constrained to the tenant's object prefix.
- Exhaustive video frame analysis by default; every decoded frame is sent to the vision provider in ordered bounded batches.
- Per-batch frame-number/timestamp provenance and hierarchical map-reduce of batch descriptions into a full-video timeline summary.
- Fail-closed frame ceiling and explicit opt-in interval sampling mode.
- Generated MP4 regression for all-frame processing and frame-limit enforcement.
- Real-provider/PostgreSQL E2E test that generates a chart + multi-page table + vector diagram PDF and a video, ingests them into the parent/child hierarchy, and validates retrieval provenance.

## Operational changes
- `docker compose` now runs a separate `document-worker`; scale with `DOCUMENT_WORKER_CONCURRENCY`.
- Apply migration `0007_async_document_jobs` with `alembic upgrade head`.
- New environment settings: `VIDEO_FRAME_MODE`, `VIDEO_VISION_BATCH_FRAMES`, `MAX_VIDEO_FRAMES`, `DOCUMENT_WORKER_QUEUE`, and `DOCUMENT_WORKER_CONCURRENCY`.

## Validation boundary
- Python compilation and TOML parsing pass.
- Local multimodal parser and exhaustive-frame tests pass using generated PDF/video fixtures.
- Real PostgreSQL, S3, Textract, model-provider, and complete retrieval E2E tests require external services and credentials; they have not been run in this build environment.
