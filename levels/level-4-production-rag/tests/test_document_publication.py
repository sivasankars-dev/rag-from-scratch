from pathlib import Path
import os
from uuid import uuid4

import pytest
from sqlalchemy import select
from app.models import Document, DocumentVersion, DocumentPublication, IngestionJob, Membership, Tenant
from services.ingestion_indexing import stage_claimed_index, StagingRejected
from services.document_publication_service import publish_verified_index, PublicationRejected
from services.document_retrieval_service import retrieve_document, RetrievalDenied, PublicationNotReady
from services.ingestion_embedding import IngestionEmbedder
from services.qdrant_staging import QdrantStaging
from test_upload_claim_postgres import sessions, claim_request
from test_fenced_upload_postgres import upload
from test_pdf_ingestion import extractor
from test_ingestion_manifest import prepared
from test_ingestion_indexing import staged_input, Index, lose_lease
from test_keyed_upload_router_postgres import api, signing_key

pytestmark = pytest.mark.skipif(os.getenv('RUN_DISPOSABLE_UPLOAD_CLAIMS') != '1', reason='Disposable PostgreSQL opt-in required')


def searchable(index):
    def search(scope, vector, limit):
        return [{**p, 'score': 1.0} for p in index.points.values()
                if all(p['payload'][k] == v for k,v in scope.items())][:limit]
    index.search_publication = search


def read(args, user_id, **overrides):
    claim = args['claim']
    values = {k:v for k,v in args.items() if k != 'claim'}
    return retrieve_document(**values, tenant_id=overrides.pop('tenant_id', claim.tenant_id),
        user_id=user_id, document_id=overrides.pop('document_id', claim.document_id), query='hello', **overrides)


def test_publish_and_retrieve_verified_only(sessions, staged_input, claim_request):
    args = staged_input
    searchable(args['index'])
    stage_claimed_index(**args)
    with pytest.raises(PublicationNotReady):
        read(args, claim_request[0]['user_id'])
    pubid = publish_verified_index(**args)
    matches = read(args, claim_request[0]['user_id'])
    assert matches[0]['text'] == 'hello world' and matches[0]['page'] == 1
    with sessions() as s:
        assert s.get(DocumentPublication, args['claim'].document_id).publication_id == pubid
        assert s.get(DocumentVersion, args['claim'].version_id).status == 'READY'
        assert s.get(Document, args['claim'].document_id).active_version_id == args['claim'].version_id
        assert s.get(IngestionJob, args['claim'].job_id).status == 'SUCCEEDED'
    with pytest.raises(StagingRejected):
        publish_verified_index(**args)


@pytest.mark.parametrize('failure', ['missing', 'invisible', 'stale', 'receipt', 'revoked', 'deleted', 'superseded'])
def test_failed_publication_never_activates(sessions, staged_input, claim_request, failure):
    args = staged_input
    if failure != 'missing': stage_claimed_index(**args)
    if failure == 'invisible': args['index'].visible = False
    if failure == 'stale': args['index'].after_verify = lambda: lose_lease(sessions, args['claim'])
    with sessions.begin() as s:
        if failure == 'receipt': s.get(IngestionJob, args['claim'].job_id).staging_receipt = {}
        if failure == 'revoked': s.get(Membership, (args['claim'].tenant_id, claim_request[0]['user_id'])).status = 'REVOKED'
        if failure == 'deleted':
            from datetime import datetime, timezone
            s.get(Document, args['claim'].document_id).deleted_at = datetime.now(timezone.utc)
        if failure == 'superseded':
            s.add(DocumentVersion(id=uuid4(), document_id=args['claim'].document_id, version_number=2, status='READY', storage_key='test/new'))
    with pytest.raises((PublicationRejected, StagingRejected)):
        publish_verified_index(**args)
    with sessions() as s:
        assert s.get(DocumentPublication, args['claim'].document_id) is None
        assert s.get(Document, args['claim'].document_id).active_version_id is None


@pytest.mark.parametrize('who', ['nonowner', 'wrong_tenant', 'unknown', 'revoked', 'inactive_tenant'])
def test_retrieval_denied_before_vector_access(sessions, staged_input, claim_request, who):
    args = staged_input
    stage_claimed_index(**args)
    publish_verified_index(**args)
    def forbidden(*a, **kw): pytest.fail('unauthorized vector query')
    args['index'].search_publication = forbidden
    user = claim_request[0]['user_id']
    kwargs = {}
    if who == 'nonowner': user = claim_request[1]
    if who == 'wrong_tenant': kwargs['tenant_id'] = claim_request[2]
    if who == 'unknown': kwargs['document_id'] = uuid4()
    with sessions.begin() as s:
        if who == 'revoked': s.get(Membership, (args['claim'].tenant_id, user)).status = 'REVOKED'
        if who == 'inactive_tenant': s.get(Tenant, args['claim'].tenant_id).status = 'DISABLED'
    with pytest.raises(RetrievalDenied):
        read(args, user, **kwargs)


def test_forged_vector_result_fails_closed(staged_input, claim_request):
    args = staged_input
    stage_claimed_index(**args)
    publish_verified_index(**args)
    point = next(iter(args['index'].points.values()))
    args['index'].search_publication = lambda *a: [{**point, 'score': 1, 'payload': {**point['payload'], 'tenant_id': str(uuid4())}}]
    with pytest.raises(RuntimeError, match='scope_or_identity'):
        read(args, claim_request[0]['user_id'])


