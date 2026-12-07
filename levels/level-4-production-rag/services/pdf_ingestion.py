"""Bounded extraction output and deterministic, page-local token windows.

Internal service only: no embeddings, publication, job completion or artifact writes.
"""
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path

import pypdf
import tokenizers
from tokenizers import Tokenizer
from sqlalchemy import func, select

from app.models import Document, DocumentVersion, IngestionJob
from services.ingestion_job_service import DEFAULT_PROCESSING_PROFILE
from services.upload_validator import MAX_FILE_SIZE
from services.ingestion_embedding import EMBEDDING_PROFILE

TOKENIZER_SHA256 = "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037"
TOKENIZER_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
MAX_PAGES = 100
MAX_TEXT_CHARACTERS = 2_000_000
MAX_CHUNKS = 5_000
CHUNK_TOKENS = 200
OVERLAP_TOKENS = 30
MODEL_WINDOW = 256


class ExtractionRejected(ValueError):
    """Stable safe reason code; never include source text or parser exceptions."""


def digest(value):
    return sha256(value).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class PDFExtractor:
    def __init__(self, tokenizer_path):
        # Explicit local artifact: never download or silently follow a model alias.
        data = Path(tokenizer_path).read_bytes()
        if digest(data) != TOKENIZER_SHA256:
            raise ValueError("unsupported_tokenizer_artifact")
        if pypdf.__version__ != "6.19.0" or tokenizers.__version__ != "0.21.4":
            raise ValueError("unsupported_extraction_runtime")
        self.tokenizer = Tokenizer.from_str(data.decode("utf-8"))
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        if CHUNK_TOKENS + self.tokenizer.num_special_tokens_to_add(False) > MODEL_WINDOW:
            raise ValueError("chunk_exceeds_model_window")
        self.profile = {
            "id": DEFAULT_PROCESSING_PROFILE, "schema": 1,
            "embedding": EMBEDDING_PROFILE,
            "parser": "pypdf-6.19.0/plain", "tokenizers": "0.21.4",
            "tokenizer": "sentence-transformers/all-MiniLM-L6-v2",
            "revision": TOKENIZER_REVISION, "tokenizer_sha256": TOKENIZER_SHA256,
            "window": MODEL_WINDOW, "chunk_tokens": CHUNK_TOKENS,
            "overlap_tokens": OVERLAP_TOKENS, "normalization": "none",
            "max_pages": MAX_PAGES, "max_text_characters": MAX_TEXT_CHARACTERS,
            "max_chunks": MAX_CHUNKS, "max_source_bytes": MAX_FILE_SIZE,
        }

    def extract(self, source, *, version_id):
        data = bytearray()
        while True:
            block = source.read(min(64 * 1024, MAX_FILE_SIZE + 1 - len(data)))
            if not block:
                break
            data.extend(block)
            if len(data) > MAX_FILE_SIZE:
                raise ExtractionRejected("source_too_large")
        if not data.startswith(b"%PDF-"):
            raise ExtractionRejected("invalid_pdf")
        try:
            reader = pypdf.PdfReader(BytesIO(data), strict=True)
            if reader.is_encrypted:
                raise ExtractionRejected("encrypted_pdf")
            if len(reader.pages) > MAX_PAGES:
                raise ExtractionRejected("page_limit_exceeded")
            pages = []
            total = 0
            for page in reader.pages:
                # Visitor bounds accepted text while extraction is underway.
                # It cannot bound allocations made inside the PDF decoder.
                visited = 0
                def visitor(text, *_):
                    nonlocal visited
                    visited += len(text)
                    if total + visited > MAX_TEXT_CHARACTERS:
                        raise ExtractionRejected("text_limit_exceeded")
                text = page.extract_text(visitor_text=visitor)
                total += len(text)
                if total > MAX_TEXT_CHARACTERS:
                    raise ExtractionRejected("text_limit_exceeded")
                pages.append(text)
        except ExtractionRejected:
            raise
        except Exception:
            raise ExtractionRejected("invalid_or_unsupported_pdf") from None
        if not any(text.strip() for text in pages):
            raise ExtractionRejected("no_extractable_text_ocr_required")
        return self.manifest(pages, version_id=version_id, source_sha256=digest(data))

    def manifest(self, pages, *, version_id, source_sha256):
        if len(pages) > MAX_PAGES:
            raise ExtractionRejected("page_limit_exceeded")
        if sum(map(len, pages)) > MAX_TEXT_CHARACTERS:
            raise ExtractionRejected("text_limit_exceeded")
        profile_hash = digest(canonical(self.profile))
        chunks = []
        for page_number, text in enumerate(pages, 1):
            encoded = self.tokenizer.encode(text, add_special_tokens=False)
            for start in range(0, len(encoded.ids), CHUNK_TOKENS - OVERLAP_TOKENS):
                end = min(start + CHUNK_TOKENS, len(encoded.ids))
                left, right = encoded.offsets[start][0], encoded.offsets[end - 1][1]
                content = text[left:right]
                # Offset slices preserve the original extracted text. Re-tokenize
                # to reject any window-boundary expansion, never silently truncate.
                if len(self.tokenizer.encode(content, add_special_tokens=True).ids) > MODEL_WINDOW:
                    raise ExtractionRejected("chunk_exceeds_model_window")
                entry = {"page": page_number, "token_start": start, "token_end": end,
                         "char_start": left, "char_end": right,
                         "content_sha256": digest(content.encode("utf-8"))}
                entry["id"] = digest(canonical({**entry, "version_id": str(version_id),
                    "source_sha256": source_sha256, "profile_sha256": profile_hash}))
                chunks.append({**entry, "text": content})
                if len(chunks) > MAX_CHUNKS:
                    raise ExtractionRejected("chunk_limit_exceeded")
                if end == len(encoded.ids):
                    break
        result = {"schema": 1, "version_id": str(version_id), "source_sha256": source_sha256,
                  "processing_profile": dict(self.profile), "profile_sha256": profile_hash,
                  "page_count": len(pages), "text_characters": sum(map(len, pages)), "chunks": chunks}
        return {**result, "manifest_sha256": digest(canonical(result))}


def extract_claimed_pdf(*, session_factory, storage, claim, extractor):
    """Resolve the authoritative source in a short read, then close before I/O.

    A returned manifest is not authority to publish: ownership may expire during
    extraction. Future durable writes must recheck the fence in their transaction.
    """
    with session_factory() as session:
        key = session.scalar(select(DocumentVersion.storage_key).join(
            Document, Document.id == DocumentVersion.document_id).join(
            IngestionJob, IngestionJob.version_id == DocumentVersion.id).where(
                IngestionJob.id == claim.job_id, IngestionJob.lease_token == claim.lease_token,
                IngestionJob.status == "RUNNING", IngestionJob.lease_expires_at > func.clock_timestamp(),
                IngestionJob.tenant_id == claim.tenant_id, IngestionJob.document_id == claim.document_id,
                IngestionJob.version_id == claim.version_id,
                IngestionJob.processing_profile == DEFAULT_PROCESSING_PROFILE,
                Document.deleted_at.is_(None), DocumentVersion.status == "READY"))
    if key is None or claim.processing_profile != DEFAULT_PROCESSING_PROFILE:
        raise ExtractionRejected("claim_or_source_unavailable")
    with closing(storage.open(key=key)) as source:
        return extractor.extract(source, version_id=claim.version_id)
