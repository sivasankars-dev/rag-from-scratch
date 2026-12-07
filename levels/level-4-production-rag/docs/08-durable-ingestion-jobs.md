# Day 08 — Durable ingestion-job foundation

The first slice added PostgreSQL scheduling state. The next slice adds bounded
PDF text extraction and deterministic page-aware chunks/manifests through an
internal callable service. Subsequent slices add durable manifests and internal
embedding/vector staging, guarded publication and owner-scoped document retrieval.
Answer generation, cleanup scheduling and a background worker loop remain unimplemented. Each slice and its historical evidence are recorded below.

## Upload transaction

Apply Alembic revision `91ac2d38f604` (`alembic upgrade head` from Level 4,
using the established database target) before running the updated upload code.
The migration creates `ingestion_jobs`; it does not backfill old uploads or change
existing rows. Downgrade drops job history, so stop job consumers and upload
writers before any deliberate downgrade. No development database migration is
performed automatically by this code change.

F01 inserts a PENDING job before its existing completion commit. F02 inserts it
in fenced T2, including recovery/reconciliation paths that use the same finalizer.
The job and successful upload commit together or roll back together. Existing
pre-commit compensation and commit-uncertainty behavior remain in place. A replay
of an upload completed before this migration does not silently create a job.
Non-keyed retries still create new versions; deduplication is per version/profile,
not by file bytes or across separate non-keyed requests.

A database unique constraint on `(version_id, processing_profile)` and conflict-safe
insertion prevent duplicate jobs. Composite foreign keys bind the job's tenant,
document, and version consistently. The foundation/extraction slices selected `pdf-ingestion-v1` as a
foundation profile identifier. The extraction slice below now defines its first
concrete extraction configuration. At that checkpoint, pending foundation jobs used that configuration;
no earlier extraction artifacts exist in this implementation. Future changes require
a new profile and an explicit reprocessing policy. This is not a serving model profile.

`DocumentVersion.READY` still means the source was accepted with a storage key.
It does **not** mean parsed or searchable. Jobs independently move through
`PENDING → RUNNING → SUCCEEDED`; completion does not activate a document version.

## Worker service contract

`claim_ingestion_job(session_factory, processing_profile=..., lease_seconds=120)`
uses a short transaction and `FOR UPDATE SKIP LOCKED` to select a pending or
expired-running job. It stores a fresh UUID token and database-clock lease,
commits, closes the session, then returns an immutable claim (or None).
Processing must occur after this function returns, outside the claim transaction.
Only a trusted internal worker should call these services; no public job endpoint
or user authorization shortcut is provided.

`complete_ingestion_job(session_factory, claim)` performs a conditional update
requiring RUNNING, the matching token and an unexpired database-clock lease.
Expired or replaced tokens return False and cannot complete a newer claim.
Completion only records scheduling success: callers must not invoke it as a
substitute for actual future ingestion. Commit exceptions propagate and must be
resolved against durable state; they are not evidence that a commit failed.

There are no heartbeats, failure/backoff states, attempt history/retry cap,
scheduler, fairness guarantee, metrics, processing deadline or broker yet.
Expired work is reclaimed only when another claim call runs. Duplicate execution
is possible after expiry; token fencing protects database completion, not external
side effects. Future indexing must add isolated durable attempt outputs, hard execution
limits, serving profiles, authorization/deletion checks and fenced
publication before searchable artifacts are exposed. Existing versions need an
explicit authorized backfill plan. No READY migration is proposed in this slice.

## Verification

Focused PostgreSQL tests use the existing disposable-database harness and
`RUN_DISPOSABLE_UPLOAD_CLAIMS=1`. The shared upload harness now migrates to head,
so F02/recovery regressions exercise the new completion transaction. The Day 07
430-test result remains historical evidence, not validation of Day 08.

Focused verification: **92 passed in 5.15s** across `test_ingestion_jobs_postgres.py`,
`test_fenced_upload_postgres.py`, `test_document_upload_service.py`,
`test_upload_recovery_postgres.py`, and `test_upload_reconciliation_postgres.py`.
This is not a full-suite run. Migration execution was limited to disposable test databases.

## Bounded extraction and deterministic chunking

