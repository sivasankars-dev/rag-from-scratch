import os
import pytest
from app.models import Membership
from app.routers import answers, retrieval
from services.ingestion_indexing import stage_claimed_index
from services.document_publication_service import publish_verified_index
from test_upload_claim_postgres import sessions, claim_request
from test_fenced_upload_postgres import upload
from test_pdf_ingestion import extractor
from test_ingestion_manifest import prepared
from test_ingestion_indexing import staged_input
from test_keyed_upload_router_postgres import api, signing_key
from test_document_publication import searchable
from test_answer_service import FakeProvider

pytestmark = pytest.mark.skipif(os.getenv('RUN_DISPOSABLE_UPLOAD_CLAIMS') != '1', reason='Disposable PostgreSQL opt-in required')


@pytest.fixture
def qa(api, staged_input):
    client, app, _, args, token, other, tenant = api
    app.include_router(answers.router)
    app.state.document_storage = staged_input['storage']
    app.dependency_overrides[retrieval.get_retrieval_resources] = lambda: (staged_input['embedder'], staged_input['index'])
    app.state.answer_provider = FakeProvider()
    searchable(staged_input['index'])
    stage_claimed_index(**staged_input)
    publish_verified_index(**staged_input)
    url = f"/tenants/{args['tenant_id']}/documents/{staged_input['claim'].document_id}/answer"
    return client, app, url, token, other, args, staged_input


def post(qa, token=None, body=None):
    return qa[0].post(qa[2], json=body or {'query':'How long?'}, headers={'Authorization':'Bearer '+(token or qa[3]())})


def test_answer_http_and_owner_authorization(qa):
    response = post(qa)
    assert response.status_code == 200 and response.json()['status'] == 'answered'
    assert len(qa[1].state.answer_provider.calls) == 1
    assert post(qa, token=qa[3](qa[4])).status_code == 404
    assert len(qa[1].state.answer_provider.calls) == 1
    assert qa[0].post(qa[2], json={'query':'hi'}).status_code == 401
    assert post(qa, body={'query':'hi','tools':[]}).status_code == 422


def test_empty_hits_abstain_without_provider(qa):
    qa[6]['index'].search_publication = lambda *a: []
    response = post(qa)
    assert response.status_code == 200 and response.json()['reason'] == 'insufficient_evidence'
    assert not qa[1].state.answer_provider.calls


def test_revocation_during_generation_discards_answer(qa, sessions):
    class Revoking(FakeProvider):
        async def generate(self, **kw):
            result = await super().generate(**kw)
            with sessions.begin() as s:
                s.get(Membership, (qa[5]['tenant_id'], qa[5]['user_id'])).status = 'REVOKED'
            return result
    qa[1].state.answer_provider = Revoking()
    assert post(qa).status_code == 404


def test_timeout_and_unconfigured_provider(qa):
    class Timeout:
        async def generate(self, **kw): raise TimeoutError('sensitive text')
    qa[1].state.answer_provider = Timeout()
    response = post(qa)
    assert response.status_code == 504 and 'sensitive' not in response.text
    qa[1].state.answer_provider = None
    assert post(qa).status_code == 503
