from dataclasses import replace
from pathlib import Path
import os
from uuid import uuid4

import pytest
from sqlalchemy import select
from app.models import IngestionJob, Document, DocumentVersion
from services.ingestion_indexing import stage_claimed_index, StagingRejected
from services.ingestion_manifest_service import persist_claimed_manifest
from services.ingestion_embedding import IngestionEmbedder
from services.qdrant_staging import QdrantStaging
from test_ingestion_manifest import prepared, Storage
from test_upload_claim_postgres import sessions, claim_request
from test_fenced_upload_postgres import upload
from test_pdf_ingestion import extractor

pytestmark = pytest.mark.skipif(os.getenv('RUN_DISPOSABLE_UPLOAD_CLAIMS') != '1', reason='Disposable PostgreSQL opt-in required')


class Encoder:
    def embed(self, texts, profile):
        return [[1.0] + [0.0]*383 for _ in texts]


class Index:
    collection = 'test_staging'
    def __init__(self):
        self.points = {}
        self.calls = 0
        self.visible = True
        self.after_write = lambda: None
        self.after_verify = lambda: None
    def validate(self):
        pass
    def upsert(self, points):
        self.calls += 1
        self.points.update({p['id']: p for p in points})
        self.after_write()
    def verify(self, scope, points):
        self.after_verify()
        return self.visible and set(self.points) == {p['id'] for p in points}


@pytest.fixture
def staged_input(sessions, prepared):
    storage = Storage(sessions)
    claim, manifest = prepared
    assert persist_claimed_manifest(session_factory=sessions, storage=storage, claim=claim, manifest=manifest)
    return dict(session_factory=sessions, storage=storage, claim=claim, embedder=Encoder(), index=Index())


def assert_unpublished(sessions, claim):
    with sessions() as s:
        assert s.get(DocumentVersion, claim.version_id).status == 'READY'
        assert s.get(Document, claim.document_id).active_version_id is None
        assert s.get(IngestionJob, claim.job_id).status == 'RUNNING'


def receipt(sessions, claim):
    with sessions() as s:
        return s.get(IngestionJob, claim.job_id).staging_receipt


def lose_lease(sessions, claim):
    with sessions.begin() as s:
        s.get(IngestionJob, claim.job_id).lease_token = uuid4()


def test_deterministic_retry_remains_staging(sessions, staged_input):
    first = stage_claimed_index(**staged_input)
    assert stage_claimed_index(**staged_input) == first
    assert first == receipt(sessions, staged_input['claim'])
    assert len(staged_input['index'].points) == 1
    assert_unpublished(sessions, staged_input['claim'])


def test_manifest_tampering_before_embedding(sessions, staged_input):
    storage = staged_input['storage']
    key = next(iter(storage.objects))
    storage.objects[key] += b' '
    with pytest.raises(StagingRejected, match='manifest_artifact_mismatch'):
        stage_claimed_index(**staged_input)
    assert not staged_input['index'].points
    assert receipt(sessions, staged_input['claim']) is None


def test_lost_lease_during_embedding_prevents_write(sessions, staged_input):
    class SlowEncoder(Encoder):
        def embed(self, texts, profile):
            lose_lease(sessions, staged_input['claim'])
            return super().embed(texts, profile)
    staged_input['embedder'] = SlowEncoder()
    with pytest.raises(StagingRejected):
        stage_claimed_index(**staged_input)
    assert not staged_input['index'].points


@pytest.mark.parametrize('when', ['write', 'verify'])
def test_late_stale_worker_cannot_record_receipt(sessions, staged_input, when):
    setattr(staged_input['index'], 'after_'+when, lambda: lose_lease(sessions, staged_input['claim']))
    with pytest.raises(StagingRejected):
        stage_claimed_index(**staged_input)
    assert receipt(sessions, staged_input['claim']) is None
    assert_unpublished(sessions, staged_input['claim'])


def test_invisible_points_and_failed_retry_clear_receipt(sessions, staged_input):
    stage_claimed_index(**staged_input)
    staged_input['index'].visible = False
    with pytest.raises(StagingRejected, match='staging_not_search_visible'):
        stage_claimed_index(**staged_input)
    assert receipt(sessions, staged_input['claim']) is None


def test_partial_attempt_and_new_lease_namespace(sessions, prepared, extractor):
    claim, _ = prepared
    manifest = extractor.manifest(['word '*6000], version_id=claim.version_id, source_sha256='a'*64)
    storage = Storage(sessions)
    persist_claimed_manifest(session_factory=sessions, storage=storage, claim=claim, manifest=manifest)
    index = Index()
    def fail():
        raise RuntimeError('lost vector acknowledgement')
    index.after_write = fail
    args = dict(session_factory=sessions, storage=storage, claim=claim, embedder=Encoder(), index=index)
    with pytest.raises(RuntimeError):
        stage_claimed_index(**args)
    old_ids = set(index.points)
    assert len(old_ids) == 32 and receipt(sessions, claim) is None
    newer = replace(claim, lease_token=uuid4())
    with sessions.begin() as s:
        s.get(IngestionJob, claim.job_id).lease_token = newer.lease_token
    new_index = Index()
    args.update(claim=newer, index=new_index)
    stage_claimed_index(**args)
    assert old_ids.isdisjoint(new_index.points)
    with pytest.raises(StagingRejected):
        stage_claimed_index(**{**args, 'claim': claim})
    assert receipt(sessions, claim)['attempt'] == str(newer.lease_token)


@pytest.mark.skipif(os.getenv('RUN_REAL_QDRANT') != '1', reason='Local Qdrant and cached model opt-in required')
def test_real_embeddings_and_qdrant_search_visibility(sessions, staged_input):
    snapshot = Path.home()/'.cache/huggingface/hub/models--sentence-transformers--all-MiniLM-L6-v2/snapshots/1110a243fdf4706b3f48f1d95db1a4f5529b4d41'
    encoder = IngestionEmbedder(snapshot)
    index = QdrantStaging(collection='rag_stage_test_'+uuid4().hex)
    try:
        index.setup()
        staged_input.update(embedder=encoder, index=index)
        result = stage_claimed_index(**staged_input)
        assert result['point_count'] == 1
        # Existence/count alone cannot pass: corrupt payload identity and search.
        points = index.request('POST', index.path+'/points/scroll', {'limit': 10, 'with_payload': True, 'with_vector': True})['result']['points']
        point = points[0]
        scope = {k:point['payload'][k] for k in ('tenant_id','document_id','version_id','job_id','attempt','manifest','visibility')}
        assert index.verify(scope, points)
        corrupt = {**point, 'payload': {**point['payload'], 'content_sha256': 'wrong'}}
        index.upsert([corrupt])
        assert not index.verify(scope, points)
        index.request('POST', index.path+'/points/delete?wait=true', {'points': [point['id']]})
        assert not index.verify(scope, points)
        assert_unpublished(sessions, staged_input['claim'])
    finally:
        index.request('DELETE', index.path)


@pytest.mark.parametrize('kind', ['size', 'nan', 'unnormalized'])
def test_invalid_vectors_fail_before_write(sessions, staged_input, kind):
    class BadEncoder:
        def embed(self, texts, profile):
            vector = [1.0] + [0.0]*383
            if kind == 'size': vector.pop()
            elif kind == 'nan': vector[0] = float('nan')
            else: vector[0] = 2.0
            return [vector for _ in texts]
    staged_input['embedder'] = BadEncoder()
    with pytest.raises(StagingRejected, match='invalid_embedding_vector'):
        stage_claimed_index(**staged_input)
    assert not staged_input['index'].points
    assert receipt(sessions, staged_input['claim']) is None
