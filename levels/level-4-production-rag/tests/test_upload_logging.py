import json
import logging
from io import BytesIO
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import anyio
import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

from app import auth
from app import keyed_upload_auth
from app.middleware import register_middleware
from services import keyed_upload_application as keyed
from services.document_upload_service import persist_document_upload
from services.fenced_upload_service import UploadWriteUncertain
from services.minio_storage import MinIOStorage
from services.upload_claim_service import ClaimOutcome
from services.upload_logging import log_upload_event, upload_log_context
from test_upload_validator import upload_app

SECRETS = ["PRIVATE_BODY", "PRIVATE_CREDENTIAL", "PRIVATE_IDEMPOTENCY",
           "PRIVATE_OBJECT_KEY", "PRIVATE_EXCEPTION", "https://private/?signature=SECRET"]


@pytest.fixture
def fail_logging(request):
    calls = []

    class FailingHandler(logging.Handler):
        def emit(self, record):
            if hasattr(record, "upload_event"):
                calls.append(record.upload_event["event"])
                raise RuntimeError("deliberate handler failure")

    logger = logging.getLogger("uvicorn.error")
    handler = FailingHandler()
    if request.param:
        logger.addHandler(handler)
    try:
        yield calls if request.param else None
    finally:
        logger.removeHandler(handler)
        handler.close()


def events(caplog):
    for secret in SECRETS:
        assert secret not in caplog.text
        assert secret not in repr([r.__dict__ for r in caplog.records])
    records = [r for r in caplog.records if hasattr(r, "upload_event")]
    assert records
    for record in records:
        assert record.exc_info is None
        assert json.loads(record.getMessage()) == record.upload_event
        assert set(record.upload_event) == {
            "event", "request_id", "outcome", "reason", "http_status", "elapsed_ms",
        }
    return [r.upload_event for r in records]


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
@pytest.mark.parametrize("mode,status,reason", [
    ("admission", 503, "capacity_exceeded"),
    ("idle", 408, "idle_deadline"),
    ("total", 408, "total_deadline"),
])
async def test_route_failure_events(upload_app, caplog, mode, status, reason):
    app, path = upload_app
    app.state.settings = SimpleNamespace(upload_body_idle_timeout_seconds=0.02 if mode == "idle" else 0.5,
                                         upload_body_total_timeout_seconds=0.15 if mode == "total" else 1)
    gate = app.state.upload_admission
    held = 0
    messages = []
    reads = 0

    async def receive():
        nonlocal reads
        assert mode != "admission", "Admission rejection read the body"
        await anyio.sleep(0.2 if mode == "idle" else 0.02)
        chunk = (b'--test\r\nContent-Disposition: form-data; name="file"; '
                 b'filename="private.pdf"\r\n\r\n%PDF-PRIVATE_BODY') if reads == 0 else b"PRIVATE_BODY"
        reads += 1
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message):
        messages.append(message)

    try:
        if mode == "admission":
            while gate.acquire(blocking=False):
                held += 1
        with anyio.fail_after(2):
            await app({
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "POST", "scheme": "http", "path": path,
                "raw_path": path.encode(), "query_string": b"", "state": {"request_id": "route-id"},
                "headers": [(b"content-type", b"multipart/form-data; boundary=test"),
                            (b"authorization", b"Bearer PRIVATE_CREDENTIAL"),
                            (b"idempotency-key", b"PRIVATE_IDEMPOTENCY")],
                "client": ("127.0.0.1", 1), "server": ("test", 80),
            }, receive, send)
    finally:
        for _ in range(held):
            gate.release()
    start = next(m for m in messages if m["type"] == "http.response.start")
    assert start["status"] == status
    body = json.loads(b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body"))
    assert body == {"detail": {"code": "upload_capacity_exceeded" if mode == "admission" else "upload_body_timeout"}}
    if mode == "admission":
        assert dict(start["headers"])[b"retry-after"] == b"1"
    if mode == "total":
        assert reads >= 3
    event, = events(caplog)
    assert event["reason"] == reason and event["http_status"] == status
    assert event["request_id"] == "route-id" and event["elapsed_ms"] >= 0
    assert event["event"] == ("upload_admission_rejected" if mode == "admission" else "upload_body_timeout")


@pytest.mark.parametrize("failure,reason", [
    (PoolTimeout("PRIVATE_EXCEPTION"), "pool_exhausted"),
    (OperationalError(None, None, RuntimeError("PRIVATE_EXCEPTION")), "connection_unavailable"),
])
def test_auth_acquisition_event(monkeypatch, caplog, failure, reason):
    monkeypatch.setattr(auth, "verify_access_token", lambda **kw: {"sub": str(uuid4())})
    session = Mock()
    session.connection.side_effect = failure
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        jwt_public_key=b"PRIVATE_CREDENTIAL", jwt_issuer="test", jwt_audience="test")))
    with upload_log_context("auth-id"), pytest.raises(HTTPException) as caught:
        auth.get_current_user(request, HTTPAuthorizationCredentials(
            scheme="Bearer", credentials="PRIVATE_CREDENTIAL"), session)
    assert caught.value.status_code == 503
    assert caught.value.detail == {"code": "retryable"}
    assert caught.value.headers == {"Retry-After": "1"}
    session.scalar.assert_not_called()
    event, = events(caplog)
    assert event["event"] == "db_acquisition_failed" and event["reason"] == reason
    assert event["request_id"] == "auth-id" and event["http_status"] == 503


