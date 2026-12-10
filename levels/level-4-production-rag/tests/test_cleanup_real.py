"""Only disposable PostgreSQL and the random fixture MinIO bucket."""
from contextlib import contextmanager
from datetime import timedelta
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4
import pytest
from botocore.exceptions import ClientError
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from app.models import IngestionJob
from services.ingestion_cleanup import ReferenceGuard, cleanup_manifests
from test_upload_claim_postgres import sessions, claim_request
from test_fenced_upload_postgres import upload
from test_pdf_ingestion import extractor
from test_ingestion_manifest import prepared
from test_upload_minio_e2e import real_storage

pytestmark=pytest.mark.skipif(os.getenv('RUN_DISPOSABLE_UPLOAD_CLAIMS')!='1' or os.getenv('RUN_REAL_MINIO_E2E')!='1',reason='Disposable PostgreSQL and isolated MinIO required')


@pytest.fixture
def candidate(sessions,prepared,real_storage):
    claim,_=prepared
    with sessions.begin() as s:
        job=s.get(IngestionJob,claim.job_id)
        job.status='FAILED';job.lease_token=None;job.lease_expires_at=None
    key=(f'tenants/{claim.tenant_id}/documents/{claim.document_id}/versions/{claim.version_id}'
         f'/ingestion/{claim.job_id}/attempts/{claim.lease_token}/manifest.json')
    real_storage.create_artifact(key=key,content=b'{"fixture":1}')
    guard=ReferenceGuard(sessions,sessions.kw['bind'].url.database)
    # Advance only the retention clock supplied to cleanup. Real SQL checks/locks,
    # storage HEAD/ETag and conditional DELETE remain untouched.
    class Aged:
        @contextmanager
        def check(self,key):
            with guard.check(key) as (allowed,now): yield allowed,now+timedelta(days=2)
    return claim,key,Aged(),guard


def run(candidate,storage,**kw):
    return cleanup_manifests(keys=[candidate[1]],guard=candidate[2],client=storage.client,bucket=storage.bucket,**kw)


def test_local_minio_does_not_enforce_conditional_delete(real_storage):
    c,b=real_storage.client,real_storage.bucket
    key='conditional-probe-'+uuid4().hex
    c.put_object(Bucket=b,Key=key,Body=b'old')
    old=c.head_object(Bucket=b,Key=key)['ETag']
    c.put_object(Bucket=b,Key=key,Body=b'new')
    # Observed server behavior: IfMatch is ignored. This is why apply is disabled.
    c.delete_object(Bucket=b,Key=key,IfMatch=old)
    with pytest.raises(ClientError): c.head_object(Bucket=b,Key=key)


def test_real_cleanup_repeat(candidate,real_storage):
    assert run(candidate,real_storage)[0]['outcome']=='would_delete'
    assert run(candidate,real_storage)[0]['outcome']=='would_delete'
    with pytest.raises(ValueError,match='apply_disabled'):
        run(candidate,real_storage,apply=True,limit=1)
    real_storage.client.head_object(Bucket=real_storage.bucket,Key=candidate[1])


def test_changed_object_after_scan_is_preserved(candidate,real_storage):
    assert run(candidate,real_storage)[0]['outcome']=='would_delete'
    c,b=real_storage.client,real_storage.bucket
    c.put_object(Bucket=b,Key=candidate[1],Body=b'changed',ContentType='application/json')
    with pytest.raises(ValueError,match='apply_disabled'): run(candidate,real_storage,apply=True,limit=1)
    body=c.get_object(Bucket=b,Key=candidate[1])['Body']
    try: assert body.read()==b'changed'
    finally: body.close()


@pytest.mark.parametrize('change',['active','referenced'])
def test_changed_database_after_scan(candidate,real_storage,sessions,change):
    assert run(candidate,real_storage)[0]['outcome']=='would_delete'
    with sessions.begin() as s:
        job=s.get(IngestionJob,candidate[0].job_id)
        if change=='active': job.status='PENDING'
        else:
            job.manifest_key=candidate[1];job.manifest_sha256='a'*64;job.manifest_profile={}
    assert run(candidate,real_storage)[0]['outcome']=='protected'
    real_storage.client.head_object(Bucket=real_storage.bucket,Key=candidate[1])


def test_lock_blocks_reference_update(candidate,sessions):
    def update():
        with sessions.begin() as s:
            s.execute(text("SET LOCAL lock_timeout='150ms'"))
            s.execute(text("UPDATE ingestion_jobs SET status='PENDING' WHERE id=:id"),{'id':candidate[0].job_id})
    with candidate[3].check(candidate[1]) as (allowed,now):
        assert allowed
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(OperationalError): pool.submit(update).result(timeout=5)
    update()  # Lock released: update now succeeds.


def test_concurrent_cleanup(candidate,real_storage):
    barrier=Barrier(2)
    def work():
        barrier.wait(timeout=5)
        return run(candidate,real_storage)[0]['outcome']
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(work) for _ in range(2)]
        outcomes=[f.result(timeout=10) for f in futures]
    assert outcomes==['would_delete','would_delete']


def test_delete_is_unreachable(candidate,real_storage,sessions):
    class Denied:
        def __getattr__(self,name): return getattr(real_storage.client,name)
        def delete_object(self,**kw): raise ClientError({'Error':{'Code':'AccessDenied'}},'DeleteObject')
    with pytest.raises(ValueError,match='apply_disabled'):
        cleanup_manifests(keys=[candidate[1]],guard=candidate[2],client=Denied(),bucket=real_storage.bucket,apply=True,limit=1)
    real_storage.client.head_object(Bucket=real_storage.bucket,Key=candidate[1])
    with sessions.begin() as s:
        s.execute(text("SET LOCAL lock_timeout='150ms'"))
        s.get(IngestionJob,candidate[0].job_id).status='PENDING'
