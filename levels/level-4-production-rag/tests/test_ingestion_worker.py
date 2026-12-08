from datetime import timedelta
from threading import Event
from dataclasses import replace
from uuid import uuid4
import os

import pytest
from sqlalchemy import select, func
from sqlalchemy.exc import OperationalError
from app.models import IngestionJob, DocumentPublication
from services.ingestion_job_service import claim_ingestion_job
from services.ingestion_retry_service import renew_ingestion_lease, record_ingestion_failure
from services.ingestion_worker import process_claim, WorkerSettings, run_worker, heartbeat
from test_upload_claim_postgres import sessions, claim_request
from test_fenced_upload_postgres import upload
from test_pdf_ingestion import extractor
from test_ingestion_manifest import prepared
from test_ingestion_indexing import staged_input

pytestmark = pytest.mark.skipif(os.getenv('RUN_DISPOSABLE_UPLOAD_CLAIMS') != '1', reason='Disposable PostgreSQL opt-in required')


def process(args, extractor, stop=None):
    process_claim(**args, extractor=extractor, settings=WorkerSettings(), stop=stop or Event())


def test_bound_manifest_worker_publishes(sessions, staged_input, extractor):
    process(staged_input, extractor)
    with sessions() as s:
        job = s.get(IngestionJob, staged_input['claim'].job_id)
        assert job.status == 'SUCCEEDED'
        assert s.get(DocumentPublication, job.document_id) is not None


def test_heartbeat_rejects_expired_and_replaced(sessions, staged_input):
    claim = staged_input['claim']
    assert renew_ingestion_lease(sessions, claim)
    assert not renew_ingestion_lease(sessions, replace(claim, lease_token=uuid4()))
    with sessions.begin() as s:
        s.get(IngestionJob, claim.job_id).lease_expires_at = s.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)
    assert not renew_ingestion_lease(sessions, claim)
    assert not record_ingestion_failure(sessions, claim)


def test_retry_backoff_and_cap(sessions, staged_input):
    claim = staged_input['claim']
    profile = 'test-'+uuid4().hex
    with sessions.begin() as s:
        job = s.get(IngestionJob, claim.job_id)
        job.processing_profile = profile
        job.attempt_count = 1
    claim = replace(claim, processing_profile=profile)
    for attempt in range(1,5):
        assert record_ingestion_failure(sessions, claim)
        with sessions() as s:
            job = s.get(IngestionJob, claim.job_id)
            assert job.attempt_count == attempt
            assert job.status == ('FAILED' if attempt == 4 else 'RETRY_WAIT')
        assert claim_ingestion_job(sessions, processing_profile=profile) is None
        if attempt < 4:
            with sessions.begin() as s:
                s.get(IngestionJob, claim.job_id).next_attempt_at = s.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)
            previous = claim
            claim = claim_ingestion_job(sessions, processing_profile=profile)
            assert claim.lease_token != previous.lease_token
            assert not renew_ingestion_lease(sessions, previous)


def test_crashed_final_attempt_becomes_terminal(sessions, staged_input):
    claim = staged_input['claim']
    profile = 'test-'+uuid4().hex
    with sessions.begin() as s:
        expiry = s.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)
        job = s.get(IngestionJob, claim.job_id)
        job.processing_profile = profile
        job.attempt_count = job.max_attempts
        job.lease_expires_at = expiry
    assert claim_ingestion_job(sessions, processing_profile=profile) is None
    with sessions() as s:
        assert s.get(IngestionJob, claim.job_id).status == 'FAILED'


def test_storage_failure_records_retry_without_publication(sessions, staged_input, extractor):
    def fail(**kw): raise OSError('secret exception must not be stored')
    staged_input['storage'].open = fail
    process(staged_input, extractor)
    with sessions() as s:
        job = s.get(IngestionJob, staged_input['claim'].job_id)
        assert job.status == 'RETRY_WAIT' and job.last_failure_code == 'processing_failed'
        assert s.get(DocumentPublication, job.document_id) is None


