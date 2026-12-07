"""Fenced embedding/index staging. A receipt is not a publication capability."""
from contextlib import closing
import json
import math
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select, update
from app.models import IngestionJob
from services.ingestion_manifest_service import _fence, MAX_MANIFEST_BYTES
from services.pdf_ingestion import canonical, digest, MAX_CHUNKS
from services.ingestion_embedding import EMBEDDING_PROFILE
from services.qdrant_staging import READER_PARAMS, QDRANT_VERSION


class StagingRejected(RuntimeError):
    pass


def _binding(factory, claim):
    with factory() as session:
        job = session.scalar(select(IngestionJob).where(*_fence(claim)))
        if job is None or job.manifest_key is None:
            raise StagingRejected('claim_or_manifest_unavailable')
        return job.manifest_key, job.manifest_sha256, job.manifest_profile


def _manifest(storage, binding, claim):
    key, checksum, profile = binding
    with closing(storage.open(key=key)) as stream:
        data = bytearray()
        while len(data) <= MAX_MANIFEST_BYTES:
            block = stream.read(min(65536, MAX_MANIFEST_BYTES + 1 - len(data)))
            if not block:
                break
            data.extend(block)
    if len(data) > MAX_MANIFEST_BYTES or digest(data) != checksum:
        raise StagingRejected('manifest_artifact_mismatch')
    manifest = json.loads(data)
    if (manifest['processing_profile'] != profile
            or profile.get('embedding') != EMBEDDING_PROFILE
            or profile['id'] != claim.processing_profile
            or manifest['version_id'] != str(claim.version_id)
            or manifest['profile_sha256'] != digest(canonical(profile))
            or manifest['manifest_sha256'] != digest(canonical({k:v for k,v in manifest.items() if k != 'manifest_sha256'}))):
        raise StagingRejected('manifest_profile_mismatch')
    chunks = manifest['chunks']
    if not 0 < len(chunks) <= MAX_CHUNKS or len({c['id'] for c in chunks}) != len(chunks):
        raise StagingRejected('invalid_manifest_chunks')
    for chunk in chunks:
        identity = {k:chunk[k] for k in ('page', 'token_start', 'token_end', 'char_start', 'char_end', 'content_sha256')}
        identity.update(version_id=str(claim.version_id), source_sha256=manifest['source_sha256'], profile_sha256=manifest['profile_sha256'])
        if chunk['content_sha256'] != digest(chunk['text'].encode()) or chunk['id'] != digest(canonical(identity)):
            raise StagingRejected('chunk_identity_mismatch')
    return manifest


def stage_claimed_index(*, session_factory, storage, claim, embedder, index):
    binding = _binding(session_factory, claim)
    # A failed rewrite must not retain an earlier verification receipt.
    with session_factory.begin() as session:
        changed = session.execute(update(IngestionJob).where(*_fence(claim)).values(
            staging_receipt=None).execution_options(synchronize_session=False)).rowcount
    if changed != 1:
        raise StagingRejected('lease_lost_before_staging')
    manifest = _manifest(storage, binding, claim)
    scope = staging_scope(claim, binding)
    index.validate()
    points = []
    for start in range(0, len(manifest['chunks']), 32):
        batch = manifest['chunks'][start:start+32]
        if _binding(session_factory, claim) != binding:
            raise StagingRejected('manifest_changed')
        vectors = embedder.embed([chunk['text'] for chunk in batch], manifest['processing_profile'])
        if len(vectors) != len(batch):
            raise StagingRejected('embedding_count_mismatch')
        writes = make_points(claim, binding, manifest, batch, vectors)
        # Encoding may outlive the lease. No DB transaction spans model/vector I/O.
        if _binding(session_factory, claim) != binding:
            raise StagingRejected('manifest_changed')
        index.upsert(writes)
        points.extend(writes)
    if _binding(session_factory, claim) != binding or not index.verify(scope, points):
        raise StagingRejected('staging_not_search_visible')
    receipt = {'schema': 1, 'attempt': str(claim.lease_token), 'manifest_sha256': binding[1],
               'profile_sha256': manifest['profile_sha256'], 'collection': index.collection,
               'qdrant_version': QDRANT_VERSION, 'reader_params': READER_PARAMS,
               'point_ids_sha256': digest(canonical(sorted(p['id'] for p in points))),
               'point_count': len(points), 'visibility': 'staging'}
    with session_factory.begin() as session:
        changed = session.execute(update(IngestionJob).where(*_fence(claim),
            IngestionJob.manifest_key == binding[0], IngestionJob.manifest_sha256 == binding[1],
            IngestionJob.manifest_profile == binding[2]).values(staging_receipt=receipt)
            .execution_options(synchronize_session=False)).rowcount
    if changed != 1:
        raise StagingRejected('lease_lost_before_receipt')
    return receipt


def staging_scope(claim, binding):
    scope = {'tenant_id': str(claim.tenant_id), 'document_id': str(claim.document_id),
             'version_id': str(claim.version_id), 'job_id': str(claim.job_id),
             'attempt': str(claim.lease_token), 'manifest': binding[1], 'visibility': 'staging'}
    return scope


def make_points(claim, binding, manifest, batch, vectors):
    scope = staging_scope(claim, binding)
    writes = []
    for chunk, vector in zip(batch, vectors):
        if (len(vector) != 384 or not all(math.isfinite(v) for v in vector)
                or not math.isclose(sum(v*v for v in vector), 1, abs_tol=1e-4)):
            raise StagingRejected('invalid_embedding_vector')
        payload = {**scope, 'chunk_id': chunk['id'], 'content_sha256': chunk['content_sha256'],
                   'page': chunk['page'], 'profile_sha256': manifest['profile_sha256']}
        identity = canonical({**scope, 'chunk_id': chunk['id'], 'profile_sha256': manifest['profile_sha256']}).decode()
        writes.append({'id': str(uuid5(NAMESPACE_URL, identity)), 'vector': vector, 'payload': payload})
    return writes
