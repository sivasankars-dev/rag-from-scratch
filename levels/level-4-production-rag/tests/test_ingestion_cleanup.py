from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4
import pytest
from botocore.exceptions import ClientError
from services.ingestion_cleanup import cleanup_manifests, ReferenceGuard, validate_target
from app.models import IngestionJob, Document, DocumentVersion


@pytest.fixture
def scenario():
    ids=[uuid4() for _ in range(5)]
    t,d,v,j,a=ids
    key=f'tenants/{t}/documents/{d}/versions/{v}/ingestion/{j}/attempts/{a}/manifest.json'
    now=datetime.now(timezone.utc)
    objects={key:dict(ETag='"immutable"',LastModified=now-timedelta(days=2),ContentType='application/json')}
    class Store:
        deletes=[]
        def get_bucket_versioning(self, **kw): return {}
        def head_object(self, **kw):
            if kw['Key'] not in objects: raise ClientError({'Error':{'Code':'404'}},'HeadObject')
            return objects[kw['Key']]
        def delete_object(self, **kw):
            assert kw['IfMatch']==objects[kw['Key']]['ETag']
            self.deletes.append(kw['Key']); objects.pop(kw['Key'])
    class Guard:
        calls=0
        allowed=True
        @contextmanager
        def check(self,key):
            self.calls+=1
            yield self.allowed,now
    return key,Store(),Guard(),ids,now


def run(s,**kw):
    key,client,guard,*_=s
    return cleanup_manifests(keys=[key],client=client,guard=guard,bucket='fake',**kw)


def test_dry_run(scenario):
    assert run(scenario)[0]['outcome']=='would_delete'
    assert not scenario[1].deletes


def test_apply_disabled_before_io(scenario):
    with pytest.raises(ValueError, match='apply_disabled'):
        run(scenario,apply=True,limit=1)
    assert not scenario[1].deletes and scenario[2].calls==0


def test_repeated_dry_run(scenario):
    assert run(scenario)==run(scenario)
    assert not scenario[1].deletes


@pytest.mark.parametrize('limit',[None,0,21,-1])
def test_apply_requires_bound(scenario,limit):
    with pytest.raises(ValueError): run(scenario,apply=True,limit=limit)
    assert not scenario[1].deletes


def test_recheck_protects_after_dry_run(scenario):
    run(scenario)
    scenario[2].allowed=False
    assert run(scenario)[0]['outcome']=='protected'
    assert not scenario[1].deletes


@pytest.mark.parametrize('protection',['reference','publication','source','active','lease','receipt','bound','active_version','unknown'])
def test_reference_guard_protection(scenario,protection):
    key,store,_,ids,now=scenario
    t,d,v,j,a=ids
    job=SimpleNamespace(tenant_id=t,document_id=d,version_id=v,status='FAILED',lease_token=None,
        lease_expires_at=None,manifest_key=None,staging_receipt=None)
    doc=SimpleNamespace(tenant_id=t,active_version_id=None)
    ver=SimpleNamespace(document_id=d)
    if protection=='active': job.status='RUNNING'
    if protection=='lease': job.lease_token=a
    if protection=='receipt': job.staging_receipt={}
    if protection=='bound': job.manifest_key=key
    if protection=='active_version': doc.active_version_id=v
    class Session:
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def execute(self,*a): pass
        def get(self,model,id):
            if protection=='unknown' and model==IngestionJob: return None
            return {IngestionJob:job,Document:doc,DocumentVersion:ver}[model]
        def scalar(self,stmt):
            sql=str(stmt)
            if 'current_database' in sql: return 'fixture_test'
            if 'clock_timestamp' in sql: return now
            if ('FROM ingestion_jobs' in sql and protection=='reference'
                or 'FROM document_publications' in sql and protection=='publication'
                or 'FROM document_versions' in sql and protection=='source'): return uuid4()
            return None
    guard=ReferenceGuard(SimpleNamespace(begin=lambda:Session()),'fixture_test')
    result=cleanup_manifests(keys=[key],client=store,guard=guard,bucket='fake')
    assert result[0]['outcome']=='protected' and not store.deletes


def test_database_target_mismatch():
    for url in ['postgresql://localhost/other','postgresql://remote/fixture_test','postgresql://localhost/fixture_test?host=remote']:
        with pytest.raises(ValueError): validate_target(url,'fixture_test')


def test_actual_database_mismatch(scenario):
    class Session:
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def scalar(self,stmt): return 'other'
    guard=ReferenceGuard(SimpleNamespace(begin=lambda:Session()),'fixture_test')
    with pytest.raises(ValueError):
        with guard.check(scenario[0]): pytest.fail('unsafe target allowed')


def test_source_key_excluded(scenario):
    with pytest.raises(ValueError):
        cleanup_manifests(keys=['source.pdf'],guard=scenario[2],client=scenario[1],bucket='fake')
    assert not scenario[1].deletes


def test_recent_manifest_retained(scenario):
    scenario[1].head_object=lambda **kw:dict(ETag='x',LastModified=scenario[4],ContentType='application/json')
    assert run(scenario)[0]['outcome']=='retained'
    assert not scenario[1].deletes


def test_versioned_bucket_refused(scenario):
    scenario[1].get_bucket_versioning=lambda **kw:{'Status':'Suspended'}
    with pytest.raises(ValueError): run(scenario,apply=True,limit=1)
    assert not scenario[1].deletes


