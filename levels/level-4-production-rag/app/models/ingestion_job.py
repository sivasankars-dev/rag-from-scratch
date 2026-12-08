"""Durable scheduling state, independent of document-version READY."""
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKeyConstraint, Index, String, UniqueConstraint, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base


class IngestionJob(Base):
    __tablename__ = "ingestion_jobs"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "document_id"], ["documents.tenant_id", "documents.id"], name="fk_ingestion_job_document"),
        ForeignKeyConstraint(["document_id", "version_id"], ["document_versions.document_id", "document_versions.id"], name="fk_ingestion_job_version"),
        UniqueConstraint("version_id", "processing_profile", name="uq_ingestion_job_version_profile"),
        CheckConstraint("status IN ('PENDING', 'RUNNING', 'RETRY_WAIT', 'SUCCEEDED', 'FAILED')", name="ck_ingestion_job_status"),
        CheckConstraint("length(trim(processing_profile)) > 0", name="ck_ingestion_job_profile"),
        CheckConstraint("(status = 'RUNNING' AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL) OR (status <> 'RUNNING' AND lease_token IS NULL AND lease_expires_at IS NULL)", name="ck_ingestion_job_lease"),
        CheckConstraint("(manifest_key IS NULL AND manifest_sha256 IS NULL AND manifest_profile IS NULL) OR (manifest_key IS NOT NULL AND length(trim(manifest_key)) > 0 AND manifest_sha256 IS NOT NULL AND manifest_sha256 ~ '^[0-9a-f]{64}$' AND manifest_profile IS NOT NULL)", name="ck_ingestion_job_manifest"),
        CheckConstraint("attempt_count >= 0 AND max_attempts > 0 AND attempt_count <= max_attempts", name="ck_ingestion_job_attempts"),
        Index("ix_ingestion_jobs_claim", "processing_profile", "status", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    document_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    version_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    processing_profile: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="PENDING")
    lease_token: Mapped[UUID | None] = mapped_column(Uuid)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    manifest_key: Mapped[str | None] = mapped_column(String(1024))
    manifest_sha256: Mapped[str | None] = mapped_column(String(64))
    manifest_profile: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))

    staging_receipt: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))

    attempt_count: Mapped[int] = mapped_column(server_default="0", nullable=False)
    max_attempts: Mapped[int] = mapped_column(server_default="4", nullable=False)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_failure_code: Mapped[str | None] = mapped_column(String(64))
