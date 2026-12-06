"""Transactional PostgreSQL parent/child persistence with content-level embedding dedupe."""
from __future__ import annotations
from hashlib import sha256
from uuid import uuid4
import time
import structlog
from sqlalchemy import select, func, update
from app.config import settings
from app.db.models import SourceDocument, ParentChunkRecord, ChildChunkRecord, ChunkContent
from app.retrieval.document_lifecycle import normalize_text
from app.retrieval.hierarchical_chunking import ParentChildChunker, ParentChunk, ChildChunk, HierarchicalChunks
from app.retrieval.ingestion import get_embedder

log = structlog.get_logger(__name__)

class PostgresParentChildIngestor:
    """One upload -> immutable source version -> parent context -> child vectors.

    Exact/content duplicate uploads retain a source-document/provenance record. Child
    text and embeddings are shared by tenant+fingerprint+model; source-specific child
    rows point to the shared content. Tenant RLS is assumed to be set on the session.
    """
    def __init__(self, chunker: ParentChildChunker | None = None):
        self.chunker = chunker or ParentChildChunker(
            parent_size=settings.parent_chunk_size, parent_overlap=settings.parent_chunk_overlap,
            child_size=settings.child_chunk_size, child_overlap=settings.child_chunk_overlap)

    @staticmethod
    async def find_exact_duplicate(db, *, tenant_id: str, logical_document_id: str, raw: bytes):
        """Fast path before S3/OCR/vision: exact same bytes for the same logical doc."""
        raw_hash = sha256(raw).hexdigest()
        return await db.scalar(select(SourceDocument).where(
            SourceDocument.tenant_id == tenant_id,
            SourceDocument.logical_document_id == logical_document_id,
            SourceDocument.raw_sha256 == raw_hash,
        ).order_by(SourceDocument.version.desc()).limit(1))

    def _split_segment(self, text: str, document_id: str, version: int, kind: str, segment_index: int):
        """Use row-group chunking for tables; paragraph/sentence windows otherwise."""
        if kind != "table" or len(text.splitlines()) < 2:
            return self.chunker.split(text, f"{document_id}-s{segment_index}", version)
        lines = text.splitlines(keepends=True)
        header = lines[0].strip()
        rows = lines[1:]
        if not rows:
            return self.chunker.split(text, f"{document_id}-s{segment_index}", version)
        doc_key = sha256(f"{document_id}:{version}:table:{segment_index}".encode()).hexdigest()[:12]
        parents, children = [], []
        row_offset = len(lines[0])
        parent_idx = 0
        cursor = 0
        while cursor < len(rows):
            group, size = [], len(header) + 1
            begin = cursor
            while cursor < len(rows) and (not group or size + len(rows[cursor]) <= self.chunker.parent_size):
                group.append(rows[cursor]); size += len(rows[cursor]); cursor += 1
            group_start = row_offset
            group_end = row_offset + sum(map(len, group))
            parent_id = f"{doc_key}:p:{parent_idx}"
            parent_text = header + "\n" + "".join(group).strip()
            parents.append(ParentChunk(parent_id, document_id, version, parent_text, group_start, group_end))
            child_cursor = 0
            child_idx = 0
            while child_cursor < len(group):
                child_group, child_size = [], len(header) + 1
                child_start_row = child_cursor
                while child_cursor < len(group) and (not child_group or child_size + len(group[child_cursor]) <= self.chunker.child_size):
                    child_group.append(group[child_cursor]); child_size += len(group[child_cursor]); child_cursor += 1
                local_start = group_start + sum(map(len, group[:child_start_row]))
                local_end = local_start + sum(map(len, child_group))
                child_text = header + "\n" + "".join(child_group).strip()
                fp = sha256(normalize_text(child_text).encode()).hexdigest()
                source_text = "".join(child_group).strip()
                children.append(ChildChunk(f"{parent_id}:c:{child_idx}", parent_id,
                    document_id, version, child_text, local_start, local_end, fp, source_text))
                child_idx += 1
            row_offset = group_end
            parent_idx += 1
        return HierarchicalChunks(tuple(parents), tuple(children))

    async def ingest(self, db, *, tenant_id: str, logical_document_id: str,
                     filename: str, object_uri: str, parsed, external_version: str | None = None):
        started = time.perf_counter()
        raw_hash = parsed.sha256
        normalized_payload = "\n".join(
            f"{segment.kind}:{normalize_text(segment.text)}"
            for segment in (parsed.segments or []) if segment.text.strip()
        ) or normalize_text(parsed.text)
        normalized_hash = sha256(normalized_payload.encode()).hexdigest()
        # Serialize source identity/version decisions across workers. Locks are tenant
        # scoped and sorted to avoid lock-order deadlocks for simultaneous aliases.
        lock_keys = sorted((f"{tenant_id}:logical:{logical_document_id}",
                            f"{tenant_id}:content:{normalized_hash}"))
        for identity_lock in lock_keys:
            await db.execute(select(func.pg_advisory_xact_lock(
                func.hashtextextended(identity_lock, 0))))
        existing_raw = await db.scalar(select(SourceDocument).where(
            SourceDocument.tenant_id == tenant_id,
            SourceDocument.raw_sha256 == raw_hash,
            SourceDocument.logical_document_id == logical_document_id,
        ).order_by(SourceDocument.version.desc()).limit(1))
        if existing_raw:
            log.info("document_duplicate_exact_skipped", tenant_id=tenant_id,
                     document_id=existing_raw.id, raw_hash=raw_hash[:16])
            return {"status": "duplicate_exact", "document_id": existing_raw.id,
                    "version": existing_raw.version, "parents": 0, "children": 0,
                    "unique_embeddings_created": 0}

        same_content = await db.scalar(select(SourceDocument).where(
            SourceDocument.tenant_id == tenant_id,
            SourceDocument.normalized_sha256 == normalized_hash,
        ).order_by(SourceDocument.created_at.asc()).limit(1))
        if same_content and same_content.logical_document_id == logical_document_id:
            log.info("document_duplicate_content_skipped", tenant_id=tenant_id,
                     document_id=same_content.id, normalized_hash=normalized_hash[:16])
            return {"status": "duplicate_content_skipped", "document_id": same_content.id,
                    "version": same_content.version, "parents": 0, "children": 0,
                    "unique_embeddings_created": 0}
        if same_content:
            # Keep an alias/source audit record, but do not re-parse into chunks or
            # create child edges for a byte/text-equivalent document under another key.
            same_logical_rows = list((await db.scalars(select(SourceDocument).where(
                SourceDocument.tenant_id == tenant_id,
                SourceDocument.logical_document_id == logical_document_id,
            ))).all())
            alias_version = max((row.version for row in same_logical_rows), default=0) + 1
            alias_id = uuid4().hex
            db.add(SourceDocument(id=alias_id, tenant_id=tenant_id,
                logical_document_id=logical_document_id, version=alias_version,
                external_version=external_version, raw_sha256=raw_hash,
                normalized_sha256=normalized_hash, canonical_document_id=same_content.id,
                object_uri=object_uri, status="duplicate", media_type=parsed.media_type,
                classification=parsed.classification, segment_count=len(parsed.segments)))
            await db.flush()
            log.info("document_duplicate_alias_skipped", tenant_id=tenant_id,
                     alias_document_id=alias_id, canonical_document_id=same_content.id)
            return {"status": "duplicate_document_skipped", "document_id": alias_id,
                    "canonical_document_id": same_content.id, "version": alias_version,
                    "parents": 0, "children": 0, "unique_embeddings_created": 0}
        same_logical = list((await db.scalars(select(SourceDocument).where(
            SourceDocument.tenant_id == tenant_id,
            SourceDocument.logical_document_id == logical_document_id,
        ).order_by(SourceDocument.version))).all())
        version = max((row.version for row in same_logical), default=0) + 1
        previous_ids = [row.id for row in same_logical]
        if previous_ids:
            await db.execute(update(ChildChunkRecord).where(
                ChildChunkRecord.tenant_id == tenant_id,
                ChildChunkRecord.document_id.in_(previous_ids),
            ).values(active=False))
        doc_id = uuid4().hex
        source = SourceDocument(
            id=doc_id, tenant_id=tenant_id, logical_document_id=logical_document_id,
            version=version, external_version=external_version,
            raw_sha256=raw_hash, normalized_sha256=normalized_hash,
            canonical_document_id=(same_content.id if same_content else None),
            object_uri=object_uri, status="processing", media_type=parsed.media_type,
            classification=parsed.classification, segment_count=len(parsed.segments),
        )
        db.add(source)
        await db.flush()

        # Segment-aware hierarchical chunking: never join a PDF page, table, figure,
        # transcript interval or video scene to an unrelated segment.
        parent_rows, child_rows = [], []
        global_offset = 0
        child_payloads: dict[str, str] = {}
        for seg_idx, segment in enumerate(parsed.segments or []):
            segment_text = (segment.text or "").strip()
            if not segment_text:
                continue
            hierarchy = self._split_segment(segment_text, doc_id, version, segment.kind, seg_idx)
            for parent in hierarchy.parents:
                parent_rows.append(ParentChunkRecord(
                    id=parent.parent_id, tenant_id=tenant_id, document_id=doc_id,
                    document_version=version, text=parent.text,
                    start_char=global_offset + parent.start_char,
                    end_char=global_offset + parent.end_char,
                    segment_kind=segment.kind, page=segment.page,
                    timestamp_seconds=segment.timestamp_seconds,
                    timestamp_end_seconds=segment.timestamp_end_seconds,
                    source_ref=(segment.source or "")[:1024] or None,
                ))
            for child in hierarchy.children:
                fp = sha256(normalize_text(child.text).encode()).hexdigest()
                child_payloads.setdefault(fp, child.text)
                child_rows.append(ChildChunkRecord(
                    id=child.child_id, tenant_id=tenant_id, parent_id=child.parent_id,
                    document_id=doc_id, document_version=version,
                    content_fingerprint=fp, start_char=global_offset + child.start_char,
                    end_char=global_offset + child.end_char, active=True,
                    source_text=child.source_text or child.text,
                    segment_kind=segment.kind, page=segment.page,
                    timestamp_seconds=segment.timestamp_seconds,
                    timestamp_end_seconds=segment.timestamp_end_seconds,
                    source_ref=(segment.source or "")[:1024] or None,
                ))
            global_offset += len(segment_text) + 2
        if not parent_rows or not child_rows:
            raise ValueError("No non-empty parent/child chunks produced from extracted segments")
        db.add_all(parent_rows)

        # Serialize each tenant/fingerprint/model creation. Prevents duplicate embedding
        # API calls during concurrent uploads; unique constraint remains final arbiter.
        model_name = settings.embedding_model if settings.embedding_provider.lower() == "openai" else settings.aws_bedrock_embedding_model_id
        embedder = get_embedder()
        missing: list[tuple[str, str]] = []
        for fp, chunk_text in child_payloads.items():
            lock_key = f"{tenant_id}:{fp}:{model_name}"
            await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(lock_key, 0))))
            existing = await db.scalar(select(ChunkContent.id).where(
                ChunkContent.tenant_id == tenant_id,
                ChunkContent.content_fingerprint == fp,
                ChunkContent.embedding_model == model_name,
            ))
            if not existing:
                missing.append((fp, chunk_text))
        vectors = await embedder.embed_documents([text for _, text in missing]) if missing else []
        if len(vectors) != len(missing):
            raise RuntimeError(f"Embedding provider returned {len(vectors)} vectors for {len(missing)} unique chunks")
        created = 0
        for (fp, chunk_text), vector in zip(missing, vectors):
            row = ChunkContent(id=uuid4().hex, tenant_id=tenant_id,
                content_fingerprint=fp, embedding_model=model_name,
                text=chunk_text, embedding=vector)
            db.add(row)
            created += 1
        db.add_all(child_rows)
        source.status = "indexed"
        await db.flush()
        log.info("hierarchical_document_ingested", tenant_id=tenant_id,
                 document_id=doc_id, version=version, duplicate_content=bool(same_content),
                 parent_count=len(parent_rows), child_count=len(child_rows),
                 unique_chunk_contents=len(child_payloads), embeddings_created=created,
                 duration_ms=round((time.perf_counter()-started)*1000, 2))
        return {"status": "duplicate_content_reused_embeddings" if same_content else "ingested",
                "document_id": doc_id, "version": version,
                "canonical_document_id": same_content.id if same_content else doc_id,
                "parents": len(parent_rows), "children": len(child_rows),
                "unique_embeddings_created": created,
                "unique_chunk_contents": len(child_payloads)}
