"""Record verified staging only; no activation or READY changes."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = "e39a1c70b825"
down_revision = "c28f6a90d713"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("ingestion_jobs", sa.Column("staging_receipt", JSONB(none_as_null=True)))


def downgrade():
    op.drop_column("ingestion_jobs", "staging_receipt")
