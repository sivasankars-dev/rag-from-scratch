"""Durable enqueue and fencing against disposable PostgreSQL."""
from datetime import timedelta
from io import BytesIO
import os
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from app.models import DocumentVersion, IngestionJob
from services.document_upload_service import persist_document_upload
from services.ingestion_job_service import enqueue_ingestion_job, claim_ingestion_job, complete_ingestion_job
from test_upload_claim_postgres import sessions, claim_request
from test_fenced_upload_postgres import upload, run, Storage

pytestmark = pytest.mark.skipif(os.getenv("RUN_DISPOSABLE_UPLOAD_CLAIMS") != "1", reason="Disposable PostgreSQL opt-in required")


def test_f02_replay_enqueues_once(sessions, upload):
    values, _, _ = upload
    result = run(values)
    assert run(values) == result
    with sessions() as s:
        jobs = s.scalars(select(IngestionJob).where(IngestionJob.version_id == result.version_id)).all()
        assert len(jobs) == 1
        assert jobs[0].status == "PENDING"
        assert s.get(DocumentVersion, result.version_id).status == "READY"


def test_f01_enqueue_is_atomic_and_profile_unique(sessions, claim_request):
    args, _, _ = claim_request
    storage = Storage(sessions)
    # F01 intentionally holds its transaction during storage.
    storage.no_open_transactions = lambda: None
    with sessions() as s:
        doc, version = persist_document_upload(session=s, storage=storage,
            tenant_id=args['tenant_id'], user_id=args['user_id'], title='source.pdf', source=BytesIO(b'%PDF-data'))
        version_id, document_id = version.id, doc.id
    with sessions.begin() as s:
        for _ in range(2):
            enqueue_ingestion_job(s, tenant_id=args['tenant_id'], document_id=document_id, version_id=version_id)
        enqueue_ingestion_job(s, tenant_id=args['tenant_id'], document_id=document_id, version_id=version_id, processing_profile='other-v1')
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(IngestionJob).where(IngestionJob.version_id == version_id)) == 2


def test_claim_skips_locked_and_fences_expired_worker(sessions, upload):
    result = run(upload[0])
    profile = str(uuid4())
    with sessions.begin() as s:
        job = s.scalar(select(IngestionJob).where(IngestionJob.version_id == result.version_id))
        job.processing_profile = profile
        job_id = job.id
    with sessions.begin() as locked:
        locked.scalar(select(IngestionJob).where(IngestionJob.id == job_id).with_for_update())
        assert claim_ingestion_job(sessions, processing_profile=profile) is None
    first = claim_ingestion_job(sessions, processing_profile=profile)
    assert first.job_id == job_id
    assert claim_ingestion_job(sessions, processing_profile=profile) is None
    with sessions.begin() as s:
        s.get(IngestionJob, job_id).lease_expires_at = s.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)
    assert not complete_ingestion_job(sessions, first)
    second = claim_ingestion_job(sessions, processing_profile=profile)
    assert second.lease_token != first.lease_token
    assert not complete_ingestion_job(sessions, first)
    assert complete_ingestion_job(sessions, second)
    assert not complete_ingestion_job(sessions, second)
    with sessions() as s:
        assert s.get(DocumentVersion, result.version_id).status == 'READY'


def test_job_insert_failure_rolls_back_f01_and_compensates(sessions, claim_request, monkeypatch):
    import services.document_upload_service as service
    args, _, _ = claim_request
    storage = Storage(sessions)
    storage.no_open_transactions = lambda: None
    def fail(session, **kwargs):
        enqueue_ingestion_job(session, **kwargs)
        raise RuntimeError('injected enqueue failure')
    monkeypatch.setattr(service, 'enqueue_ingestion_job', fail)
    with sessions() as s, pytest.raises(RuntimeError, match='injected enqueue failure'):
        persist_document_upload(session=s, storage=storage, tenant_id=args['tenant_id'],
            user_id=args['user_id'], title='rollback.pdf', source=BytesIO(b'%PDF-data'))
    assert storage.deletes and not storage.objects
    with sessions() as s:
        assert s.scalar(select(func.count()).select_from(IngestionJob).where(IngestionJob.tenant_id == args['tenant_id'])) == 0


def test_job_insert_failure_rolls_back_f02(sessions, upload, monkeypatch):
    import services.fenced_upload_service as service
    values, storage, args = upload
    def fail(session, **kwargs):
        enqueue_ingestion_job(session, **kwargs)
        raise RuntimeError('injected enqueue failure')
    monkeypatch.setattr(service, 'enqueue_ingestion_job', fail)
    with pytest.raises(RuntimeError, match='injected enqueue failure'):
        run(values)
    assert storage.deletes and not storage.objects
    with sessions() as s:
        assert s.get(DocumentVersion, values['claim'].version_id) is None
        assert s.scalar(select(func.count()).select_from(IngestionJob).where(IngestionJob.tenant_id == args['tenant_id'])) == 0
