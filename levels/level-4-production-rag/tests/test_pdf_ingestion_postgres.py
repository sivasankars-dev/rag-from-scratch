import os
from io import BytesIO
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select
from app.models import IngestionJob
from services.document_upload_service import persist_document_upload
from services.ingestion_job_service import claim_ingestion_job
from services.pdf_ingestion import extract_claimed_pdf, ExtractionRejected
from test_upload_claim_postgres import sessions, claim_request
from test_pdf_ingestion import extractor, pdf

pytestmark = pytest.mark.skipif(os.getenv('RUN_DISPOSABLE_UPLOAD_CLAIMS') != '1', reason='Disposable PostgreSQL opt-in required')


def test_authoritative_source_and_closed_session(sessions, claim_request, extractor):
    args, _, _ = claim_request
    class Storage:
        def save(self, *, key, source):
            self.key, self.data = key, source.read()
        def open(self, *, key):
            assert key == self.key
            assert all(not s.in_transaction() for s in opened_sessions)
            self.stream = BytesIO(self.data)
            return self.stream
        def delete(self, *, key):
            raise AssertionError('unexpected compensation')
    storage = Storage()
    with sessions() as s:
        _, version = persist_document_upload(session=s, storage=storage,
            tenant_id=args['tenant_id'], user_id=args['user_id'],
            title='untrusted-name.exe', source=pdf())
        version_id = version.id
    claim = claim_ingestion_job(sessions)
    opened_sessions = []
    def tracked_session():
        s = sessions()
        opened_sessions.append(s)
        return s
    result = extract_claimed_pdf(session_factory=tracked_session, storage=storage, claim=claim, extractor=extractor)
    assert result['version_id'] == str(version_id)
    assert storage.stream.closed
    with sessions() as s:
        assert s.scalar(select(IngestionJob.status).where(IngestionJob.id == claim.job_id)) == 'RUNNING'
    with pytest.raises(ExtractionRejected, match='claim_or_source_unavailable'):
        extract_claimed_pdf(session_factory=tracked_session, storage=storage,
                            claim=replace(claim, lease_token=uuid4()), extractor=extractor)
