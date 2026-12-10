# Day 12 — orphan manifest inspection; apply disabled

**The cleanup tool is dry-run/report-only and does not delete artifacts.** Real local MinIO validation demonstrated that
DELETE accepted an outdated `IfMatch` ETag and removed an overwritten object.
The SDK accepting the parameter is not evidence of server enforcement. Both CLI
and service now refuse apply before storage access; the service contains no delete
call. A second HEAD would not close the race. There is no override switch.

## Narrow candidate scope

Dry-run inspects only explicit canonical tenant/document/version/job/attempt UUID
`manifest.json` keys from Guide 08, at most 100 per invocation. There is no prefix
scan, bucket deletion, scheduler, database mutation or Qdrant cleanup. No migration
is required; head remains `a51c3e92d047`.

A `would_delete` result means a candidate passed the current conservative checks,
NOT that deletion is authorized or safe to execute separately:

- Document, version and job exist and match the key.
- Job is terminal FAILED, with no lease, bound manifest or staging receipt.
- No non-failed job for that version, source-storage reference, bound manifest
  reference, document publication or active-version pointer protects it.
- Object is JSON, has an ETag, and is at least 24 hours old by database time.
- Bucket is neither versioned nor suspended; object has no version identifier.

Missing/uncertain metadata fails closed. Source PDFs, upload objects, published
versions, all Qdrant points and missing-job artifacts are excluded. Even expired
RUNNING jobs are protected. Jobs with any manifest binding are wholly excluded.
Never change job status to make an artifact eligible.

Each candidate gets a new database transaction, checks `current_database()`, and
acquires SHARE locks on document/version/job/publication/upload metadata tables.
These prevent reference writes/reclaims during inspection; lock acquisition is
bounded to two seconds. Storage HEAD happens while locks are held, so inspection
can briefly delay unrelated writes. Use a quiet window. Locks do not make later
manual deletion safe. Metadata may change after dry-run; every scan rechecks it.

## Command

From the repository root, with an exact reviewed object key:

```bash
PYTHONPATH=levels/level-4-production-rag .venv/bin/python levels/level-4-production-rag/scripts/cleanup_ingestion_artifacts.py --expected-database rag_level4 --key '<exact-attempt-manifest-key>'
```

Repeat `--key` for multiple candidates. The URL host must be loopback, database
must match the explicit expected name and the actual connected database, and URL
query overrides are rejected. MinIO must also be loopback. Output includes exact
keys and outcomes, never contents; keep operator metadata private.

`--apply` is rejected by the CLI before resource creation, and `apply=True` is
rejected by the service before database/storage access, regardless of `--limit`.
`--limit` currently has no effect on dry-run. `--apply --limit 1` is rejected. The original proposed limit of 1–20 deletion
attempts is reserved for a future verified deletion design, not enabled behavior.
Storage client retries are disabled and connect/read timeouts are 3/5 seconds;
these are not a total operation deadline. No application/demo data was cleaned
while implementing or validating this tool.

## Real validation and limitations

Initial real validation: **1 failed, 6 passed, 1 warning in 1.74s**. The failed
check proved stale-ETag deletion was accepted by the local MinIO server. The other
checks exercised locking, concurrent cleanup, failure handling and repetition on
throwaway artifacts. This failure caused apply to be removed.

After disabling apply: focused fake and real-service checks **30 passed,
1 warning in 1.92s**. Real tests use the existing random disposable PostgreSQL
fixture and a unique MinIO bucket. They test reference/active-state changes after
scan, a competing update blocked by PostgreSQL locks, concurrent scans, repeated
inspection, and apply refusal preserving a changed object. Retention eligibility
uses a test-only clock offset; real HEAD timestamps/ETags and SQL locks are intact.
The dedicated server-capability probe deletes only its isolated test object. It
records the current server's missing IfMatch enforcement; a future server upgrade
changing that behavior requires reassessment, not silently enabling apply.

Safe deletion remains deferred until storage provides a tested atomic identity
condition (or a separately designed immutable version-specific deletion protocol).
ETag alone also cannot distinguish replacement with identical bytes. Reviewed
scan receipts, durable tombstones and cross-service reconciliation remain future
work. Nothing here provides full cleanup of Day 11 uploaded demos.

Full Level 4 verification after the safety change: **580 passed, 0 failed,
0 skipped, 2 warnings in 30.31s** with `ANSWER_PROVIDER=disabled` and
`RUN_DISPOSABLE_UPLOAD_CLAIMS=1`, `RUN_REAL_MINIO_E2E=1`,
`RUN_DISPOSABLE_UPLOAD_MIGRATION=1`, `RUN_REAL_QDRANT=1`. Warnings are the existing
Starlette/AnyIO alias deprecation and short HMAC key in a negative JWT test.
No apply request targeted the application database, configured document bucket,
or existing demo records. Fixture teardown removed only its disposable resources.

The **580-passed result is historical test evidence for this report-only revision**,
not proof that real deletion is safe. No deletion capability has been restored.
The CLI still checks that the installed SDK exposes `IfMatch`, even for inspection;
that compatibility check neither verifies server enforcement nor enables apply.
