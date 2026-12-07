"""Immutable storage first, then fenced binding. Never compensate by deleting."""
from contextlib import closing

from sqlalchemy import func, or_, and_, select, update
from app.models import IngestionJob
from services.pdf_ingestion import canonical, digest, extract_claimed_pdf

MAX_MANIFEST_BYTES = 32 * 1024 * 1024


class ManifestConflict(ValueError):
    """The attempt already produced different bytes; require explicit recovery."""


def _fence(claim):
    return (
        IngestionJob.id == claim.job_id,
        IngestionJob.tenant_id == claim.tenant_id,
        IngestionJob.document_id == claim.document_id,
        IngestionJob.version_id == claim.version_id,
        IngestionJob.processing_profile == claim.processing_profile,
        IngestionJob.status == 'RUNNING',
        IngestionJob.lease_token == claim.lease_token,
        IngestionJob.lease_expires_at > func.clock_timestamp(),
    )


def persist_claimed_manifest(*, session_factory, storage, claim, manifest):
    """Return False on lost ownership or a different existing binding.

    True acknowledges the binding commit, not full ingestion. Commit exceptions
    are uncertain; resolve durable state. Never delete on any failure path.
    """
    # Freeze caller-owned data into canonical bytes before doing I/O.
    import json
    content = canonical(manifest)
    if len(content) > MAX_MANIFEST_BYTES:
        raise ValueError('manifest_too_large')
    frozen = json.loads(content)
    body = {k: v for k, v in frozen.items() if k != 'manifest_sha256'}
    profile = frozen['processing_profile']
    if (frozen['version_id'] != str(claim.version_id)
            or profile['id'] != claim.processing_profile
            or frozen['profile_sha256'] != digest(canonical(profile))
            or frozen['manifest_sha256'] != digest(canonical(body))):
        raise ValueError('manifest_identity_mismatch')
    key = (f'tenants/{claim.tenant_id}/documents/{claim.document_id}/versions/{claim.version_id}'
           f'/ingestion/{claim.job_id}/attempts/{claim.lease_token}/manifest.json')
    checksum = digest(content)
    with session_factory() as session:
        if session.scalar(select(IngestionJob.id).where(*_fence(claim))) is None:
            return False
    # The preflight session is closed; no transaction spans storage access.
    if not storage.create_artifact(key=key, content=content):
        with closing(storage.open(key=key)) as existing:
            # Read at most expected length + 1; a mismatch never permits overwrite.
            data = bytearray()
            while len(data) <= len(content):
                block = existing.read(min(65536, len(content) + 1 - len(data)))
                if not block:
                    break
                data.extend(block)
        if data != content:
            raise ManifestConflict('attempt_manifest_conflict')
    with session_factory.begin() as session:
        changed = session.execute(update(IngestionJob).where(
            *_fence(claim),
            or_(IngestionJob.manifest_key.is_(None), and_(
                IngestionJob.manifest_key == key,
                IngestionJob.manifest_sha256 == checksum,
                IngestionJob.manifest_profile == profile)),
        ).values(manifest_key=key, manifest_sha256=checksum,
                 manifest_profile=profile).execution_options(synchronize_session=False)).rowcount
    return changed == 1


def extract_and_persist_manifest(*, session_factory, storage, claim, extractor):
    manifest = extract_claimed_pdf(session_factory=session_factory, storage=storage,
                                   claim=claim, extractor=extractor)
    return persist_claimed_manifest(session_factory=session_factory, storage=storage,
                                    claim=claim, manifest=manifest)
