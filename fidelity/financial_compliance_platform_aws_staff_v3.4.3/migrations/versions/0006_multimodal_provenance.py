"""Persist segment-level provenance for multimodal parent/child chunks."""
from alembic import op
import sqlalchemy as sa

revision = "0006_multimodal_provenance"
down_revision = "0005_document_hierarchy"
branch_labels = None
depends_on = None

def upgrade():
    for table in ("parent_chunks", "child_chunks"):
        op.add_column(table, sa.Column("segment_kind", sa.String(48), nullable=False, server_default="text"))
        op.add_column(table, sa.Column("page", sa.Integer(), nullable=True))
        op.add_column(table, sa.Column("timestamp_seconds", sa.Float(), nullable=True))
        op.add_column(table, sa.Column("timestamp_end_seconds", sa.Float(), nullable=True))
        op.add_column(table, sa.Column("source_ref", sa.String(1024), nullable=True))
    op.add_column("child_chunks", sa.Column("source_text", sa.Text(), nullable=True))
    op.add_column("source_documents", sa.Column("external_version", sa.String(64), nullable=True))
    op.add_column("source_documents", sa.Column("media_type", sa.String(128), nullable=True))
    op.add_column("source_documents", sa.Column("classification", sa.String(64), nullable=True))
    op.add_column("source_documents", sa.Column("segment_count", sa.Integer(), nullable=False, server_default="0"))
    op.create_index("ix_child_chunks_tenant_active", "child_chunks", ["tenant_id", "active"])

def downgrade():
    op.drop_index("ix_child_chunks_tenant_active", table_name="child_chunks")
    for table in ("source_documents", "child_chunks", "parent_chunks"):
        cols = ("media_type", "classification", "segment_count", "external_version") if table == "source_documents" else (("segment_kind", "page", "timestamp_seconds", "timestamp_end_seconds", "source_ref", "source_text") if table == "child_chunks" else ("segment_kind", "page", "timestamp_seconds", "timestamp_end_seconds", "source_ref"))
        for col in reversed(cols):
            op.drop_column(table, col)