def test_auth_revocation_during_query_drops_results(sessions, staged_input, claim_request):
    args = staged_input
    stage_claimed_index(**args)
    publish_verified_index(**args)
    def search(*a):
        with sessions.begin() as s:
            s.get(Membership, (args['claim'].tenant_id, claim_request[0]['user_id'])).status = 'REVOKED'
        return []
    args['index'].search_publication = search
    with pytest.raises(RetrievalDenied): read(args, claim_request[0]['user_id'])


def test_http_retrieval_contract(api, staged_input):
    from app.routers import retrieval
    client, app, _, args, token, other, _ = api
    app.include_router(retrieval.router)
    app.state.document_storage = staged_input['storage']
    app.dependency_overrides[retrieval.get_retrieval_resources] = lambda: (staged_input['embedder'], staged_input['index'])
    searchable(staged_input['index'])
    stage_claimed_index(**staged_input)
    url = f"/tenants/{args['tenant_id']}/documents/{staged_input['claim'].document_id}/retrieve"
    headers = {'Authorization': 'Bearer '+token()}
    assert client.post(url, json={'query':'hello'}, headers=headers).status_code == 409
    publish_verified_index(**staged_input)
    response = client.post(url, json={'query':'hello'}, headers=headers)
    assert response.status_code == 200 and response.json()['matches'][0]['text'] == 'hello world'
    assert 'manifest_key' not in response.text and 'attempt' not in response.text
    assert client.post(url, json={'query':'hello'}).status_code == 401
    assert client.post(url, json={'query':'hello'}, headers={'Authorization':'Bearer '+token(other)}).status_code == 404
    assert client.post(url, json={'query':'hello','collection':'anything'}, headers=headers).status_code == 422


@pytest.mark.skipif(os.getenv('RUN_REAL_QDRANT') != '1', reason='Real Qdrant opt-in required')
def test_real_publication_and_scoped_retrieval(staged_input, claim_request):
    snapshot = Path.home()/'.cache/huggingface/hub/models--sentence-transformers--all-MiniLM-L6-v2/snapshots/1110a243fdf4706b3f48f1d95db1a4f5529b4d41'
    index = QdrantStaging(collection='rag_publish_test_'+uuid4().hex)
    try:
        index.setup()
        args = {**staged_input, 'embedder': IngestionEmbedder(snapshot), 'index': index}
        stage_claimed_index(**args)
        # Unpublished points in a different attempt must not enter results.
        p = index.request('POST', index.path+'/points/scroll', {'limit':1,'with_vector':True,'with_payload':True})['result']['points'][0]
        index.upsert([{**p, 'id':str(uuid4()), 'payload':{**p['payload'],'attempt':str(uuid4())}}])
        publish_verified_index(**args)
        matches = read(args, claim_request[0]['user_id'])
        assert len(matches) == 1 and matches[0]['text'] == 'hello world'
    finally:
        index.request('DELETE', index.path)


def test_failed_new_attempt_preserves_current_publication(sessions, staged_input, claim_request, extractor):
    from dataclasses import replace
    from datetime import datetime, timezone, timedelta
    from services.ingestion_manifest_service import persist_claimed_manifest
    from test_ingestion_indexing import Index
    args = staged_input
    searchable(args['index'])
    stage_claimed_index(**args)
    original = publish_verified_index(**args)
    # A separate job for version 2 stages unsuccessfully; version 1 keeps serving.
    old_claim = args['claim']
    version_id, job_id, token = uuid4(), uuid4(), uuid4()
    with sessions.begin() as s:
        s.add(DocumentVersion(id=version_id, document_id=old_claim.document_id, version_number=2, status='READY', storage_key='test/version2'))
        s.flush()
        s.add(IngestionJob(id=job_id, tenant_id=old_claim.tenant_id, document_id=old_claim.document_id,
            version_id=version_id, processing_profile=old_claim.processing_profile, status='RUNNING',
            lease_token=token, lease_expires_at=datetime.now(timezone.utc)+timedelta(minutes=2)))
    newer = replace(old_claim, job_id=job_id, version_id=version_id, lease_token=token)
    manifest = extractor.manifest(['new version'], version_id=version_id, source_sha256='b'*64)
    persist_claimed_manifest(session_factory=sessions, storage=args['storage'], claim=newer, manifest=manifest)
    new_args = {**args, 'claim':newer, 'index':Index()}
    stage_claimed_index(**new_args)
    new_args['index'].visible = False
    with pytest.raises(PublicationRejected): publish_verified_index(**new_args)
    with sessions() as s:
        assert s.get(DocumentPublication, old_claim.document_id).publication_id == original
        assert s.get(Document, old_claim.document_id).active_version_id == old_claim.version_id
    assert read(args, claim_request[0]['user_id'])[0]['text'] == 'hello world'


def test_revocation_at_final_publish_check(sessions, staged_input, claim_request):
    stage_claimed_index(**staged_input)
    def revoke():
        with sessions.begin() as s:
            s.get(Membership, (staged_input['claim'].tenant_id, claim_request[0]['user_id'])).status = 'REVOKED'
    staged_input['index'].after_verify = revoke
    with pytest.raises(PublicationRejected, match='owner_not_eligible'):
        publish_verified_index(**staged_input)
    with sessions() as s:
        assert s.get(DocumentPublication, staged_input['claim'].document_id) is None
