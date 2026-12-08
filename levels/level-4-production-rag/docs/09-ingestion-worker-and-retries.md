# Day 09 — Separate ingestion worker, leases and bounded retries

The API still only accepts uploads and enqueues durable jobs. A separate process
now polls PostgreSQL and executes one claimed job at a time. No Celery/RabbitMQ,
answer generation, cleanup scheduler or API background worker is introduced.
Day 07 upload uncertainty/compensation and the source-version `READY` meaning are
unchanged. A failing newer attempt never removes an existing publication.

## Schema and startup

Apply migration **`a51c3e92d047`** with `alembic upgrade head` from Level 4 before
running the worker. It adds persisted `attempt_count`, `max_attempts` (default 4),
`next_attempt_at`, and sanitized `last_failure_code`, and extends status with
`RETRY_WAIT` and `FAILED`. Existing RUNNING/SUCCEEDED jobs count as one historical
attempt; other existing jobs start at zero. No job is backfilled or automatically
reset. Downgrade refuses while retry/failed states remain rather than resurrecting
failed work. Application data is not migrated by tests.

Start existing PostgreSQL/MinIO and the pinned Qdrant indexing service as described
in guide 08. Configure the same database/storage settings, `QDRANT_URL`, and
`INGESTION_MODEL_PATH` pointing to the pinned local MiniLM snapshot. From repository
root run:

```bash
PYTHONPATH=levels/level-4-production-rag .venv/bin/python levels/level-4-production-rag/scripts/run_ingestion_worker.py
```

Startup validates local model/tokenizer artifacts and explicitly provisions or
validates the existing shared Qdrant collection. It never downloads a model or
runs migrations. The worker uses its own SQLAlchemy engine/pool and a second
session for heartbeat transactions, so deployment connection budgets must include
worker processes in addition to API workers. It is not started by FastAPI lifespan.

Validated environment settings (seconds):

| Setting | Default | Valid range |
| --- | --- | --- |
| `INGESTION_POLL_SECONDS` | 2 | 0.1–60, finite |
| `INGESTION_LEASE_SECONDS` | 120 | 1–3600, finite |
| `INGESTION_HEARTBEAT_SECONDS` | 20 | >=0.1 and strictly less than lease/3 |

Only the current `pdf-ingestion-v2` profile is claimed automatically. Old v1 jobs
remain unchanged and require the explicit profile migration/re-enqueue workflow
from guide 08. Each invocation processes one job at a time. Multiple mistakenly
started instances still use SKIP LOCKED/token fencing, but distributed throughput
and fairness are not established here.

## Processing and lease authority

1. Claim due PENDING/RETRY_WAIT or expired RUNNING work in the existing short
   SKIP LOCKED transaction. Persist a fresh token, lease, incremented attempt count,
   and cleared staging receipt. No processing occurs unless commit is acknowledged.
2. Start a heartbeat thread with independent short database sessions. It locks the
   job, then conditionally renews only the same RUNNING token whose lease is still
   valid against the database clock. The final check occurs after lock acquisition;
   lock waiting cannot revive an expired claim. Replaced or expired tokens return
   False. Heartbeat/failure transactions use 1-second lock and 5-second statement
   timeouts. A renewal error is uncertain and ends local continuation authority.
3. If no manifest is bound, extract the stored PDF and bind the immutable attempt
   manifest. If one is bound, reuse it; subsequent staging verifies all its bytes,
   profile and identities. Never overwrite a prior attempt's artifact.
4. Embed and stage vectors, verifying exact manifest identities and reader-side
   visibility under guide 08's fixed settings. Stage guards still check ownership
   before external writes; the heartbeat is not a substitute for fencing.
5. Guarded publication revalidates and atomically sets the publication, active
   version and job SUCCEEDED. The worker does not call the older standalone
   `complete_ingestion_job` helper and never completes after extraction/staging alone.

Object storage, parsing, embedding and Qdrant calls run outside database
transactions. A heartbeat failure or stop request prevents the next stage. Existing
stage-level fences and attempt namespaces contain an already in-flight stale write.
If publication has committed, subsequent heartbeat/failure guards cannot undo it.

