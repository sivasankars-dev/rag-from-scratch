"""Fenced heartbeat and failure transitions; never expose exception text."""
from datetime import timedelta
from sqlalchemy import func, select, update, text
from app.models import IngestionJob
from services.ingestion_manifest_service import _fence


def renew_ingestion_lease(factory, claim, lease_seconds=120):
    if not 0 < lease_seconds <= 3600:
        raise ValueError('invalid_lease_seconds')
    with factory.begin() as s:
        s.execute(text("select set_config('lock_timeout', '1000ms', true)"))
        s.execute(text("select set_config('statement_timeout', '5000ms', true)"))
        # Acquire the row before evaluating the final clock guard: waiting on a
        # row lock must not let an expired token renew using an earlier predicate.
        if s.scalar(select(IngestionJob.id).where(*_fence(claim)).with_for_update()) is None:
            return False
        changed = s.execute(update(IngestionJob).where(*_fence(claim)).values(
            lease_expires_at=func.clock_timestamp()+timedelta(seconds=lease_seconds))
            .execution_options(synchronize_session=False)).rowcount
    return changed == 1


def record_ingestion_failure(factory, claim, *, terminal=False):
    with factory.begin() as s:
        s.execute(text("select set_config('lock_timeout', '1000ms', true)"))
        s.execute(text("select set_config('statement_timeout', '5000ms', true)"))
        job = s.scalar(select(IngestionJob).where(*_fence(claim)).with_for_update())
        if job is None:
            return False
        terminal = terminal or job.attempt_count >= job.max_attempts
        delay = min(300, 5 * 2 ** max(0, job.attempt_count-1))
        changed = s.execute(update(IngestionJob).where(*_fence(claim)).values(
            status='FAILED' if terminal else 'RETRY_WAIT', lease_token=None, lease_expires_at=None,
            staging_receipt=None, last_failure_code='processing_rejected' if terminal else 'processing_failed',
            next_attempt_at=None if terminal else func.clock_timestamp()+timedelta(seconds=delay))
            .execution_options(synchronize_session=False)).rowcount
    return changed == 1
