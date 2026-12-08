"""Database-only job foundation. No parsing, worker loop, or publication."""
from dataclasses import dataclass
from datetime import timedelta
import math
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from app.models import IngestionJob

# Extraction profile defined in pdf_ingestion; not a serving/indexing profile.
DEFAULT_PROCESSING_PROFILE = "pdf-ingestion-v2"


def enqueue_ingestion_job(session, *, tenant_id, document_id, version_id,
                          processing_profile=DEFAULT_PROCESSING_PROFILE):
    """Participate in the caller's upload transaction; never commit here."""
    session.execute(insert(IngestionJob).values(
        id=uuid4(), tenant_id=tenant_id, document_id=document_id,
        version_id=version_id, processing_profile=processing_profile,
    ).on_conflict_do_nothing(constraint="uq_ingestion_job_version_profile"))


@dataclass(frozen=True)
class IngestionClaim:
    job_id: UUID
    tenant_id: UUID
    document_id: UUID
    version_id: UUID
    processing_profile: str
    lease_token: UUID


def claim_ingestion_job(session_factory, *, processing_profile=DEFAULT_PROCESSING_PROFILE,
                        lease_seconds=120):
    """Return only after commit/close. Caller processes outside this transaction.

    Expired RUNNING jobs are reclaimable; every claim gets a fresh token.
    Exceptions (including ambiguous commit) propagate: do not process on error.
    """
    if not math.isfinite(lease_seconds) or lease_seconds <= 0:
        raise ValueError("lease_seconds must be finite and positive")
    with session_factory.begin() as session:
        job = session.scalar(select(IngestionJob).where(
            IngestionJob.processing_profile == processing_profile,
            or_(IngestionJob.status == "PENDING", and_(
                IngestionJob.status == "RETRY_WAIT", IngestionJob.next_attempt_at <= func.clock_timestamp()), and_(
                IngestionJob.status == "RUNNING",
                IngestionJob.lease_expires_at <= func.clock_timestamp())),
        ).order_by(IngestionJob.created_at, IngestionJob.id)
          .with_for_update(skip_locked=True).limit(1))
        if job is None:
            return None
        if job.attempt_count >= job.max_attempts:
            job.status = "FAILED"
            job.lease_token = None
            job.lease_expires_at = None
            job.next_attempt_at = None
            job.last_failure_code = "attempts_exhausted"
            return None
        job.attempt_count += 1
        job.next_attempt_at = None
        expires_at = session.scalar(select(func.clock_timestamp())) + timedelta(seconds=lease_seconds)
        job.staging_receipt = None
        job.status = "RUNNING"
        job.lease_token = uuid4()
        job.lease_expires_at = expires_at
        claim = IngestionClaim(job.id, job.tenant_id, job.document_id, job.version_id,
                               job.processing_profile, job.lease_token)
    return claim


def complete_ingestion_job(session_factory, claim):
    """Record job success only; never mark a version searchable or active.

    False means expired, stale, or already completed. A commit error is unknown,
    not proof of failure; callers must inspect durable state before retrying work.
    """
    with session_factory.begin() as session:
        changed = session.execute(update(IngestionJob).where(
            IngestionJob.id == claim.job_id,
            IngestionJob.status == "RUNNING",
            IngestionJob.lease_token == claim.lease_token,
            IngestionJob.lease_expires_at > func.clock_timestamp(),
        ).values(status="SUCCEEDED", lease_token=None, lease_expires_at=None)).rowcount
    return changed == 1
