"""Add durable ingestion jobs; no backfill or READY semantic changes."""
from alembic import op
import sqlalchemy as sa

revision = "91ac2d38f604"
down_revision = "7b9c2d4e6f80"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ingestion_jobs",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("processing_profile", sa.String(128), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="PENDING"),
        sa.Column("lease_token", sa.Uuid(), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["tenant_id", "document_id"], ["documents.tenant_id", "documents.id"], name="fk_ingestion_job_document"),
        sa.ForeignKeyConstraint(["document_id", "version_id"], ["document_versions.document_id", "document_versions.id"], name="fk_ingestion_job_version"),
        sa.UniqueConstraint("version_id", "processing_profile", name="uq_ingestion_job_version_profile"),
        sa.CheckConstraint("status IN ('PENDING', 'RUNNING', 'SUCCEEDED')", name="ck_ingestion_job_status"),
        sa.CheckConstraint("length(trim(processing_profile)) > 0", name="ck_ingestion_job_profile"),
        sa.CheckConstraint("(status = 'RUNNING' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) OR (status <> 'RUNNING' AND lease_token IS NULL AND lease_expires_at IS NULL)", name="ck_ingestion_job_lease"),
    )
    op.create_index("ix_ingestion_jobs_claim", "ingestion_jobs", ["processing_profile", "status", "created_at"])


def downgrade():
    op.drop_table("ingestion_jobs")
