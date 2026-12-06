from uuid import UUID
import time
import anyio
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, Header, Request
from fastapi.routing import APIRoute
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.types import Receive, Scope, Send
from sqlalchemy.orm import Session
from app.tenant_auth import (
    TenantPrincipal,
    get_current_tenant_member,
)
from services.upload_validator import (
    MAX_FILE_SIZE,
    FileTooLargeError,
    UploadValidationError,
    validate_pdf_upload,
)
from app.dependencies import get_db_session, get_document_storage
from app.config import (
    DEFAULT_UPLOAD_BODY_IDLE_TIMEOUT_SECONDS,
    DEFAULT_UPLOAD_BODY_TOTAL_TIMEOUT_SECONDS,
)
from services.document_storage import DocumentStorage
from services.document_upload_service import persist_document_upload
from app.keyed_upload_auth import get_keyed_upload_principal
from services.keyed_upload_application import execute_keyed_upload
from services.upload_http_contract import HttpOutcome
from fastapi.responses import JSONResponse
from dataclasses import asdict
from fastapi.encoders import jsonable_encoder
from services.upload_logging import upload_log_context, log_upload_event


# Bound multipart spooling too, allowing 1 MiB for encoding/extra fields.
MAX_UPLOAD_BODY_SIZE = MAX_FILE_SIZE + 1024 * 1024


class BoundedUploadRoute(APIRoute):
    def get_route_handler(self):
        legacy = super().get_route_handler()
        if self.endpoint.__name__ != "upload_document":
            return legacy
        # Select dependency graph BEFORE FastAPI resolves it. The keyed graph
        # must never instantiate legacy request-scoped auth/database dependencies.
        keyed = APIRoute(self.path, keyed_upload_document, methods=self.methods).get_route_handler()
        async def dispatch(request):
            if "idempotency-key" in request.headers:
                return await keyed(request)
            return await legacy(request)
        return dispatch

    async def handle(self, scope: Scope, receive: Receive, send: Send) -> None:
        with upload_log_context(scope.get("state", {}).get("request_id")):
            await self._handle_upload(scope, receive, send)

    async def _handle_upload(self, scope: Scope, receive: Receive, send: Send) -> None:
        bounded_handler = RequestBodyLimitMiddleware(
            super().handle, max_body_size=MAX_UPLOAD_BODY_SIZE,
        )
        if scope["method"] != "POST" or self.endpoint.__name__ != "upload_document":
            await bounded_handler(scope, receive, send)
            return

        # Runs before FastAPI's multipart parser/dependencies and before any
        # receive call. Nonblocking acquisition never queues an upload waiter.
        gate = scope["app"].state.upload_admission
        if not gate.acquire(blocking=False):
            log_upload_event("upload_admission_rejected", outcome="rejected",
                             reason="capacity_exceeded", http_status=503)
            response = JSONResponse(
                {"detail": {"code": "upload_capacity_exceeded"}},
                status_code=503,
                headers={"Retry-After": "1"},
            )
            await response(scope, receive, send)
            return
        try:
            # Bare route harnesses have no production Settings; use the same
            # defaults. Production lifespan loads and validates both settings.
            settings = getattr(scope["app"].state, "settings", None)
            idle_timeout = getattr(settings, "upload_body_idle_timeout_seconds",
                                   DEFAULT_UPLOAD_BODY_IDLE_TIMEOUT_SECONDS)
            total_timeout = getattr(settings, "upload_body_total_timeout_seconds",
                                    DEFAULT_UPLOAD_BODY_TOTAL_TIMEOUT_SECONDS)
            deadline = time.monotonic() + total_timeout
            body_complete = False

            def timeout(reason):
                log_upload_event("upload_body_timeout", outcome="rejected",
                                 reason=reason, http_status=408)
                return HTTPException(408, detail={"code": "upload_body_timeout"})

            async def receive_with_deadline():
                nonlocal body_complete
                if body_complete:
                    return await receive()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise timeout("total_deadline")
                receive_deadline = min(deadline, time.monotonic() + idle_timeout)
                try:
                    # Scope cancellation to this receive wait, never the keyed
                    # worker or subsequent database/storage operations.
                    with anyio.fail_after(min(idle_timeout, remaining)):
                        message = await receive()
                except TimeoutError as exc:
                    raise timeout("total_deadline" if remaining <= idle_timeout else "idle_deadline") from exc
                # Also reject late delivery if the event loop was stalled.
                if time.monotonic() >= receive_deadline:
                    raise timeout("total_deadline" if receive_deadline == deadline else "idle_deadline")
                if message["type"] == "http.request" and not message.get("more_body", False):
                    body_complete = True
                return message

            # Hold through route execution, response sending and dependencies.
            await bounded_handler(scope, receive_with_deadline, send)
        finally:
            # Synchronous release also runs on cancellation; no await can
            # interrupt it. The keyed non-abandoning worker remains unchanged.
            gate.release()


async def keyed_upload_document(
    request: Request,
    file: UploadFile = File(...),
    principal: TenantPrincipal = Depends(get_keyed_upload_principal),
    storage: DocumentStorage = Depends(get_document_storage),
):
    keys = request.headers.getlist("idempotency-key")
    # One opaque printable ASCII key, no trimming/normalization. Presence of an
    # invalid header never falls back to non-idempotent F01 behavior.
    if (len(keys) != 1 or not 1 <= len(keys[0]) <= 255
        or not keys[0].strip() or any(ord(c) < 33 or ord(c) > 126 for c in keys[0])):
        return JSONResponse({"detail": {"code": "invalid_request"}}, status_code=400)
    try:
        size = await validate_pdf_upload(file)
    except FileTooLargeError:
        return JSONResponse({"detail": {"code": "too_large"}}, status_code=413)
    except UploadValidationError:
        return JSONResponse({"detail": {"code": "invalid_request"}}, status_code=400)
    # FastAPI owns UploadFile lifetime; the non-abandoning worker is awaited
    # before this handler returns and the multipart exit stack closes the file.
    result = await execute_keyed_upload(
        engine=request.app.state.db_engine, storage=storage, principal=principal,
        idempotency_key=keys[0], title=file.filename, source=file.file, size_bytes=size,
    )
    if result.outcome == HttpOutcome.COMPLETED:
        return JSONResponse(jsonable_encoder(asdict(result.replay)), status_code=200)
    headers = {"Retry-After": str(result.retry_after)} if result.retry_after is not None else None
    return JSONResponse({"detail": {"code": result.outcome.value}}, status_code=result.status_code, headers=headers)


router = APIRouter(
    prefix="/tenants/{tenant_id}/documents",
    tags=["documents"],
    route_class=BoundedUploadRoute,
)


@router.post("/upload")
async def upload_document(
    tenant_id: UUID,
    file: UploadFile = File(...),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key",
        description="Optional opaque printable ASCII key, 1–255 characters; no whitespace."),
    principal: TenantPrincipal = Depends(get_current_tenant_member),
    session: Session = Depends(get_db_session),
    storage: DocumentStorage = Depends(get_document_storage),
):
    try:
        file_size = await validate_pdf_upload(file)

    except FileTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except UploadValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    try:
        document, version = persist_document_upload(
            session=session,
            storage=storage,
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            title=file.filename,
            source=file.file,
        )
    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Document upload failed",
        )

    return {
        "status": "uploaded",
        "document_id": str(document.id),
        "version_id": str(version.id),
        "tenant_id": str(principal.tenant_id),
        "filename": file.filename,
        "size_bytes": file_size,
    }
