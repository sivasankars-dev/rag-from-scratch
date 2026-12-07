"""Verified vector publications; no READY rewrite or automatic backfill."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = 'f40b2d81c936'
down_revision = 'e39a1c70b825'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('document_publications',
        sa.Column('document_id', sa.Uuid(), primary_key=True),
        sa.Column('tenant_id', sa.Uuid(), nullable=False),
        sa.Column('version_id', sa.Uuid(), nullable=False),
        sa.Column('publication_id', sa.Uuid(), nullable=False),
        sa.Column('claim', JSONB(), nullable=False),
        sa.Column('manifest_key', sa.String(1024), nullable=False),
        sa.Column('manifest_sha256', sa.String(64), nullable=False),
        sa.Column('manifest_profile', JSONB(), nullable=False),
        sa.Column('receipt', JSONB(), nullable=False),
        sa.ForeignKeyConstraint(['tenant_id','document_id'], ['documents.tenant_id','documents.id'], name='fk_publication_document'),
        sa.ForeignKeyConstraint(['document_id','version_id'], ['document_versions.document_id','document_versions.id'], name='fk_publication_version'),
        sa.UniqueConstraint('publication_id', name='uq_publication_identity'))


def downgrade():
    op.drop_table('document_publications')
