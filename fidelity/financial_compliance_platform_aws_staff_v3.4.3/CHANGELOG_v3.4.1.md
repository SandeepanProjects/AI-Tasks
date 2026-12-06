# v3.4.1 changes

- Added structured JSON logging and request correlation context.
- Added optional OpenTelemetry trace export and API request spans.
- Instrumented LangGraph nodes, Deep Agent tasks, MCP policy search and Celery workers.
- Added text/HTML/PDF/image/video extraction, PDF table extraction, PDF embedded-image OCR,
  standalone image OCR, video audio transcription and sampled-frame OCR.
- Added segment-aware chunks carrying modality, page, timestamp and source provenance.
- Connected parser-produced chunks to the existing policy embedding/indexing path.
- Added multimodal Docker build dependencies and five parser tests.

See `docs/MULTIMODAL_INGESTION_AND_LOGGING.md` for setup and limitations.