`services/pdf_ingestion.py` provides `PDFExtractor(tokenizer_path)` and
`extract_claimed_pdf(session_factory=..., storage=..., claim=..., extractor=...)`.
The latter reloads the current RUNNING job/token/lease and nondeleted READY version,
then closes the database session before opening its stored `storage_key`. It never
uses a client filename, title, or supplied object key. The stream is always closed.
No upload behavior, READY semantics, job completion or active version is changed.

The first extraction profile uses pypdf **6.19.0** plain extraction and tokenizers
**0.21.4**, with the locally supplied MiniLM tokenizer JSON from revision
`1110a243fdf4706b3f48f1d95db1a4f5529b4d41`. Its SHA-256 is checked against
`be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037`.
Unsupported runtime/artifact versions fail closed. No model weights are loaded,
no embedding is computed, and this service never downloads a tokenizer.
The inspected revision's `sentence_bert_config.json` sets a **256-token** window;
200 content tokens plus the tokenizer's two special tokens fit. Truncation and
padding are disabled, and emitted text is re-tokenized to check the full window.
A future embedding service must verify the same profile/window before use.

Limits follow guide 02 except that the existing **10 MiB** source ceiling is
preserved (the design's 20 MiB remains historical). The limits are **100 pages**,
**2,000,000 extracted characters** across pages and **5,000 chunks**. These are
fixed profile values, not live environment tuning. Page-local token windows use
**200 tokens with 30-token overlap**. Blank pages emit no chunks; numbering remains
one-based from the original PDF. Text is not whitespace-normalized; token offsets
slice the original extracted page text. Windows never cross page boundaries.
Invalid/encrypted/over-limit PDFs are rejected with stable reason codes. Documents
with no extractable text report `no_extractable_text_ocr_required`; OCR is absent.
Mixed PDFs retain text from extractable pages and do not invent text for images.

The returned JSON-compatible manifest contains the version ID, source SHA-256,
complete extraction profile and profile hash, page/text counts, and ordered chunks.
Each chunk has page number, token/character offsets, text, content SHA-256 and a
stable identity derived from version/source/profile/content/offsets. Canonical JSON
uses sorted keys and UTF-8; the manifest has its own SHA-256. No timestamp, random
claim token or attempt ID enters logical identities, so the same bytes/version/profile
produce the same manifest. Future external output namespaces must additionally
include the execution attempt token to fence stale writers.

**Historical extraction-only limits:** that slice returned manifests in memory.
The persistence follow-up below now stores and binds immutable manifests;
publication and indexing remain absent. The source digest records bytes actually read; current
storage references are object keys, not S3 version IDs, so out-of-band replacement
is not prevented here. Ownership can expire during extraction; any future artifact
commit/publication must recheck the fence and current authorization. Failures do
not yet transition a job to a durable diagnostic state. Library decoding/page-tree
traversal may allocate or consume CPU before text/page checks fire; these are
accepted-output bounds, not a hostile-PDF sandbox, hard RSS ceiling or wall-clock
deadline. Add subprocess isolation and hard resource limits before an automatic
worker accepts untrusted PDFs. Storage reads retain the existing MinIO per-read
limits, not a whole-download deadline. Never log manifest text or source contents.

Focused tests require the pinned tokenizer already cached locally. The PostgreSQL
source-reference test uses `RUN_DISPOSABLE_UPLOAD_CLAIMS=1` and disposable databases.

Extraction-slice verification: **15 passed in 1.37s** across `test_pdf_ingestion.py`,
`test_pdf_ingestion_postgres.py`, and `test_ingestion_jobs_postgres.py`. No full-suite
run was performed for this slice.

## Durable attempt-scoped manifest artifacts

Apply migration `c28f6a90d713` (`alembic upgrade head`) before running manifest
persistence. It adds nullable `manifest_key`, `manifest_sha256`, and JSONB
`manifest_profile` to jobs, with an all-present/all-absent constraint. It does not
backfill, change upload completion, or alter document-version READY semantics.
Existing Day 08 databases can upgrade from `91ac2d38f604`; no application-database
migration was performed during implementation. Downgrade drops bindings, not objects.

`extract_and_persist_manifest` composes extraction with `persist_claimed_manifest`.
Persistence freezes canonical JSON, validates version/profile identity and internal
digests, and caps the serialized artifact at **32 MiB**. A short database preflight
checks the current job identity, status, token and lease and closes before storage I/O.
The key is server-derived:

```text
tenants/{tenant}/documents/{document}/versions/{version}/ingestion/{job}/attempts/{lease_token}/manifest.json
```

The new `ArtifactStorage.create_artifact` contract is separate from PDF `save`.
MinIO uses a single `put_object` with JSON content type and `IfNoneMatch="*"`;
there is no HEAD-then-PUT race and no overwrite fallback. An existing key is read
with a bounded read and accepted only when bytes match exactly. Different bytes
raise `attempt_manifest_conflict`. Conditional-write support was tested on local
MinIO; other S3-compatible deployments must support this operation. HTTP 409,
network errors and uncertain PUT acknowledgements propagate without binding.

After acknowledged creation or verified identical bytes, a short conditional
UPDATE binds the key, full-artifact SHA-256 and complete extraction profile only
while the matching job/tenant/document/version/profile/token remains RUNNING with
an unexpired database-clock lease. The bound digest covers the entire stored JSON;
the embedded manifest digest covers the JSON without its own digest field.
An identical retry of the same attempt is allowed. A different existing binding
is never replaced, including by a newer claim: once bound, that frozen artifact
requires explicit reuse/recovery policy rather than silent re-extraction.
Binding does not complete the job or activate its version.

A worker losing ownership during PUT returns False at binding; a newer attempt's
namespace and binding are unaffected. No database transaction spans PUT or GET.
There is no deletion on storage failure, stale lease, binding failure, or ambiguous
commit. A PUT followed by crash can leave an unbound artifact: it is only an orphan
candidate, not proof of safe deletion or ingestion success. A lost binding commit
acknowledgement must be reconciled against durable job state. Automatic orphan
cleanup, artifact reuse after takeover, object-lock/IAM enforcement, deletion
coordination and recovery scheduling remain follow-ups. The immutability guarantee
covers this conditional-write interface, not privileged out-of-band writes/deletes.
The existing parser isolation and whole-transfer deadline limitations still apply.

Pre-change full opt-in baseline: **445 passed, 0 failed, 0 skipped, 2 warnings in
21.61s**. This supersedes earlier focused evidence as the baseline for this slice.

Manifest focused verification: **8 passed, 1 warning in 1.38s**. Final full Level 4
verification: **453 passed, 0 failed, 0 skipped, 2 warnings in 22.07s**, using:

```bash
RUN_DISPOSABLE_UPLOAD_CLAIMS=1 RUN_REAL_MINIO_E2E=1 RUN_DISPOSABLE_UPLOAD_MIGRATION=1 \
PYTHONPATH=levels/level-4-production-rag .venv/bin/python -m pytest -q --tb=short levels/level-4-production-rag/tests
```

Warnings remain the Starlette BlockingPortal deprecation and the deliberately
short HMAC key in a negative JWT test. Only disposable databases/buckets were used
for the new manifest tests; configured application data was not migrated.

## Embedding and vector-index staging (current slice)

### Profile compatibility

New jobs now record **`pdf-ingestion-v2`**, and new manifests include the full
embedding configuration alongside extraction settings. Existing v1 jobs/manifests
are not rewritten or silently interpreted as v2. The default worker claims v2;
index staging rejects profiles without the exact v2 embedding specification.
To reprocess an old version, explicitly enqueue a new version/profile job and
extract/bind a new manifest. This is an internal operator workflow, not an automatic
backfill or migration of old content. Upload success, compensation, uncertainty and
READY semantics remain unchanged.

The ingestion-only `IngestionEmbedder(snapshot_path)` is separate from the existing
embedding/debug API. It uses a locally supplied MiniLM snapshot at revision
`1110a243fdf4706b3f48f1d95db1a4f5529b4d41`; all ten model/tokenizer/config artifacts
are SHA-256 checked against `services/ingestion_embedding.py`. No model download
or floating model alias is used. The profile pins sentence-transformers 5.2.3,
transformers 4.47.1 and torch 2.4.1, CPU inference, **384 dimensions**, normalized
vectors and **Cosine** distance. The loaded 256-token window is verified, and text
is checked with special tokens before encoding so accepted chunks cannot be
silently truncated. Batches contain at most 32 chunks. Non-finite, wrong-sized,
non-unit or missing vectors abort staging.

### Local Qdrant settings

Compose adds only an opt-in `indexing` service, pinned to
**`qdrant/qdrant:v1.14.1`**, with a dedicated `qdrant_data` volume, telemetry disabled
and HTTP bound to **127.0.0.1:6333**. This is a tested local-development compatibility
pin, not a production deployment/security recommendation. No public or gRPC port
is exposed. PostgreSQL/MinIO settings are untouched.

```bash
docker compose -f levels/level-4-production-rag/compose.yaml --profile indexing up -d qdrant
```

`QdrantStaging()` uses `QDRANT_URL` (default `http://127.0.0.1:6333`) and a stdlib
REST adapter with a 10-second per-request timeout and no automatic retries.
No Qdrant Python SDK or extra dependency is introduced. Explicitly call `setup()`
once to provision/validate the shared **`rag_pdf_ingestion_v2_staging`** collection.
The collection uses 384-dimensional cosine vectors, one shard, one replica,
write consistency 1, HNSW m=16/ef_construct=100, indexing threshold 20000 and no
quantization. Keyword indexes cover tenant, document, version, job, attempt,
manifest digest and visibility. Existing incompatible collection settings or
server versions fail closed; staging validates these settings on each invocation.
This is one shared collection for the profile, not one per document.

### Fenced staging and exact visibility verification

After migration **`e39a1c70b825`** (`alembic upgrade head`), use the internal
`stage_claimed_index(session_factory=..., storage=..., claim=..., embedder=..., index=...)`.
It reloads the current lease and bound manifest reference, closes the database
session, reads the bounded artifact and checks its full binding digest, embedded
manifest digest, recorded profile, every chunk content hash and reconstructed
chunk identity. Nothing is derived from a client filename or caller-supplied key.
An older lease's bound immutable manifest may be reused by a fresh claim of the
same job/profile; its new vector output always has a new attempt namespace.

Before encoding each batch and again immediately before each vector write, the
service reloads lease ownership and the unchanged manifest binding. Model,
object-store and Qdrant I/O occur outside database transactions. UUIDv5 point IDs
include tenant/document/version/job, lease token, manifest digest, profile digest
and chunk ID. Payloads contain provenance and hashes, not chunk text, and always
carry `visibility=staging`. Identical retries address the same points; a replacement
lease cannot share point IDs with an older attempt. A stale writer already in
flight may finish a write, but only into its isolated staging namespace.

Writes require `wait=true`, strong ordering and a completed acknowledgement.
Verification is stronger than GET/existence or count: an exact filtered count
excludes extra points, then **each expected ID** is queried with its vector through
the actual `/points/query/batch` reader path. Queries require the full staging scope
plus the expected ID, return payloads, and use **exact=false, hnsw_ef=128,
indexed_only=false**, no score threshold, limit 1. Every returned identity and full
payload must match, with cosine self-score >=0.999. This verifies visibility of all
expected chunk identities under these reader settings, including unindexed segments;
it does not benchmark recall of unrestricted semantic top-k retrieval.

Only after that check can a final lease- and manifest-guarded SQL UPDATE write
`staging_receipt` (collection, attempt, manifest/profile digests, point-ID-set digest,
point count, server version and reader settings). A failed/stale/partial attempt
cannot produce this receipt. A retry clears its previous receipt before writing;
a takeover also clears old verification. Commit errors remain uncertain and require
inspection of durable state; there is no compensating vector/artifact deletion.
Job status remains RUNNING and document/version/active pointer are unchanged.

**A verified staging receipt is not permission to serve a document.** No point is
marked published and no application search or Q&A route is added. Only the internal
verification probe reads staging. Qdrant's direct administrative API can query raw
staging points; network isolation is not an authorization/publication substitute.
Any future reader must filter to an authorized, database-bound active publication
identity, never query the shared collection without that allowlist. Neither partial
nor stale attempts have such a publication. Membership/deletion/desired-generation
checks, atomic activation, publication schema, reader leases, heartbeat/retry
policy, quotas, cleanup after stale writers drain, scheduler, parser isolation,
whole-operation deadlines, recall/load benchmarks and HA remain follow-ups.
A receipt is point-in-time evidence, not a guarantee against later administrative
Qdrant deletion or corruption. Future activation must revalidate it.

Protocol references for the pinned server:
[Qdrant 1.14 query API](https://api.qdrant.tech/v-1-14-x/api-reference/search/query-points),
[upsert wait/ordering](https://api.qdrant.tech/v-1-14-x/api-reference/points/upsert-points).
The [optimizer documentation](https://qdrant.tech/documentation/operations/optimizer/)
explains why `indexed_only=true` can omit unindexed points; it is deliberately not
used by this reader. No deferred-visibility optimizer feature is enabled.

Focused tests use `RUN_DISPOSABLE_UPLOAD_CLAIMS=1 RUN_REAL_QDRANT=1`, a disposable
PostgreSQL database, a random Qdrant collection removed on teardown, and the pinned
model already cached locally. Source/manifest storage is faked in the staging tests;
real MinIO conditional-write evidence is recorded in the previous slice.

Final focused verification: **25 passed, 1 warning in 5.21s** across
`test_ingestion_indexing.py`, `test_pdf_ingestion.py`, and
`test_ingestion_jobs_postgres.py`, with both opt-in flags above. This includes real
CPU embeddings and Qdrant search visibility, identity corruption/deletion, stale
leases during encode/write/verify, partial writes, malformed vectors, and retry
isolation. The warning is the existing Starlette BlockingPortal deprecation.
No full Level 4 suite was rerun for this slice; earlier full-suite results are
historical. Application databases were not migrated.

## Guarded publication and tenant-scoped retrieval (current slice)

Earlier sections describe historical staging-only checkpoints. This slice adds
an explicit internal publication operation and a bounded retrieval endpoint;
there is still no answer generation, broker, scheduler or physical cleanup.

### Database-authoritative publication

Migration **`f40b2d81c936`** creates `document_publications`, a current-publication
binding keyed by document, with tenant/document/version foreign keys and a unique
publication ID. It records the immutable manifest key/digest/profile, verified
receipt and execution identity. Existing active version pointers are not backfilled
into vector publications. `READY` continues to mean accepted source, not searchable.
Apply `alembic upgrade head` before use; application databases were not migrated
by this implementation session.

`publish_verified_index(session_factory=..., storage=..., claim=..., embedder=..., index=...)`
is an internal worker/operator function, not a public administrative endpoint.
It validates the live lease and bound manifest, re-embeds the exact manifest chunks
with the pinned profile, reconstructs all expected point identities, matches the
entire stored receipt, and re-runs the Qdrant search-visibility checks. All object,
model and vector I/O completes outside database transactions.

The final short transaction takes shared locks on the active owner user, tenant
and membership, then locks the nondeleted document, its versions in version-number
order, and the claimed job. It rechecks the exact receipt and manifest binding.
Only the highest-numbered currently READY version can publish. Locking the document
and its version rows serializes accepted-version changes at this boundary; there
is not yet a separate desired-generation lifecycle. This blocks an older completed
job from replacing a newer accepted version. A newer failed attempt leaves the
previous published version available.

After flushing the publication binding and `active_version_id`, a conditional
job UPDATE still requires the current token and an unexpired database-clock lease.
Zero rows rolls back the entire activation. Success marks the job SUCCEEDED and
clears its lease atomically with publication; version READY remains unchanged.
Revoked/disabled ownership, deletion, stale receipt/token, expired lease, missing
or mismatched search results and superseded versions all prevent activation.
A commit exception remains uncertain: inspect the durable publication/job rather
than compensating by deleting vectors. A repeated call with the now-completed
claim is rejected; inspect the recorded publication to resolve an acknowledged or
uncertain prior completion. Publication history is not retained by this current-row
schema; replacing a binding does not delete old artifacts or points.

Points retain their original immutable attempt namespace and `visibility=staging`
payload. Publication does not flip individual point flags or move batches between
collections. PostgreSQL's current publication grants the reader permission to query
exactly that previously verified namespace. This avoids partially visible flag
updates across stores. Partial and stale namespaces have no active binding, so
normal retrieval never selects them. Raw Qdrant administration remains an internal
operator capability and is not exposed through FastAPI.

### Retrieval API

```text
POST /tenants/{tenant_id}/documents/{document_id}/retrieve
Authorization: Bearer <access-token>
{"query": "What does this document say?", "limit": 5}
```

This slice intentionally supports one document per request (the architecture's
up-to-ten-document selector is deferred). Query length is 1–2000 characters,
whitespace-only input is rejected, top-k is 1–10, and the pinned tokenizer also
rejects queries exceeding the 256-token model window including special tokens.
Extra request fields are forbidden; clients cannot supply collection names,
publication identities, raw vectors or Qdrant filters.

The new router reuses the existing verified JWT and active-tenant membership policy
with a short-lived auth session. The retrieval service resolves owner eligibility,
nondeleted document and current publication in a single joined SQL statement.
Same-tenant nonowners and unknown/wrong-tenant documents fail identically. A source
READY/active version without a matching verified publication is not ready for
retrieval; the old version helper cannot grant vector access by setting a pointer.

Configure **`INGESTION_MODEL_PATH`** to the already cached, pinned MiniLM snapshot
directory and use the previously documented `QDRANT_URL`. The ingestion encoder is
loaded lazily and cached per process, independently of the existing debug embedding
service. Missing/incompatible resources fail closed; no model download or fallback
profile is attempted. Qdrant provisioning still uses explicit `setup()` outside API
startup, and the stored publication's collection must match the configured reader.

The reader embeds the query using the publication's recorded profile. Its mandatory
filter includes the authorized tenant, document, published version, job, attempt,
manifest digest and namespace visibility value. It uses the same reader settings
as staging verification. Returned IDs and the complete provenance payload are
checked against the hash-verified immutable manifest; text comes from that manifest,
never arbitrary Qdrant payload text. The response contains only `matches` with
`document_id`, `version_id`, `chunk_id`, `page`, `text` and `score`; there is no generated
answer, storage key, lease token or administrative payload.

Before returning text, a fresh joined authorization/publication snapshot must still
match. Revocation, deletion or publication replacement detected during external I/O
fails closed. This is deliberately stricter than the architecture's future pinned
in-flight-read policy. No DB transaction spans embedding, storage or Qdrant I/O.
There are no physical purges in this slice, so read leases are deferred; **durable
read leases and purge coordination must precede any cleanup implementation**.
Authorization may change after the final check; this is a statement-snapshot boundary,
not instantaneous cancellation of an already authorized response.

HTTP outcomes: invalid JWT 401; inactive tenant membership 403; inaccessible/unknown
document 404; no matching publication or publication changed during retrieval 409;
invalid/over-window input 422; unavailable database/model/storage/vector backend or
invalid backend results 503. Empty vector results yield `{"matches": []}`. No raw
exception text is returned and no query/PDF content is logged by these services.

### Evidence and remaining gaps

Focused publication/staging verification: **30 passed, 1 warning in 7.14s**.
Coverage includes live model/Qdrant publication and retrieval, unrelated attempt
isolation, missing/invisible/stale receipts, superseded versions, preserved prior
publication on failed replacement, same-tenant nonowner denial, tenant mismatch,
unknown documents, tenant disablement, revocation before activation/during reads,
forged payload rejection, and authenticated HTTP behavior.

Still deferred: answer generation, multi-document selection, publication history,
explicit desired generations, durable read leases, deletion/cleanup scheduling,
heartbeat/retry policy, automatic recovery of ambiguous commits, parser process
isolation, total request/worker deadlines, retrieval admission/rate/tenant quotas,
quality/recall/load evaluation and HA. Re-embedding for publication and loading the
whole bounded manifest during retrieval prioritize correctness over efficiency.
A privileged out-of-band vector mutation after verification is outside the write
protocol; identity/digest checks catch wrong provenance, but this is not an immutable
Qdrant storage or adversarial-server guarantee. Normal writers have no deletion path
and an old claim can only address its own attempt namespace.

Final full opt-in verification for publication/retrieval: **483 passed, 0 failed,
0 skipped, 2 warnings in 25.68s**. Command from repository root:

```bash
RUN_DISPOSABLE_UPLOAD_CLAIMS=1 RUN_REAL_MINIO_E2E=1 RUN_DISPOSABLE_UPLOAD_MIGRATION=1 RUN_REAL_QDRANT=1 \
PYTHONPATH=levels/level-4-production-rag .venv/bin/python -m pytest -q --tb=short levels/level-4-production-rag/tests
```

Warnings remain the Starlette BlockingPortal deprecation and intentionally short
HMAC key in the negative JWT test. New publication migrations ran only in disposable
test databases. Real Qdrant test collections were removed after use. No application
database migration, commit, or push accompanied this slice.
