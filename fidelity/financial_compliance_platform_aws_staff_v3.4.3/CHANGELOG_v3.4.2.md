# v3.4.2 — Multimodal vision + persistent hierarchical RAG

- Added OpenAI and Amazon Bedrock vision providers for chart, diagram, image and visual relationship interpretation.
- Added chronological multi-frame video clip interpretation, frame OCR, Whisper transcript timestamps and scene time ranges.
- Added row-group table chunking with repeated headers and structure-aware parent/child chunking per modality segment.
- Connected document uploads to `source_documents`, `parent_chunks`, `child_chunks` and `chunk_contents` instead of legacy Policy chunk storage.
- Added raw/normalized duplicate detection, canonical aliases, tenant-scoped content fingerprints, advisory-lock-protected embedding deduplication and unique constraints.
- Added page, segment type, source reference and video start/end timestamps to parent/child provenance.
- Wired `ParentChildVectorRetriever` into the LangGraph retrieval loader, retaining legacy Policy retrieval as a fallback.
- Added migration `0006_multimodal_provenance`.

## Deployment

```bash
pip install -e '.[aws,multimodal,observability,agentic]'
alembic upgrade head
```

Set `VISION_PROVIDER=openai` and `OPENAI_API_KEY`, or set `VISION_PROVIDER=bedrock` and configure AWS credentials plus a vision-capable Claude model. FFmpeg/ffprobe are required for video decoding; `faster-whisper` is optional for audio transcription. The current upload route is synchronous and should be moved to a dedicated Celery ingestion queue before high-volume production use.
