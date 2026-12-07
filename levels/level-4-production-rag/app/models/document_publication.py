"""Current verified vector publication, separate from source READY status."""
from uuid import UUID
from sqlalchemy import ForeignKeyConstraint, String, Uuid, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base


class DocumentPublication(Base):
    __tablename__ = 'document_publications'
    __table_args__ = (
        ForeignKeyConstraint(['tenant_id', 'document_id'], ['documents.tenant_id', 'documents.id'], name='fk_publication_document'),
        ForeignKeyConstraint(['document_id', 'version_id'], ['document_versions.document_id', 'document_versions.id'], name='fk_publication_version'),
        UniqueConstraint('publication_id', name='uq_publication_identity'),
    )
    document_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    version_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    publication_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    claim: Mapped[dict] = mapped_column(JSONB, nullable=False)
    manifest_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    manifest_profile: Mapped[dict] = mapped_column(JSONB, nullable=False)
    receipt: Mapped[dict] = mapped_column(JSONB, nullable=False)
