"""Bounded document retrieval only. No Qdrant administration or generation."""
from functools import lru_cache
import os
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ConfigDict
from sqlalchemy.exc import SQLAlchemyError
from app.auth import bearer_scheme
from app.keyed_upload_auth import get_keyed_upload_principal
from app.tenant_auth import TenantPrincipal
from app.dependencies import get_document_storage
from services.ingestion_embedding import IngestionEmbedder
from services.qdrant_staging import QdrantStaging
from services.document_retrieval_service import retrieve_document, RetrievalDenied, PublicationNotReady, QueryRejected

router = APIRouter(prefix='/tenants/{tenant_id}/documents', tags=['retrieval'])


class RetrievalRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=5, ge=1, le=10)


@lru_cache(maxsize=1)
def _encoder(path):
    return IngestionEmbedder(path)


def get_retrieval_resources():
    path = os.getenv('INGESTION_MODEL_PATH')
    if not path:
        raise HTTPException(503, detail={'code': 'retrieval_unavailable'})
    try:
        return _encoder(path), QdrantStaging()
    except Exception:
        raise HTTPException(503, detail={'code': 'retrieval_unavailable'}) from None


def get_retrieval_principal(request: Request, tenant_id: UUID, credentials=Depends(bearer_scheme)):
    try:
        return get_keyed_upload_principal(request, tenant_id, credentials)
    except SQLAlchemyError:
        raise HTTPException(503, detail={'code': 'retrieval_unavailable'}) from None


@router.post('/{document_id}/retrieve')
def retrieve(document_id: UUID, body: RetrievalRequest, request: Request,
             principal: TenantPrincipal = Depends(get_retrieval_principal),
             storage=Depends(get_document_storage), resources=Depends(get_retrieval_resources)):
    try:
        hits = retrieve_document(session_factory=request.app.state.session_factory, storage=storage,
            tenant_id=principal.tenant_id, user_id=principal.user_id, document_id=document_id,
            query=body.query, limit=body.limit, embedder=resources[0], index=resources[1])
        return {'matches': hits}
    except RetrievalDenied:
        raise HTTPException(404, detail={'code': 'document_not_found'}) from None
    except PublicationNotReady:
        raise HTTPException(409, detail={'code': 'document_not_ready'}) from None
    except QueryRejected:
        raise HTTPException(422, detail={'code': 'invalid_retrieval_request'}) from None
    except Exception:
        raise HTTPException(503, detail={'code': 'retrieval_unavailable'}) from None
