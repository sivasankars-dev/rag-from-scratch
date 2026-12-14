# Day 14 — isolated API/worker workflow verification

This checkpoint verifies the [Day 13 Compose services](13-local-api-and-worker-services.md)
through the HTTP upload and retrieval routes with the separate worker. It changes
no runtime code, upload semantics, publication rules or document-version `READY`
meaning. It is local ARM64 evidence, not production-readiness certification.

## Isolation and setup

The one-off validation harness rendered the base Compose file and application
overlay with synthetic configuration and `--env-file /dev/null`. Before starting
containers, it replaced **all backing volumes with fresh tmpfs storage**, used a
unique project/network and ephemeral loopback ports, and restricted application
bind mounts to temporary model/public-key copies. A separate project name alone
would not isolate the base file's explicitly named external volumes.

The run used the Day 13 ARM64 image `rag-level4-app:day13` (digest
`sha256:b33bc32d45c425d4aafd8b2eb45d344d1d18684210d7f7a567f1ce98d7faf467`).
Migrations were explicitly applied to the disposable database before startup.
One synthetic ACTIVE user, tenant and membership were created there; a temporary
RSA key issued an RS256 token matching the API's public key, issuer and audience.
The signing key and token were not printed or stored in the repository.

`ANSWER_PROVIDER=disabled` remained in force; no OpenAI calls were made. Existing
application volumes and demo data were untouched. No cleanup/apply command ran.
Only the disposable test resources were torn down afterward.

## Verified workflow

- Containerized API `/health` and `/ready`: **HTTP 200**.
- A non-keyed F01 upload of a one-page synthetic PDF: **HTTP 200**. The worker
  extracted text, persisted its manifest, embedded/staged chunks, published the
  verified index and completed the job.
- Retrieval: **HTTP 200**, with the expected synthetic dashboard-color fact.
  Returned chunk IDs, page 1, document/version IDs and text matched the durable
  manifest. The active version matched the publication, and source status stayed
  `READY`.
- A second PDF used keyed F02 upload. Repeating the identical keyed request
  returned the same result and created only one job for that version/profile.

## Active-job shutdown and recovery

For the second document, the worker was stopped before upload. After upload,
only the disposable MinIO container was paused to hold source-object receipt.
The worker was started directly by its container ID: Compose `start worker`
also tries to start dependencies and cannot start a paused MinIO container.
An initial harness run encountered that error; its resources were torn down and
the corrected harness ran against fresh disposable resources.

The harness observed a `RUNNING` job with no bound manifest, waited while MinIO
remained paused, sent SIGTERM to the worker, then resumed MinIO. Results:

1. The worker exited **0**. The interrupted claim remained `RUNNING` for lease
   expiry/reconciliation; it was not incorrectly completed or published.
2. Retrieval for that document returned **409** while unpublished. The first
   document's existing publication remained unchanged.
3. Restart recovered the expired claim with a fresh token. Attempt **2** succeeded,
   and retrieval returned the second expected fact with a manifest-valid citation.
4. Another restart left the publication identity and attempt count unchanged.
5. Final smoke state contained **2 succeeded jobs, 2 publications and 2 Qdrant
   points**, one point per manifest receipt. Neither document had duplicate jobs
   or publication rows.

Only the disposable worker used shortened timings: poll **0.2 s**, lease **8 s**,
heartbeat **1 s**. Production defaults were unchanged. The final worker shutdown
also exited **0**.

## Focused tests

The following existing tests ran with Level 4 on `PYTHONPATH`, endpoints pointing
only at the disposable services, offline cached models and paid generation disabled:

```text
RUN_DISPOSABLE_UPLOAD_CLAIMS=1
RUN_DISPOSABLE_UPLOAD_MIGRATION=1
RUN_REAL_MINIO_E2E=1
RUN_REAL_QDRANT=1

python -m pytest -q \
  levels/level-4-production-rag/tests/test_compose_application.py \
  levels/level-4-production-rag/tests/test_ingestion_worker.py \
  levels/level-4-production-rag/tests/test_document_publication.py \
  levels/level-4-production-rag/tests/test_ingestion_indexing.py \
  levels/level-4-production-rag/tests/test_ingestion_manifest.py \
  levels/level-4-production-rag/tests/test_pdf_ingestion.py
```

Result: **63 passed, 0 failed, 0 skipped, 1 warning in 9.98s**. The warning is the
existing Starlette/AnyIO `BlockingPortal` deprecation. The initial invocation
omitted Level 4's `PYTHONPATH` and had five collection errors; the corrected run
above passed. Tests used disposable database/bucket/collection fixtures, never
application resources. Enabling the migration flag does not mean the dedicated
migration test file was selected.

## Limits

The full Level 4 suite was **not run**. Test files outside the six listed above,
including the cleanup/apply-path and dedicated migration suites, were not run.
No full-suite pass is claimed.

The container experiment covers cooperative SIGTERM during blocked source
receipt and recovery after lease expiry. It does not cover SIGKILL, a host crash,
shutdown at every indexing/publication boundary, sustained load, multiple workers,
or every uncertain-commit scenario. Existing focused tests cover additional
fencing, retry and publication failures but do not substitute for those container
fault experiments. The smoke check preserved another document's publication;
preserving an older version of the same document is covered by the focused
publication tests, not by this container scenario. The temporary harness is not
a committed CI runner.

## SIGKILL recovery follow-up

A separate disposable Compose run used fresh tmpfs-backed PostgreSQL, MinIO and
Qdrant services. A synthetic F01 PDF upload returned HTTP 200. With MinIO paused,
the worker claimed the job; PostgreSQL showed `RUNNING`, attempt 1, with no bound
manifest. Sending SIGKILL stopped the worker with exit code 137.

After the kill, the job remained unpublished and retrieval returned HTTP 409.
Once MinIO was resumed and the lease expired, restarting the worker reclaimed the
job as attempt 2 and completed publication. Retrieval returned HTTP 200 with the
expected text and page-1 citation. For this document, the active version matched,
there was one publication and one Qdrant point. Another worker restart preserved
the publication ID and attempt count.

The test used shortened worker timings: poll 0.2 s, lease 8 s and heartbeat 1 s.
This verifies SIGKILL recovery after claim and before manifest binding. It does
not verify SIGKILL at every processing/publication boundary or a host crash. The
full Level 4 suite was not run.