@pytest.mark.parametrize('committed', [False, True])
def test_unknown_publication_commit_not_retried(sessions, staged_input, extractor, monkeypatch, committed):
    import services.ingestion_worker as worker
    real = worker.publish_verified_index
    def uncertain(**kwargs):
        if committed:
            real(**kwargs)
        raise OperationalError('commit', {}, RuntimeError('lost acknowledgement'))
    monkeypatch.setattr(worker, 'publish_verified_index', uncertain)
    process(staged_input, extractor)
    with sessions() as s:
        job = s.get(IngestionJob, staged_input['claim'].job_id)
        assert job.status == ('SUCCEEDED' if committed else 'RUNNING') and job.last_failure_code is None
        assert (s.get(DocumentPublication, job.document_id) is not None) == committed


def test_unknown_claim_commit_does_not_process(monkeypatch):
    import services.ingestion_worker as worker
    stop = Event()
    def claim(*a, **kw):
        stop.set()
        raise OperationalError('commit', {}, RuntimeError('unknown'))
    monkeypatch.setattr(worker, 'claim_ingestion_job', claim)
    monkeypatch.setattr(worker, 'process_claim', lambda **kw: pytest.fail('unacknowledged claim processed'))
    run_worker(session_factory=None, storage=None, extractor=None, embedder=None, index=None, stop=stop)


def test_shutdown_prevents_new_stage(sessions, staged_input, extractor):
    stop = Event(); stop.set()
    process(staged_input, extractor, stop)
    assert not staged_input['index'].points
    with sessions() as s:
        assert s.get(IngestionJob, staged_input['claim'].job_id).status == 'RUNNING'


def test_heartbeat_during_work(sessions, staged_input):
    claim = staged_input['claim']
    with sessions() as s:
        before = s.get(IngestionJob, claim.job_id).lease_expires_at
    # Short injected intervals, no real 20-second wait.
    with heartbeat(sessions, claim, WorkerSettings(0.1, 120, 0.1)) as lost:
        assert not lost.wait(0.25)
    with sessions() as s:
        assert s.get(IngestionJob, claim.job_id).lease_expires_at > before


def test_invalid_pdf_is_terminal(sessions, staged_input, extractor):
    with sessions.begin() as s:
        job = s.get(IngestionJob, staged_input['claim'].job_id)
        job.manifest_key = job.manifest_sha256 = job.manifest_profile = None
    from io import BytesIO
    staged_input['storage'].open = lambda **kw: BytesIO(b'not a pdf')
    process(staged_input, extractor)
    with sessions() as s:
        job = s.get(IngestionJob, staged_input['claim'].job_id)
        assert job.status == 'FAILED' and job.last_failure_code == 'processing_rejected'
        assert s.get(DocumentPublication, job.document_id) is None


from test_upload_minio_e2e import real_storage


@pytest.mark.skipif(os.getenv('RUN_REAL_MINIO_E2E') != '1' or os.getenv('RUN_REAL_QDRANT') != '1', reason='Real MinIO/Qdrant opt-ins required')
def test_real_worker_all_stages(sessions, claim_request, real_storage, extractor):
    from pathlib import Path
    from services.document_upload_service import persist_document_upload
    from services.ingestion_embedding import IngestionEmbedder
    from services.qdrant_staging import QdrantStaging
    from test_pdf_ingestion import pdf
    args = claim_request[0]
    with sessions() as s:
        _, version = persist_document_upload(session=s, storage=real_storage, tenant_id=args['tenant_id'],
            user_id=args['user_id'], title='worker.pdf', source=pdf())
        version_id = version.id
    # Other tests leave expired jobs in this module's disposable DB. Hold their
    # rows so SKIP LOCKED selects this scenario without mutating their history.
    with sessions.begin() as held:
        held.scalars(select(IngestionJob).where(IngestionJob.version_id != version_id).with_for_update()).all()
        claim = claim_ingestion_job(sessions)
    assert claim.version_id == version_id
    index = QdrantStaging(collection='rag_worker_test_'+uuid4().hex)
    try:
        index.setup()
        snapshot = Path.home()/'.cache/huggingface/hub/models--sentence-transformers--all-MiniLM-L6-v2/snapshots/1110a243fdf4706b3f48f1d95db1a4f5529b4d41'
        process(dict(session_factory=sessions, storage=real_storage, claim=claim,
            embedder=IngestionEmbedder(snapshot), index=index), extractor)
        with sessions() as s:
            job = s.get(IngestionJob, claim.job_id)
            assert job.status == 'SUCCEEDED' and job.attempt_count == 1
            assert job.manifest_key and job.staging_receipt
            assert s.get(DocumentPublication, claim.document_id) is not None
    finally:
        index.request('DELETE', index.path)
