from contextlib import contextmanager
from datetime import timedelta
from io import BytesIO
import os
from uuid import uuid4

import pytest
from sqlalchemy import func, select, text
from app.models import IngestionJob
from services.ingestion_job_service import claim_ingestion_job
from services.ingestion_manifest_service import persist_claimed_manifest, ManifestConflict
from services.pdf_ingestion import canonical, digest
from test_upload_claim_postgres import sessions, claim_request
from test_fenced_upload_postgres import upload, run
from test_pdf_ingestion import extractor
from test_upload_minio_e2e import real_storage

pytestmark = pytest.mark.skipif(os.getenv('RUN_DISPOSABLE_UPLOAD_CLAIMS') != '1', reason='Disposable PostgreSQL opt-in required')


@pytest.fixture
def prepared(sessions, upload, extractor):
    result = run(upload[0])
    # Prior tests share the disposable DB; claim only this test's job.
    with sessions.begin() as s:
        job = s.scalar(select(IngestionJob).where(IngestionJob.version_id == result.version_id))
        expires = s.scalar(select(func.clock_timestamp())) + timedelta(minutes=2)
        job.status = 'RUNNING'
        job.lease_token = uuid4()
        job.lease_expires_at = expires
        from services.ingestion_job_service import IngestionClaim
        claim = IngestionClaim(job.id, job.tenant_id, job.document_id, job.version_id, job.processing_profile, job.lease_token)
    manifest = extractor.manifest(['hello world'], version_id=claim.version_id, source_sha256='a'*64)
    return claim, manifest


class Storage:
    def __init__(self, sessions):
        self.sessions = sessions
        self.objects = {}
        self.after = lambda: None
        self.fail = False
    def check(self):
        with self.sessions() as s:
            assert s.scalar(text("select count(*) from pg_stat_activity where datname=current_database() and pid<>pg_backend_pid() and backend_type='client backend' and xact_start is not null")) == 0
    def create_artifact(self, *, key, content):
        self.check()
        if key in self.objects:
            return False
        self.objects[key] = content
        self.after()
        if self.fail:
            raise RuntimeError('lost PUT acknowledgement')
        return True
    def open(self, *, key):
        self.check()
        return BytesIO(self.objects[key])


def persist(sessions, storage, prepared):
    claim, manifest = prepared
    return persist_claimed_manifest(session_factory=sessions, storage=storage, claim=claim, manifest=manifest)


def test_binding_and_same_attempt_retry(sessions, prepared):
    storage = Storage(sessions)
    assert persist(sessions, storage, prepared)
    assert persist(sessions, storage, prepared)
    assert len(storage.objects) == 1
    with sessions() as s:
        job = s.get(IngestionJob, prepared[0].job_id)
        assert job.manifest_sha256 == digest(canonical(prepared[1]))
        assert job.manifest_profile == prepared[1]['processing_profile']
        assert job.status == 'RUNNING'


def test_changed_attempt_bytes_never_overwrite(sessions, prepared):
    storage = Storage(sessions)
    assert persist(sessions, storage, prepared)
    original = dict(storage.objects)
    changed = dict(prepared[1], source_sha256='b'*64)
    changed['manifest_sha256'] = digest(canonical({k:v for k,v in changed.items() if k != 'manifest_sha256'}))
    with pytest.raises(ManifestConflict):
        persist(sessions, storage, (prepared[0], changed))
    assert storage.objects == original


def test_lost_put_ack_leaves_orphan_then_retry_binds(sessions, prepared):
    storage = Storage(sessions)
    storage.fail = True
    with pytest.raises(RuntimeError):
        persist(sessions, storage, prepared)
    with sessions() as s:
        assert s.get(IngestionJob, prepared[0].job_id).manifest_key is None
    assert len(storage.objects) == 1
    storage.fail = False
    assert persist(sessions, storage, prepared)


def test_stale_worker_cannot_attach_after_newer_claim(sessions, prepared):
    from dataclasses import replace
    old = prepared[0]
    newer = replace(old, lease_token=uuid4())
    storage = Storage(sessions)
    def takeover():
        with sessions.begin() as s:
            s.get(IngestionJob, old.job_id).lease_token = newer.lease_token
        storage.after = lambda: None
        assert persist(sessions, storage, (newer, prepared[1]))
    storage.after = takeover
    assert not persist(sessions, storage, prepared)
    assert len(storage.objects) == 2
    with sessions() as s:
        assert str(newer.lease_token) in s.get(IngestionJob, old.job_id).manifest_key
    assert not persist(sessions, storage, prepared)


def test_expiry_during_put_cannot_bind(sessions, prepared):
    storage = Storage(sessions)
    def expire():
        with sessions.begin() as s:
            s.get(IngestionJob, prepared[0].job_id).lease_expires_at = s.scalar(select(func.clock_timestamp())) - timedelta(seconds=1)
    storage.after = expire
    assert not persist(sessions, storage, prepared)
    assert storage.objects
    with sessions() as s:
        assert s.get(IngestionJob, prepared[0].job_id).manifest_key is None


@pytest.mark.parametrize('committed', [False, True])
def test_binding_commit_uncertainty_never_deletes(sessions, prepared, committed):
    storage = Storage(sessions)
    class Factory:
        def __call__(self):
            return sessions()
        @contextmanager
        def begin(self):
            with sessions() as s:
                s.begin()
                yield s
                if committed:
                    s.commit()
                else:
                    s.rollback()
                raise RuntimeError('commit acknowledgement unknown')
    with pytest.raises(RuntimeError):
        persist(Factory(), storage, prepared)
    assert len(storage.objects) == 1
    with sessions() as s:
        assert (s.get(IngestionJob, prepared[0].job_id).manifest_key is not None) == committed
    assert persist(sessions, storage, prepared)


@pytest.mark.skipif(os.getenv('RUN_REAL_MINIO_E2E') != '1', reason='Real MinIO opt-in required')
def test_real_conditional_artifact_put_and_binding(sessions, prepared, real_storage):
    assert persist(sessions, real_storage, prepared)
    assert persist(sessions, real_storage, prepared)
    with sessions() as s:
        job = s.get(IngestionJob, prepared[0].job_id)
        key = job.manifest_key
    assert not real_storage.create_artifact(key=key, content=b'changed')
    with real_storage.open(key=key) as stream:
        assert stream.read() == canonical(prepared[1])
