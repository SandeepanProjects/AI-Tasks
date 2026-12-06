"""Add durable asynchronous document ingestion jobs."""
from alembic import op
import sqlalchemy as sa

revision = "0007_async_document_jobs"
down_revision = "0006_multimodal_provenance"
branch_labels = None
depends_on = None

def upgrade():
    op.create_table(
        "document_ingestion_jobs",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(128), nullable=False),
        sa.Column("logical_document_id", sa.String(128), nullable=False),
        sa.Column("external_version", sa.String(64), nullable=True),
        sa.Column("filename", sa.String(512), nullable=False),
        sa.Column("media_type", sa.String(128), nullable=False),
        sa.Column("bucket", sa.String(256), nullable=False),
        sa.Column("object_key", sa.String(2048), nullable=False),
        sa.Column("object_uri", sa.String(2048), nullable=False),
        sa.Column("raw_sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="queued"),
        sa.Column("task_id", sa.String(128), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("result_json", sa.JSON(), nullable=True),
        sa.Column("error_code", sa.String(128), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("tenant_id", "logical_document_id", "raw_sha256",
                            name="uq_document_job_tenant_logical_raw_hash"),
    )
    op.create_index("ix_document_ingestion_jobs_tenant_id", "document_ingestion_jobs", ["tenant_id"])
    op.create_index("ix_document_ingestion_jobs_logical_document_id", "document_ingestion_jobs", ["logical_document_id"])
    op.create_index("ix_document_ingestion_jobs_status", "document_ingestion_jobs", ["status"])
    op.create_index("ix_document_jobs_tenant_status", "document_ingestion_jobs", ["tenant_id", "status"])
    op.execute("ALTER TABLE document_ingestion_jobs ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE document_ingestion_jobs FORCE ROW LEVEL SECURITY")
    op.execute("CREATE POLICY document_ingestion_jobs_tenant_policy ON document_ingestion_jobs USING (tenant_id = current_setting('app.tenant_id', true)) WITH CHECK (tenant_id = current_setting('app.tenant_id', true))")

def downgrade():
    op.execute("DROP POLICY IF EXISTS document_ingestion_jobs_tenant_policy ON document_ingestion_jobs")
    op.drop_index("ix_document_jobs_tenant_status", table_name="document_ingestion_jobs")
    op.drop_index("ix_document_ingestion_jobs_status", table_name="document_ingestion_jobs")
    op.drop_index("ix_document_ingestion_jobs_logical_document_id", table_name="document_ingestion_jobs")
    op.drop_index("ix_document_ingestion_jobs_tenant_id", table_name="document_ingestion_jobs")
    op.drop_table("document_ingestion_jobs")
