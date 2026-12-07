"""Owner-only retrieval from the current database-authorized publication."""
import math
from uuid import UUID
from sqlalchemy import select
from app.models import Document, DocumentPublication, Membership, Tenant, User
from services.ingestion_job_service import IngestionClaim
from services.ingestion_indexing import _manifest, staging_scope, make_points


class QueryRejected(ValueError):
    pass


class RetrievalDenied(RuntimeError):
    pass


class PublicationNotReady(RuntimeError):
    pass


def _snapshot(factory, tenant_id, user_id, document_id):
    # Eligibility and publication resolve in one statement snapshot. No resources
    # are physically purged by this slice; a final authorization check fails closed.
    with factory() as s:
        row = s.execute(select(Document.active_version_id, DocumentPublication)
            .join(Membership, (Membership.tenant_id == Document.tenant_id) & (Membership.user_id == Document.owner_user_id))
            .join(Tenant, Tenant.id == Document.tenant_id).join(User, User.id == Document.owner_user_id)
            .outerjoin(DocumentPublication, DocumentPublication.document_id == Document.id)
            .where(Document.id == document_id, Document.tenant_id == tenant_id, Document.owner_user_id == user_id,
                Document.deleted_at.is_(None), Membership.status == 'ACTIVE', Tenant.status == 'ACTIVE', User.status == 'ACTIVE')).one_or_none()
        if row is None:
            raise RetrievalDenied('document_not_found')
        active, pub = row
        if pub is None or active != pub.version_id:
            raise PublicationNotReady('document_not_ready')
        return {'publication_id': pub.publication_id, 'version_id': pub.version_id, 'claim': dict(pub.claim),
                'binding': (pub.manifest_key, pub.manifest_sha256, dict(pub.manifest_profile)),
                'receipt': dict(pub.receipt)}


def retrieve_document(*, session_factory, storage, tenant_id, user_id, document_id,
                      query, embedder, index, limit=5):
    if not isinstance(query, str) or not query.strip() or len(query) > 2000 or not 1 <= limit <= 10:
        raise QueryRejected('invalid_retrieval_request')
    snapshot = _snapshot(session_factory, tenant_id, user_id, document_id)
    if snapshot['receipt']['collection'] != index.collection:
        raise PublicationNotReady('publication_backend_mismatch')
    claim = IngestionClaim(**{k:(v if k == 'processing_profile' else UUID(v)) for k,v in snapshot['claim'].items()})
    if (claim.tenant_id != tenant_id or claim.document_id != document_id
            or claim.version_id != snapshot['version_id']):
        raise RuntimeError('publication_scope_mismatch')
    binding = snapshot['binding']
    manifest = _manifest(storage, binding, claim)
    try:
        vectors = embedder.embed([query], manifest['processing_profile'])
    except ValueError as exc:
        if str(exc) == 'embedding_window_exceeded':
            raise QueryRejected('query_window_exceeded') from None
        raise
    if (len(vectors) != 1 or len(vectors[0]) != 384 or not all(math.isfinite(x) for x in vectors[0])
            or not math.isclose(sum(x*x for x in vectors[0]), 1, abs_tol=1e-4)):
        raise RuntimeError('invalid_query_embedding')
    index.validate()
    hits = index.search_publication(staging_scope(claim, binding), vectors[0], limit)
    # Never expose text supplied by a vector payload: resolve immutable manifest
    # chunks and compare the entire expected identity/provenance payload first.
    chunks = manifest['chunks']
    expected = make_points(claim, binding, manifest, chunks, [[1.0]+[0.0]*383]*len(chunks))
    allowed = {point['id']:(point['payload'], chunk) for point,chunk in zip(expected, chunks)}
    results = []
    seen = set()
    if len(hits) > limit:
        raise RuntimeError('invalid_retrieval_result')
    for hit in hits:
        candidate = allowed.get(hit['id'])
        if (candidate is None or hit['id'] in seen or hit['payload'] != candidate[0]
                or not math.isfinite(hit['score'])):
            raise RuntimeError('retrieval_scope_or_identity_mismatch')
        seen.add(hit['id'])
        chunk = candidate[1]
        results.append({'document_id': str(document_id), 'version_id': str(claim.version_id),
                        'chunk_id': chunk['id'], 'page': chunk['page'], 'text': chunk['text'], 'score': hit['score']})
    if _snapshot(session_factory, tenant_id, user_id, document_id) != snapshot:
        raise PublicationNotReady('publication_changed_during_retrieval')
    return results
