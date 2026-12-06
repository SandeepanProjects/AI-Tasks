"""Document versions, parent-child chunks and deduplicated embedding content."""
from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

revision = "0005_document_hierarchy"
down_revision = "0004_evidence_ledger"
branch_labels = None
depends_on = None

def _tenant_rls(table: str, policy: str):
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY {policy} ON {table} USING (tenant_id = current_setting('app.tenant_id', true)) WITH CHECK (tenant_id = current_setting('app.tenant_id', true))")

def upgrade():
    op.create_table(
        "source_documents",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("logical_document_id", sa.String(128), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("raw_sha256", sa.String(64), nullable=False),
        sa.Column("normalized_sha256", sa.String(64), nullable=False),
        sa.Column("canonical_document_id", sa.String(128), nullable=True),
        sa.Column("object_uri", sa.String(2048), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="uploaded"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("tenant_id", "logical_document_id", "version",
                            name="uq_source_document_logical_version"),
    )
    op.create_index("ix_source_documents_tenant_id", "source_documents", ["tenant_id"])
    op.create_index("ix_source_documents_logical_document_id", "source_documents", ["logical_document_id"])
    op.create_index("ix_source_documents_normalized_sha256", "source_documents", ["normalized_sha256"])
    op.create_index("ix_source_documents_tenant_raw_hash", "source_documents", ["tenant_id", "raw_sha256"])
    op.create_index("ix_source_documents_tenant_normalized_hash", "source_documents", ["tenant_id", "normalized_sha256"])
    op.create_index("ix_source_documents_canonical_document_id", "source_documents", ["canonical_document_id"])
    op.create_table(
        "parent_chunks",
        sa.Column("id", sa.String(160), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("document_id", sa.String(128), nullable=False),
        sa.Column("document_version", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("start_char", sa.Integer(), nullable=False),
        sa.Column("end_char", sa.Integer(), nullable=False),
    )
    op.create_index("ix_parent_chunks_tenant_id", "parent_chunks", ["tenant_id"])
    op.create_index("ix_parent_chunks_document_id", "parent_chunks", ["document_id"])
    op.create_index("ix_parent_chunks_id", "parent_chunks", ["id"])
    op.create_table(
        "chunk_contents",
        sa.Column("id", sa.String(160), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("content_fingerprint", sa.String(64), nullable=False),
        sa.Column("embedding_model", sa.String(128), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("embedding", Vector(1536), nullable=True),
        sa.UniqueConstraint("tenant_id", "content_fingerprint", "embedding_model",
                            name="uq_chunk_content_tenant_fingerprint_model"),
    )
    op.create_index("ix_chunk_contents_tenant_id", "chunk_contents", ["tenant_id"])
    op.create_index("ix_chunk_contents_content_fingerprint", "chunk_contents", ["content_fingerprint"])
    op.execute("CREATE INDEX ix_chunk_contents_embedding_hnsw ON chunk_contents USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)")
    op.create_table(
        "child_chunks",
        sa.Column("id", sa.String(160), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("parent_id", sa.String(160), nullable=False),
        sa.Column("document_id", sa.String(128), nullable=False),
        sa.Column("document_version", sa.Integer(), nullable=False),
        sa.Column("content_fingerprint", sa.String(64), nullable=False),
        sa.Column("start_char", sa.Integer(), nullable=False),
        sa.Column("end_char", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.create_index("ix_child_chunks_tenant_id", "child_chunks", ["tenant_id"])
    op.create_index("ix_child_chunks_parent_id", "child_chunks", ["parent_id"])
    op.create_index("ix_child_chunks_document_id", "child_chunks", ["document_id"])
    op.create_index("ix_child_chunks_content_fingerprint", "child_chunks", ["content_fingerprint"])
    for table, policy in [
        ("source_documents", "source_documents_tenant_policy"),
        ("parent_chunks", "parent_chunks_tenant_policy"),
        ("chunk_contents", "chunk_contents_tenant_policy"),
        ("child_chunks", "child_chunks_tenant_policy"),
    ]:
        _tenant_rls(table, policy)

def downgrade():
    for table, policy in [
        ("child_chunks", "child_chunks_tenant_policy"),
        ("chunk_contents", "chunk_contents_tenant_policy"),
        ("parent_chunks", "parent_chunks_tenant_policy"),
        ("source_documents", "source_documents_tenant_policy"),
    ]:
        op.execute(f"DROP POLICY IF EXISTS {policy} ON {table}")
        op.drop_table(table)
