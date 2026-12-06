from datetime import datetime
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy import String, Text, Boolean, JSON, DateTime, func, UniqueConstraint, Index
from pgvector.sqlalchemy import Vector


class Base(DeclarativeBase):
    pass


class Policy(Base):
    __tablename__ = "policies"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "code",
            "version",
            "title",
            name="uq_policy_tenant_code_version_chunk",
        ),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True)
    code: Mapped[str] = mapped_column(String(128))
    version: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(512))
    text: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    embedding: Mapped[list | None] = mapped_column(Vector(1536), nullable=True)
    document_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    chunk_index: Mapped[int] = mapped_column(default=0, nullable=False)
    source_uri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Review(Base):
    __tablename__ = "reviews"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True)
    created_by: Mapped[str] = mapped_column(String(256))
    status: Mapped[str] = mapped_column(String(32), index=True)
    input_text: Mapped[str] = mapped_column(Text)
    result_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    thread_id: Mapped[str] = mapped_column(String(128), unique=True)
    worker_lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    worker_task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True)
    review_id: Mapped[str] = mapped_column(String(64), index=True)
    actor_id: Mapped[str] = mapped_column(String(256))
    event_type: Mapped[str] = mapped_column(String(128))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True)
    aggregate_id: Mapped[str] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(128), index=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key", name="uq_idempotency_tenant_key"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(256))
    request_hash: Mapped[str] = mapped_column(String(64))
    resource_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

class EvidenceLedgerEntry(Base):
    """Append-only evidence provenance. Enforce writes through a restricted repository role in production."""
    __tablename__ = "evidence_ledger"
    __table_args__ = (UniqueConstraint("tenant_id", "evidence_id", name="uq_evidence_tenant_id"),)
    evidence_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True)
    review_id: Mapped[str] = mapped_column(String(64), index=True)
    document_id: Mapped[str] = mapped_column(String(128), index=True)
    document_version: Mapped[str] = mapped_column(String(64))
    chunk_id: Mapped[str] = mapped_column(String(128))
    page: Mapped[int | None] = mapped_column(nullable=True)
    section: Mapped[str | None] = mapped_column(String(512), nullable=True)
    start_char: Mapped[int] = mapped_column(nullable=False)
    end_char: Mapped[int] = mapped_column(nullable=False)
    quote: Mapped[str] = mapped_column(Text)
    quote_sha256: Mapped[str] = mapped_column(String(64))
    retrieval_method: Mapped[str] = mapped_column(String(64))
    retrieval_score: Mapped[float] = mapped_column(nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SourceDocument(Base):
    """Logical document and immutable content version metadata."""
    __tablename__ = "source_documents"
    __table_args__ = (
        Index("ix_source_documents_tenant_raw_hash", "tenant_id", "raw_sha256"),
        Index("ix_source_documents_tenant_normalized_hash", "tenant_id", "normalized_sha256"),
        UniqueConstraint("tenant_id", "logical_document_id", "version",
                         name="uq_source_document_logical_version"),
    )
    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True)
    logical_document_id: Mapped[str] = mapped_column(String(128), index=True)
    version: Mapped[int] = mapped_column(nullable=False)
    external_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    raw_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    normalized_sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    canonical_document_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    object_uri: Mapped[str] = mapped_column(String(2048), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="uploaded")
    media_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    classification: Mapped[str | None] = mapped_column(String(64), nullable=True)
    segment_count: Mapped[int] = mapped_column(default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ParentChunkRecord(Base):
    __tablename__ = "parent_chunks"
    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True)
    document_id: Mapped[str] = mapped_column(String(128), index=True)
    document_version: Mapped[int] = mapped_column(nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    start_char: Mapped[int] = mapped_column(nullable=False)
    end_char: Mapped[int] = mapped_column(nullable=False)
    segment_kind: Mapped[str] = mapped_column(String(48), nullable=False, default="text")
    page: Mapped[int | None] = mapped_column(nullable=True)
    timestamp_seconds: Mapped[float | None] = mapped_column(nullable=True)
    timestamp_end_seconds: Mapped[float | None] = mapped_column(nullable=True)
    source_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)


class ChunkContent(Base):
    """Tenant-scoped deduplicated embedding payload, independent of provenance."""
    __tablename__ = "chunk_contents"
    __table_args__ = (UniqueConstraint("tenant_id", "content_fingerprint", "embedding_model",
                                      name="uq_chunk_content_tenant_fingerprint_model"),)
    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True)
    content_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(128), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[list | None] = mapped_column(Vector(1536), nullable=True)


class ChildChunkRecord(Base):
    """A source-specific child-to-parent provenance edge."""
    __tablename__ = "child_chunks"
    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True)
    parent_id: Mapped[str] = mapped_column(String(160), index=True)
    document_id: Mapped[str] = mapped_column(String(128), index=True)
    document_version: Mapped[int] = mapped_column(nullable=False)
    content_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    source_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_char: Mapped[int] = mapped_column(nullable=False)
    end_char: Mapped[int] = mapped_column(nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    segment_kind: Mapped[str] = mapped_column(String(48), nullable=False, default="text")
    page: Mapped[int | None] = mapped_column(nullable=True)
    timestamp_seconds: Mapped[float | None] = mapped_column(nullable=True)
    timestamp_end_seconds: Mapped[float | None] = mapped_column(nullable=True)
    source_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)


class DocumentIngestionJob(Base):
    """Durable asynchronous upload/parse/index job; payload contains no document bytes."""
    __tablename__ = "document_ingestion_jobs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "logical_document_id", "raw_sha256",
                         name="uq_document_job_tenant_logical_raw_hash"),
        Index("ix_document_jobs_tenant_status", "tenant_id", "status"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(128), index=True)
    logical_document_id: Mapped[str] = mapped_column(String(128), index=True)
    external_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    filename: Mapped[str] = mapped_column(String(512))
    media_type: Mapped[str] = mapped_column(String(128))
    bucket: Mapped[str] = mapped_column(String(256))
    object_key: Mapped[str] = mapped_column(String(2048))
    object_uri: Mapped[str] = mapped_column(String(2048))
    raw_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", index=True)
    task_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempts: Mapped[int] = mapped_column(nullable=False, default=0)
    result_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
