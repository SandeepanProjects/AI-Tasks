import structlog
from typing import Protocol
from sqlalchemy import select, or_
from app.db.models import Policy

log = structlog.get_logger(__name__)

class Embedder(Protocol):
    async def embed_query(self, text: str) -> list[float]: ...
    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
class RetrievalStrategy(Protocol):
    async def retrieve(self, db, tenant_id: str, query: str, limit: int) -> list[Policy]: ...

class KeywordStrategy:
    async def retrieve(self, db, tenant_id, query, limit):
        terms = [term for term in query.lower().split() if len(term) > 2][:10]
        stmt = select(Policy).where(Policy.tenant_id == tenant_id, Policy.active.is_(True))
        if terms:
            stmt = stmt.where(or_(*[Policy.text.ilike(f"%{term}%") | Policy.title.ilike(f"%{term}%") for term in terms]))
        return list((await db.scalars(stmt.limit(limit))).all())

class VectorStrategy:
    def __init__(self, embedder): self.embedder = embedder
    async def retrieve(self, db, tenant_id, query, limit):
        vector = await self.embedder.embed_query(query)
        stmt = select(Policy).where(Policy.tenant_id == tenant_id, Policy.active.is_(True), Policy.embedding.is_not(None)).order_by(Policy.embedding.cosine_distance(vector)).limit(limit)
        return list((await db.scalars(stmt)).all())

class HybridStrategy:
    """Reciprocal-rank fusion of vector and lexical retrieval."""
    def __init__(self, vector, keyword, rrf_k=60): self.vector, self.keyword, self.rrf_k = vector, keyword, rrf_k
    async def retrieve(self, db, tenant_id, query, limit):
        try:
            vector_rows = await self.vector.retrieve(db, tenant_id, query, limit * 2)
        except Exception as exc:
            log.warning("vector_retrieval_failed_using_keyword", error_type=type(exc).__name__)
            return await self.keyword.retrieve(db, tenant_id, query, limit)
        lexical_rows = await self.keyword.retrieve(db, tenant_id, query, limit * 2)
        scores = {}
        rows = {}
        for ranked in (vector_rows, lexical_rows):
            for rank, row in enumerate(ranked, start=1):
                rows[row.id] = row
                scores[row.id] = scores.get(row.id, 0.0) + 1.0 / (self.rrf_k + rank)
        return [rows[key] for key in sorted(scores, key=scores.get, reverse=True)[:limit]]

class FallbackStrategy:
    def __init__(self, primary, fallback): self.primary, self.fallback = primary, fallback
    async def retrieve(self, db, tenant_id, query, limit):
        try:
            rows = await self.primary.retrieve(db, tenant_id, query, limit)
            return rows if rows else await self.fallback.retrieve(db, tenant_id, query, limit)
        except Exception as exc:
            log.warning("primary_retrieval_failed", error_type=type(exc).__name__)
            return await self.fallback.retrieve(db, tenant_id, query, limit)


class ParentChildVectorRetriever:
    """Retrieve child vectors, then expand to unique parent context.

    ACL and tenant predicates are applied in SQL before vector ranking. The returned
    hit retains child IDs/offsets for citation even though parent text is used as
    generation context.
    """
    def __init__(self, embedder, reranker=None, embedding_model: str | None = None):
        self.embedder, self.reranker = embedder, reranker
        if embedding_model is None:
            from app.config import settings
            embedding_model = (settings.embedding_model if settings.embedding_provider.lower() == "openai"
                               else settings.aws_bedrock_embedding_model_id)
        self.embedding_model = embedding_model

    async def retrieve(self, db, tenant_id: str, query: str, limit: int = 8,
                       authorized_document_ids: list[str] | None = None):
        from dataclasses import dataclass
        from sqlalchemy import select
        from app.db.models import ChildChunkRecord, ChunkContent, ParentChunkRecord

        @dataclass
        class Hit:
            child_id: str
            parent_id: str
            document_id: str
            document_version: int
            child_text: str
            citation_text: str
            parent_text: str
            start_char: int
            end_char: int
            segment_kind: str
            page: int | None
            timestamp_seconds: float | None
            timestamp_end_seconds: float | None
            source_ref: str | None
            score: float | None = None

        vector = await self.embedder.embed_query(query)
        stmt = (
            select(ChildChunkRecord, ChunkContent)
            .join(ChunkContent, (ChunkContent.tenant_id == ChildChunkRecord.tenant_id)
                  & (ChunkContent.content_fingerprint == ChildChunkRecord.content_fingerprint))
            .where(ChildChunkRecord.tenant_id == tenant_id,
                   ChildChunkRecord.active.is_(True),
                   ChunkContent.embedding.is_not(None))
        )
        if self.embedding_model:
            stmt = stmt.where(ChunkContent.embedding_model == self.embedding_model)
        if authorized_document_ids is not None:
            if not authorized_document_ids:
                return []
            stmt = stmt.where(ChildChunkRecord.document_id.in_(authorized_document_ids))
        stmt = stmt.order_by(ChunkContent.embedding.cosine_distance(vector)).limit(max(limit * 4, limit))
        rows = (await db.execute(stmt)).all()
        if not rows:
            return []
        parent_ids = list(dict.fromkeys(child.parent_id for child, _ in rows))
        parents_stmt = select(ParentChunkRecord).where(
            ParentChunkRecord.tenant_id == tenant_id,
            ParentChunkRecord.id.in_(parent_ids),
        )
        parents = {p.id: p for p in (await db.scalars(parents_stmt)).all()}
        hits = [
            Hit(child.id, child.parent_id, child.document_id, child.document_version,
                content.text, child.source_text or content.text, parents[child.parent_id].text,
                child.start_char, child.end_char,
                child.segment_kind, child.page, child.timestamp_seconds,
                child.timestamp_end_seconds, child.source_ref)
            for child, content in rows if child.parent_id in parents
        ]
        if self.reranker is not None:
            hits = await self.reranker.rerank(query, hits, top_k=limit)
        return hits[:limit]