## Failures, retry bounds and uncertain outcomes

Each durable claim consumes one attempt, including a reclaimed crashed worker.
Default **four total attempts** means initial execution plus at most three retries.
The limit is persisted per job; it is not a mutable process-local counter. A failed
final attempt becomes FAILED; an expired final RUNNING attempt is marked FAILED
when polling visits it and is not executed again.

Ordinary retryable failures transition, under the current token and unexpired lease,
to RETRY_WAIT and clear the lease/receipt. Backoff is `min(300, 5 * 2^(attempt-1))`
seconds from database time (with default four attempts: waits of 5, 10, 20 seconds).
No jitter is needed for the intended single process. A crash waits for lease expiry
instead of a failure-handler backoff. Permanent extraction rejection/manifest
conflict, or publication rejection for deleted/superseded/ineligible ownership,
terminates early. Other failures are bounded retries. Codes are limited to
`processing_failed`, `processing_rejected`, and `attempts_exhausted`; PDF/query text,
object keys, credentials and exception messages are not persisted as diagnostics.

Database exceptions are treated conservatively: no immediate stage/transaction
replay and no attempt to mark a possibly committed publication failed. Heartbeats
stop; polling subsequently consults authoritative locked state. A committed
SUCCEEDED job is never claimed, a committed artifact binding is reused, and an
unfinished RUNNING job is only reclaimed after expiry with a new token. A lost
claim acknowledgement similarly performs no work. Failure-transition commit errors
also leave state for later authoritative selection. This is convergence through
state/fencing, not a claim that every network error's commit outcome is known.
No artifact or vector compensation/deletion is attempted. Terminal jobs and
unbound artifacts require operator investigation; no automatic counter reset or
manual-replay API is provided.

## Polling, shutdown and limits

Polling waits at least the configured interval after each iteration, including
empty claims and errors; the stop event interrupts the wait. SIGINT/SIGTERM stop
new claims. An in-flight stage drains while heartbeats continue; the next stage is
not started after a stop request. The heartbeat thread is stopped/joined before
resources close. If unfinished, the lease eventually expires for another process.
A signal racing with an already-started publication may still yield a successful
atomic publication; it must not be compensated.

Shutdown is cooperative, not forced cancellation. Parser/model calls and some
network failures may delay stage return or heartbeat-thread shutdown. There is no
hard process deadline or parser sandbox yet; an operator may need to terminate a
hung process, after which fencing/expiry protect replacement attempts. Resource
budgets, supervised termination, heartbeat history, attempt audit tables, richer
failure classification, metrics/alerts, fairness, publication-history retention,
cleanup/read-lease coordination and load tests remain deferred. A GIL-blocking
parser may also delay renewal; expired tokens cannot regain authority.

Worker logs contain fixed event names only and are best-effort. The API's existing
upload logs and HTTP contracts are unchanged.

## Verification

Focused worker/retry/fencing tests: **12 passed, 1 warning in 5.96s**. Coverage
includes real PDF extraction through publication with local MinIO/Qdrant and the
pinned model, bound-manifest reuse, safe renewal, expired/replaced tokens, durable
backoff/exhaustion, terminal invalid PDFs, unknown claim/publication commits (both
committed and uncommitted publication outcomes), and stop-before-stage behavior.

Full Level 4 opt-in suite: **495 passed, 0 failed, 0 skipped, 2 warnings in 29.69s**:

```bash
RUN_DISPOSABLE_UPLOAD_CLAIMS=1 RUN_REAL_MINIO_E2E=1 RUN_DISPOSABLE_UPLOAD_MIGRATION=1 RUN_REAL_QDRANT=1 \
PYTHONPATH=levels/level-4-production-rag .venv/bin/python -m pytest -q --tb=short levels/level-4-production-rag/tests
```

Warnings are the existing Starlette BlockingPortal deprecation and deliberately
short HMAC key in a negative JWT test. New tests use disposable databases, buckets
and Qdrant collections. The application database was not migrated, and no long-lived
worker was started. No commit or push was performed.
