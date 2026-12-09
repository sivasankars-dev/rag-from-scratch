"""Single-document Q&A over the existing retrieval dependency and service path."""
from uuid import UUID
import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from app.routers.retrieval import (RetrievalRequest, get_retrieval_principal,
    get_retrieval_resources, retrieve)
from app.dependencies import get_document_storage
from app.tenant_auth import TenantPrincipal
from services.document_retrieval_service import _snapshot, RetrievalDenied, PublicationNotReady
from services.answer_service import answer_from_passages, ProviderTimedOut, ProviderUnavailable

router = APIRouter(prefix='/tenants/{tenant_id}/documents', tags=['answers'])


def get_answer_provider(request: Request):
    # Explicit injection only. No implicit paid client or key discovery.
    return getattr(request.app.state, 'answer_provider', None)


@router.post('/{document_id}/answer')
async def answer(document_id: UUID, body: RetrievalRequest, request: Request,
                 principal: TenantPrincipal = Depends(get_retrieval_principal),
                 storage=Depends(get_document_storage), resources=Depends(get_retrieval_resources),
                 provider=Depends(get_answer_provider)):
    def snapshot():
        return _snapshot(request.app.state.session_factory, principal.tenant_id, principal.user_id, document_id)
    def evidence():
        before = snapshot()
        result = retrieve(document_id, body, request, principal, storage, resources)
        if snapshot() != before:
            raise PublicationNotReady('publication_changed')
        return before, result['matches']
    try:
        before, passages = await anyio.to_thread.run_sync(evidence)
        result = await answer_from_passages(query=body.query, passages=passages, provider=provider)
        if await anyio.to_thread.run_sync(snapshot) != before:
            raise PublicationNotReady('publication_changed')
        return result
    except HTTPException:
        raise
    except RetrievalDenied:
        raise HTTPException(404, detail={'code':'document_not_found'}) from None
    except PublicationNotReady:
        raise HTTPException(409, detail={'code':'document_not_ready'}) from None
    except ProviderTimedOut:
        raise HTTPException(504, detail={'code':'answer_provider_timeout'}) from None
    except ProviderUnavailable:
        raise HTTPException(503, detail={'code':'answer_provider_unavailable'}) from None
    except Exception:
        raise HTTPException(503, detail={'code':'answer_unavailable'}) from None
