"""Verify externally, then atomically publish under authorization and lease locks."""
from dataclasses import asdict
from uuid import NAMESPACE_URL, uuid5
from sqlalchemy import select, func, update
from app.models import Document, DocumentVersion, DocumentPublication, IngestionJob, Membership, Tenant, User
from services.ingestion_manifest_service import _fence
from services.ingestion_indexing import _binding, _manifest, make_points, staging_scope, StagingRejected
from services.pdf_ingestion import canonical, digest
from services.qdrant_staging import READER_PARAMS, QDRANT_VERSION


class PublicationRejected(RuntimeError):
    pass


def publish_verified_index(*, session_factory, storage, claim, embedder, index):
    binding = _binding(session_factory, claim)
    with session_factory() as s:
        job = s.scalar(select(IngestionJob).where(*_fence(claim)))
        receipt = None if job is None else job.staging_receipt
    if not receipt or receipt.get('attempt') != str(claim.lease_token):
        raise PublicationRejected('verified_receipt_required')
    manifest = _manifest(storage, binding, claim)
    index.validate()
    points = []
    for start in range(0, len(manifest['chunks']), 32):
        if _binding(session_factory, claim) != binding:
            raise PublicationRejected('manifest_changed')
        batch = manifest['chunks'][start:start+32]
        vectors = embedder.embed([c['text'] for c in batch], manifest['processing_profile'])
        if len(vectors) != len(batch):
            raise PublicationRejected('embedding_count_mismatch')
        points.extend(make_points(claim, binding, manifest, batch, vectors))
    expected = {'schema': 1, 'attempt': str(claim.lease_token), 'manifest_sha256': binding[1],
        'profile_sha256': manifest['profile_sha256'], 'collection': index.collection,
        'qdrant_version': QDRANT_VERSION, 'reader_params': READER_PARAMS,
        'point_ids_sha256': digest(canonical(sorted(p['id'] for p in points))),
        'point_count': len(points), 'visibility': 'staging'}
    if receipt != expected or not index.verify(staging_scope(claim, binding), points):
        raise PublicationRejected('receipt_or_visibility_mismatch')
    publication_id = uuid5(NAMESPACE_URL, str(claim.job_id)+':'+str(claim.lease_token)+':'+binding[1])
    with session_factory.begin() as s:
        # Lock eligibility before document/version/job. Revocation updates these
        # same rows, so a committed revocation cannot be bypassed by activation.
        owner = s.scalar(select(Document.owner_user_id).where(Document.id == claim.document_id,
                                                                Document.tenant_id == claim.tenant_id))
        authorized = s.scalar(select(User.id).join(Membership, Membership.user_id == User.id)
            .join(Tenant, Tenant.id == Membership.tenant_id).where(User.id == owner,
                Membership.tenant_id == claim.tenant_id, User.status == 'ACTIVE',
                Membership.status == 'ACTIVE', Tenant.status == 'ACTIVE')
            .with_for_update(read=True, of=(User, Membership, Tenant)))
        if authorized is None:
            raise PublicationRejected('owner_not_eligible')
        document = s.scalar(select(Document).where(Document.id == claim.document_id,
            Document.tenant_id == claim.tenant_id, Document.owner_user_id == owner,
            Document.deleted_at.is_(None)).with_for_update())
        if document is None:
            raise PublicationRejected('document_unavailable')
        versions = s.scalars(select(DocumentVersion).where(DocumentVersion.document_id == document.id)
            .order_by(DocumentVersion.version_number).with_for_update()).all()
        ready = [v for v in versions if v.status == 'READY']
        if not ready or ready[-1].id != claim.version_id:
            raise PublicationRejected('version_superseded_or_not_ready')
        job = s.scalar(select(IngestionJob).where(*_fence(claim)).with_for_update())
        if (job is None or job.manifest_key != binding[0] or job.manifest_sha256 != binding[1]
                or job.manifest_profile != binding[2] or job.staging_receipt != receipt):
            raise PublicationRejected('stale_claim_or_receipt')
        # Check clock after waiting for all locks, not only in an earlier SELECT.
        if job.lease_expires_at <= s.scalar(select(func.clock_timestamp())):
            raise PublicationRejected('lease_expired')
        publication = s.get(DocumentPublication, document.id)
        if publication is None:
            publication = DocumentPublication(document_id=document.id)
            s.add(publication)
        publication.tenant_id = claim.tenant_id
        publication.version_id = claim.version_id
        publication.publication_id = publication_id
        publication.claim = {k:str(v) for k,v in asdict(claim).items()}
        publication.manifest_key, publication.manifest_sha256, publication.manifest_profile = binding
        publication.receipt = receipt
        document.active_version_id = claim.version_id
        s.flush()
        changed = s.execute(update(IngestionJob).where(*_fence(claim)).values(
            status='SUCCEEDED', lease_token=None, lease_expires_at=None)
            .execution_options(synchronize_session=False)).rowcount
        if changed != 1:
            raise PublicationRejected('lease_expired_before_activation')
    return publication_id
