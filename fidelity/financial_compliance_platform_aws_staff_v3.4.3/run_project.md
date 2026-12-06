I'm upgrading this to **v3.4.3**, with a dedicated document-processing worker rather than simply increasing the upload timeout.

The important architectural change is that uploading a document will no longer wait for OCR, vision inference, chunking or embedding generation. The API will save the original file, create a durable ingestion job and return a job ID. A separate Celery worker will perform the expensive processing.

I'm also changing video processing to exhaustive frame analysis by default: every decoded frame will be passed to the vision model in chronological batches. If the configured frame limit is exceeded, processing will fail explicitly rather than silently omit frames.

## **2. What changed**

### **A. Exhaustive video understanding**

Implemented

- Every decoded frame is processed.
- Chronological vision batches, default 8 frames.
- Frame-level OCR.
- Timestamp and frame-number provenance.
- Scene/action/relationship analysis.
- Map-reduce summarization into a complete video timeline.
- Explicit failure when the maximum frame limit is exceeded.

Configuration:

```
VIDEO_FRAME_MODE=all
VIDEO_VISION_BATCH_FRAMES=8
MAX_VIDEO_FRAMES=54000
```

### **B. Asynchronous document ingestion**

Implemented

The API no longer performs expensive parsing and embedding synchronously.

**FastAPI Upload**

**S3 + PostgreSQL job + transactional outbox**

**Celery document-worker**

OCR + Vision

Video + Audio

**Structure-aware chunking**

**PostgreSQL parent/child hierarchy**

**Embeddings + ParentChildVectorRetriever**

New endpoints:

| Endpoint                                       | Purpose                 |
| ---------------------------------------------- | ----------------------- |
| `POST /v1/documents/upload`                    | Upload and enqueue      |
| `GET /v1/documents/ingestions/{job_id}`        | Check processing status |
| `POST /v1/documents/ingestions/{job_id}/retry` | Retry failed ingestion  |

### **C. Independent worker deployment**

The Docker Compose stack now has a separate `document-worker` service consuming the `documents` queue.

You can scale document processing independently of compliance reviews.

### **D. Database and reliability**

New migration:

`0007_async_document_jobs`

Includes:

- Durable ingestion job records.
- Tenant-level RLS.
- Duplicate upload protection.
- Celery retry and worker-loss recovery.
- Failed-job tracking.
- Transactional outbox integration.

The existing parent/child hierarchy and deduplicated embedding storage remain connected to `ParentChildVectorRetriever`.

## **3. Validation performed**

Python compilation

Passed

Multimodal parser tests

Passed

Exhaustive video frame tests

Passed

Generated PDF extraction

Passed

Docker Compose validation

Passed

Migration chain validation

Passed

Real PostgreSQL + model E2E

Not executed

**Test results:** 9 local parser/video tests passed. The generated PDF parser smoke test also confirmed chart descriptions on page 1, table extraction on pages 2–3, and diagram interpretation on page 4 using a test vision adapter.

The real-provider integration test is included in:

`tests/integration/test_multimodal_postgres_retrieval_e2e.py`

It generates the PDF and video, processes them with the configured vision model, persists them into PostgreSQL and checks retrieval with page, parent and timestamp provenance.

I haven't claimed that the full integration passed: this environment did not have the required live PostgreSQL, cloud services and model credentials.

## **4. How to run the upgraded project**

```
cp .env.runtime.example .env.runtime

# Configure database, Redis, S3 and model credentials

docker compose up --build -d

docker compose ps

docker compose logs -f api document-worker beat
```

Apply migration if running outside Docker:

```
alembic upgrade head
```

Run the real integration test:

```
RUN_MULTIMODAL_E2E=1 pytest -m integration -q tests/integration
```

**One important cost consideration:** exhaustive video analysis is substantially more expensive than one-second sampling. A 15-minute, 30-fps video can require approximately 3,375 vision requests with batches of eight frames. Keep tenant quotas, worker concurrency and model spending limits in place.

The next step I recommend is running the included real PostgreSQL/model integration test and checking that the chart, table, diagram and video evidence can all be retrieved correctly through your existing LangGraph workflow.