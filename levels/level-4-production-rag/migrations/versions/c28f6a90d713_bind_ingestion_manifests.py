"""Bind immutable manifest artifacts without changing upload/version status."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "c28f6a90d713"
down_revision = "91ac2d38f604"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ingestion_jobs", sa.Column("manifest_key", sa.String(1024)))
    op.add_column("ingestion_jobs", sa.Column("manifest_sha256", sa.String(64)))
    op.add_column("ingestion_jobs", sa.Column("manifest_profile", JSONB(none_as_null=True)))
    op.create_check_constraint("ck_ingestion_job_manifest", "ingestion_jobs", "(manifest_key IS NULL AND manifest_sha256 IS NULL AND manifest_profile IS NULL) OR (manifest_key IS NOT NULL AND length(trim(manifest_key)) > 0 AND manifest_sha256 IS NOT NULL AND manifest_sha256 ~ '^[0-9a-f]{64}$' AND manifest_profile IS NOT NULL)")


def downgrade():
    op.drop_constraint("ck_ingestion_job_manifest", "ingestion_jobs", type_="check")
    for column in ("manifest_profile", "manifest_sha256", "manifest_key"):
        op.drop_column("ingestion_jobs", column)
