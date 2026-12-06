# Multimodal ingestion, parent-child indexing and observability (base v3.4.2; superseded by v3.4.3 async worker)

## Processing architecture

`POST /v1/documents/upload` stores the immutable original in the tenant S3 prefix and commits a durable ingestion job plus outbox event. It returns HTTP 202; the dedicated Celery `document-worker` parses typed segments and writes the source/version and hierarchy into PostgreSQL. The upload endpoint does not parse or embed in the request path and does not index these uploads into the legacy `policies` table. See `docs/ASYNC_MULTIMODAL_INGESTION_3_4_3.md`.

| Source | Extraction and semantic interpretation | Provenance |
|---|---|---|
| TXT | UTF-8 extraction; paragraph/sentence-aware chunking | document offsets |
| HTML | HTMLParser text and table rows; image alt text | table identity |
| Native PDF | PyMuPDF text, page boundaries, table extraction | page + table number |
| Scanned PDF | AWS Textract OCR | page/source where supplied by extractor |
| PDF embedded images | OCR + configured vision model for charts, diagrams, labels and relationships | page + embedded image index |
| PNG/JPEG/TIFF/BMP | OCR + configured vision model | source filename |
| MP4/MOV/MKV/WebM | Whisper audio transcript when installed + OCR on every processed frame + ordered vision analysis of every decoded frame by default + map-reduced timeline summary | transcript/frame/scene/timeline start and end timestamps |

Vision supports `VISION_PROVIDER=openai` with `VISION_MODEL` (default `gpt-4.1-mini`) and `OPENAI_API_KEY`, or `VISION_PROVIDER=bedrock` using the configured Bedrock Claude multimodal chat model and AWS credentials. Image and video uploads fail explicitly if no vision provider is configured; OCR alone is not reported as semantic image understanding. PDF pages with embedded images or vector drawings/charts are rendered/interpreted by the vision model; native table extraction remains structured and page-aware. Video defaults to `VIDEO_FRAME_MODE=all`: every successfully decoded frame is sent to the vision model in chronological batches (`VIDEO_VISION_BATCH_FRAMES`, default eight). Each batch is persisted with frame-number and timestamp provenance, and a map-reduce pass synthesizes a document-level visual timeline. `MAX_VIDEO_FRAMES` is a fail-closed safety ceiling. `VIDEO_FRAME_MODE=interval` is an explicit non-exhaustive cost/latency trade-off. Whisper is optional for silent video and requires `faster-whisper` for audio transcripts.

## Chunking strategy

- Each extracted modality remains a separate segment. Chunks never cross page, table, image, transcript or video-frame boundaries.
- Text uses paragraph/newline/sentence-aware parent-child windows (default parent 2,400 chars with 200 overlap; child 600 chars with 80 overlap).
- Tables use row-group chunks and repeat the column header in each child payload so a retrieved row retains column meaning.
- Image/chart/diagram descriptions become typed `image_understanding` segments; OCR text is kept separately.
- Video transcripts and scene descriptions preserve timestamps and are chunked independently.
- Parent chunks provide coherent context; child chunks are the vector retrieval units.

## PostgreSQL persistence and duplicate handling

Migration `0006_multimodal_provenance` adds `segment_kind`, `page`, `timestamp_seconds`, and `source_ref` to parent/child rows, plus source media/classification metadata.

- `source_documents`: one row per logical document version, raw SHA-256, normalized extracted-content SHA-256, S3 URI and canonical duplicate reference.
- `parent_chunks`: parent context windows and provenance.
- `child_chunks`: source-specific child-to-parent edges, original-source citation text, offsets and modality/page/timestamp provenance. Table embedding text repeats the header, while `source_text` keeps the original row text for accurate evidence quotes.
- `chunk_contents`: tenant-scoped unique `(content_fingerprint, embedding_model)` payload with one embedding shared by all source-specific child edges.

Exact duplicate bytes for the same logical document are detected by the upload route before S3 storage, OCR, vision calls or chunk persistence. Same normalized content for the same logical document is also skipped. A duplicate under another logical document gets a lightweight source-document alias pointing at the canonical document and is not chunked again. Repeated child chunks within one non-duplicate document, and overlapping chunks across distinct documents, create only one embedding payload per tenant/fingerprint/model while retaining source-specific child-to-parent provenance edges. PostgreSQL transaction advisory locks serialize source identity/version decisions and embedding creation; the `chunk_contents` unique constraint is the final concurrency guard for embedding payloads. The deduplication boundary is tenant-scoped intentionally to prevent cross-tenant content disclosure.

## Retrieval wiring

`app/graph/runtime.py::_loader` now calls `ParentChildVectorRetriever` first. It embeds the query, filters by tenant, active child edges and configured embedding model, ranks child vectors, then expands hits to unique parent context. Returned evidence includes child ID, parent ID, page, timestamp start/end, source reference and offsets. The legacy `Policy` hybrid retriever is retained only as a backward-compatible fallback for old records.

## Apply and run

```bash
pip install -e '.[aws,multimodal,observability,agentic]'
# Set OPENAI_API_KEY, VISION_MODEL, AWS_S3_BUCKET and database credentials.
alembic upgrade head
```

The Docker image installs FFmpeg/ffprobe and Tesseract. The v3.4.3 deployment adds a dedicated Celery `documents` queue and separate `document-worker` service. Poll `GET /v1/documents/ingestions/{job_id}` for status and use `POST /v1/documents/ingestions/{job_id}/retry` for terminal failures. Keep malware scanning, file signature validation, per-tenant quotas and provider spend controls enabled in production. Vision output is a model-generated interpretation: verify extracted chart numbers and compliance-critical relationships against source evidence or human review before making decisions.

## Operational logs

Logs include tenant-safe document identifiers/hash prefixes, stage, duration, segment/chunk counts and failure types. Do not log source text, image bytes, transcripts or model prompts. OpenTelemetry configuration remains as described in the platform operations guide.