@pytest.mark.parametrize("kind", ["database", "storage"])
@pytest.mark.parametrize("fail_logging", [False, True], indirect=True)
def test_worker_request_id_and_safe_http_outcome(upload_app, monkeypatch, caplog, kind, fail_logging):
    app, path = upload_app
    register_middleware(app)
    app.state.db_engine = Mock()
    principal = SimpleNamespace(tenant_id=uuid4(), user_id=uuid4())
    # The separate keyed APIRoute uses its own dependency graph. Supply the
    # resources it reads and stub identity checks, not app dependency overrides.
    app.state.session_factory = MagicMock()
    app.state.document_storage = Mock()
    monkeypatch.setattr(keyed_upload_auth, "get_current_user", lambda **kw: principal)
    monkeypatch.setattr(keyed_upload_auth, "get_current_tenant_member", lambda **kw: principal)
    monkeypatch.setattr(keyed, "create_claim_session_factory", lambda engine: Mock())
    threads = []

    def claim(**kwargs):
        threads.append(get_ident())
        if kind == "database":
            raise PoolTimeout("PRIVATE_EXCEPTION")
        return SimpleNamespace(outcome=ClaimOutcome.CLAIMED, claim=Mock())

    def write(**kwargs):
        raise UploadWriteUncertain(" ".join(SECRETS))

    monkeypatch.setattr(keyed, "claim_upload", claim)
    monkeypatch.setattr(keyed, "execute_claimed_upload", write)
    with TestClient(app) as client:
        loop_thread = client.portal.call(get_ident)
        response = client.post(path, headers={"Idempotency-Key": "PRIVATE_IDEMPOTENCY",
                               "Authorization": "Bearer PRIVATE_CREDENTIAL"},
                               files={"file": ("test.pdf", b"%PDF-PRIVATE_BODY")})
    assert threads and all(t != loop_thread for t in threads)
    assert response.status_code == 503 and response.headers["Retry-After"] == "1"
    assert response.json() == {"detail": {"code": "retryable" if kind == "database" else "unresolved"}}
    if fail_logging is not None:
        assert fail_logging == ["upload_database_failed" if kind == "database" else "upload_storage_failed"]
        return
    event, = events(caplog)
    assert event["request_id"] == response.headers["X-Request-ID"]
    assert event["http_status"] == 503 and event["elapsed_ms"] >= 0
    assert event["event"] == ("upload_database_failed" if kind == "database" else "upload_storage_failed")


@pytest.mark.parametrize("method,sdk_method", [
    ("save", "upload_fileobj"), ("open", "get_object"), ("delete", "delete_object"),
])
@pytest.mark.parametrize("fail_logging", [False, True], indirect=True)
def test_minio_event_preserves_exception(caplog, method, sdk_method, fail_logging):
    client = Mock()
    failure = RuntimeError(" ".join(SECRETS))
    getattr(client, sdk_method).side_effect = failure
    storage = MinIOStorage(client, "PRIVATE_CREDENTIAL")
    kwargs = {"key": "PRIVATE_OBJECT_KEY"}
    if method == "save":
        kwargs["source"] = BytesIO(b"PRIVATE_BODY")
    with upload_log_context("storage-id"), pytest.raises(RuntimeError) as caught:
        getattr(storage, method)(**kwargs)
    assert caught.value is failure
    if fail_logging is not None:
        assert fail_logging == ["minio_operation_failed"]
        return
    event, = events(caplog)
    assert event["event"] == "minio_operation_failed"
    assert event["http_status"] is None and event["request_id"] == "storage-id"


@pytest.mark.parametrize("commit_fails", [False, True])
@pytest.mark.parametrize("fail_logging", [False, True], indirect=True)
def test_f01_cleanup_and_uncertainty_remain_safe(caplog, commit_fails, fail_logging):
    session, storage = Mock(), Mock()
    failure = RuntimeError(" ".join(SECRETS))
    if commit_fails:
        session.commit.side_effect = failure
    else:
        storage.save.side_effect = failure
        storage.delete.side_effect = RuntimeError("PRIVATE_EXCEPTION")
    with upload_log_context("f01-id"), pytest.raises(RuntimeError) as caught:
        persist_document_upload(session=session, storage=storage, tenant_id=uuid4(),
                                user_id=uuid4(), title="test.pdf", source=BytesIO(b"%PDF-PRIVATE_BODY"))
    assert caught.value is failure
    session.rollback.assert_called_once()
    if commit_fails:
        storage.delete.assert_not_called()
        for secret in SECRETS:
            assert secret not in caplog.text
        assert all(r.exc_info is None for r in caplog.records)
    else:
        storage.delete.assert_called_once()
        session.commit.assert_not_called()
        if fail_logging is not None:
            assert fail_logging == ["upload_storage_failed"]
            return
        event, = events(caplog)
        assert event["event"] == "upload_storage_failed" and event["http_status"] == 500


def test_context_reset(caplog):
    with upload_log_context("first-request"):
        log_upload_event("probe", outcome="failed", reason="test")
    log_upload_event("probe", outcome="failed", reason="test")
    first, second = events(caplog)
    assert first["request_id"] == "first-request"
    assert second["request_id"] is None and second["elapsed_ms"] is None
