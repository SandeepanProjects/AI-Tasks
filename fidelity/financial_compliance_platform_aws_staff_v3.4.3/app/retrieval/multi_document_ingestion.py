"""Idempotent batch ingestion orchestration.

Adapters are injected so the same pipeline can target S3/Textract/Bedrock or local
storage. A durable job/outbox record is required in production; this class is the
deterministic orchestration unit called by a Celery task.
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Protocol, Sequence
from app.retrieval.document_lifecycle import DocumentIdentityRegistry, ChunkDeduplicator
from app.retrieval.hierarchical_chunking import ParentChildChunker

@dataclass(frozen=True)
class IngestionItem:
    filename: str
    media_type: str
    content: bytes
    logical_document_id: str

@dataclass(frozen=True)
class IngestionResult:
    logical_document_id: str
    status: str
    version: int
    parent_count: int
    child_count: int
    duplicate: bool
    error: str | None = None

class Extractor(Protocol):
    async def extract(self, content: bytes, filename: str, media_type: str) -> str: ...
class Sink(Protocol):
    async def persist(self, tenant_id: str, identity, hierarchy, unique_children) -> None: ...

class MultiDocumentIngestion:
    def __init__(self, extractor: Extractor, sink: Sink, *, registry=None, chunker=None):
        self.extractor, self.sink = extractor, sink
        self.registry = registry or DocumentIdentityRegistry()
        self.chunker = chunker or ParentChildChunker()

    async def ingest(self, tenant_id: str, items: Sequence[IngestionItem], *, fail_fast: bool = False):
        if not items:
            raise ValueError("at least one document is required")
        results = []
        for item in items:
            try:
                text = await self.extractor.extract(item.content, item.filename, item.media_type)
                identity = self.registry.register(tenant_id, item.logical_document_id, item.content, text)
                if identity.is_exact_duplicate or identity.is_content_duplicate:
                    if identity.canonical_document_id and identity.canonical_document_id != item.logical_document_id:
                        linker = getattr(self.sink, "link_duplicate", None)
                        if linker is None:
                            raise RuntimeError("sink must implement link_duplicate to preserve duplicate document provenance")
                        await linker(tenant_id, identity)
                        status = "duplicate_linked"
                    else:
                        status = "duplicate_skipped"
                    results.append(IngestionResult(item.logical_document_id, status,
                                                   identity.version, 0, 0, True))
                    continue
                hierarchy = self.chunker.split(text, item.logical_document_id, identity.version)
                unique = ChunkDeduplicator.unique(c.text for c in hierarchy.children)
                await self.sink.persist(tenant_id, identity, hierarchy, unique)
                results.append(IngestionResult(item.logical_document_id, "ingested",
                                               identity.version, len(hierarchy.parents),
                                               len(hierarchy.children), False))
            except Exception as exc:
                if fail_fast:
                    raise
                results.append(IngestionResult(item.logical_document_id, "failed", 0, 0, 0,
                                               False, type(exc).__name__))
        return results
