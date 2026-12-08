"""Durable bounded retries. Existing running leases count as one attempt."""
from alembic import op
import sqlalchemy as sa
revision = 'a51c3e92d047'
down_revision = 'f40b2d81c936'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('ingestion_jobs', sa.Column('attempt_count', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('ingestion_jobs', sa.Column('max_attempts', sa.Integer(), nullable=False, server_default='4'))
    op.add_column('ingestion_jobs', sa.Column('next_attempt_at', sa.DateTime(timezone=True)))
    op.add_column('ingestion_jobs', sa.Column('last_failure_code', sa.String(64)))
    op.execute("UPDATE ingestion_jobs SET attempt_count=1 WHERE status IN ('RUNNING', 'SUCCEEDED')")
    op.drop_constraint('ck_ingestion_job_status', 'ingestion_jobs', type_='check')
    op.create_check_constraint('ck_ingestion_job_status', 'ingestion_jobs', "status IN ('PENDING', 'RUNNING', 'RETRY_WAIT', 'SUCCEEDED', 'FAILED')")
    op.create_check_constraint('ck_ingestion_job_attempts', 'ingestion_jobs', 'attempt_count >= 0 AND max_attempts > 0 AND attempt_count <= max_attempts')


def downgrade():
    # Do not silently resurrect failed/retry-wait jobs on rollback.
    op.execute("DO $$ BEGIN IF EXISTS (SELECT 1 FROM ingestion_jobs WHERE status IN ('FAILED','RETRY_WAIT')) THEN RAISE EXCEPTION 'Resolve retry states before downgrade'; END IF; END $$")
    op.drop_constraint('ck_ingestion_job_attempts', 'ingestion_jobs', type_='check')
    op.drop_constraint('ck_ingestion_job_status', 'ingestion_jobs', type_='check')
    op.create_check_constraint('ck_ingestion_job_status', 'ingestion_jobs', "status IN ('PENDING','RUNNING','SUCCEEDED')")
    for column in ('last_failure_code','next_attempt_at','max_attempts','attempt_count'):
        op.drop_column('ingestion_jobs', column)
