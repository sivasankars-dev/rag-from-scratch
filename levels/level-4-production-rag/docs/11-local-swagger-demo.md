# Day 11 — disposable local Swagger identity

No signup/login/token endpoints are added. Email remains unique metadata; JWT
`sub` identifies the user UUID. Production authentication is unchanged.

From the repository root, run:

```bash
PYTHONPATH=levels/level-4-production-rag .venv/bin/python levels/level-4-production-rag/scripts/local_swagger_demo.py setup
```

Setup checks the configured database URL for a loopback host, exact `rag_level4`
name and absence of query overrides. On the same transaction connection, it checks
`SELECT current_database()` before entering the write scope. It inserts fresh
ACTIVE user/tenant/membership records in one transaction, with unique UUIDs and
synthetic email. MinIO and Qdrant endpoints must also be loopback. No migrations,
storage provisioning or worker startup is performed.

Setup prints the tenant ID, a 15-minute RS256 bearer token, and exact `serve` and
`cleanup` commands. Treat terminal output as a credential: do not share it or save
it in logs. Paste only the token into Swagger Authorize. First verify
`GET /debug/auth/me` and `GET /debug/auth/tenants/{tenant_id}/me`.

The RSA private key is retained only in the temporary directory outside the repo.
Both key files and state are owner-only (0600), in an owner-only directory (0700).
The private key is never printed or logged; tokens appear only in explicit setup
or reauthorize/adopt output.
The temporary directory outside the repository is mode 0700; public key and state
files are mode 0600. No `.env` is edited. The serve command checks local targets,
uses the matching public key and configured issuer/audience captured at setup,
and binds only `127.0.0.1:8000`. Stop any existing API using that port first. Live
OpenAI generation is disabled in this demo server to prevent accidental charges.
The helper therefore supports auth/upload/retrieval checks, but does not enable
paid Q&A. After expiry, run the printed `reauthorize` command for the SAME state file.
It issues a fresh 15-minute token for the same user/tenant without database writes
or re-uploading. In Swagger, Logout and paste the new token. Do not rerun setup.

## Cleanup boundary

Stop the demo API and any ingestion worker before cleanup, clear Swagger
Authorization and your clipboard, then run the printed cleanup command. Retain
`state.json` until cleanup succeeds, including after an ambiguous setup failure.
Do not blindly repeat setup after an uncertain database commit.

State pins the database driver, host, port, database and username using a digest
without storing a password. Serve, renewal and cleanup reject a different target
before accessing identity rows or deleting files. Cleanup also rechecks the DB
host and actual database name, locks the exact identity
rows, checks their demo markers and synthetic email, and refuses unexpected
memberships. If any document or upload operation exists for this tenant, cleanup
rolls back without deleting anything. Otherwise it deletes only the exact demo
membership, tenant and user, then removes the exact private-key/public-key/state files.
Foreign-key restrictions remain enabled; no CASCADE or broad deletion is used.

Documents reference memberships; upload operations also reference memberships,
and versions, attempts, ingestion jobs and publications create further dependency
chains. Uploaded objects, durable manifests, stale-attempt orphans and Qdrant
staging points require a separately reviewed inventory by exact tenant/document/
version/job/attempt/object identifiers. This helper never deletes MinIO objects,
Qdrant points or collections, or dependent upload rows. It does **not** provide
full cleanup after uploads. Keep the state for that review; do not drop a bucket,
collection, schema or database to clean up the demo. Changing configuration to a
different local database instance is not supported during a demo lifecycle.

The helper has not been executed against `rag_level4` during implementation.
Guard tests use fakes and make no database writes.


## Key matching and existing demos

`serve` and `reauthorize` both require owner-only state/key permissions, verify the
private/public RSA pair, and compare the public-key digest pinned in state. They
use the same stored issuer/audience. Renewal also checks the original user, tenant
and membership remain ACTIVE and match the demo markers. Keep using the printed
serve command: a separately launched uvicorn process may load a different key.
Renewal verifies that command's key configuration, not the memory of an arbitrary
already-running process. Stop/restart with the matching command if necessary.

Normal serve/renewal/cleanup refuse legacy unbound states. Use the explicit
`adopt` command below to rotate keys while preserving the existing identity.
Discarded old keys cannot be recovered; do not manually invent a binding.

The binding detects endpoint/configuration changes, including port and username.
It cannot distinguish a database cluster replaced at the exact same endpoint.
Protect the local state directory from modification and retain it for the lifecycle.
Temporary-directory deletion by the OS also loses the signing key; state/key backup
or recovery of already-bound state with missing keys is outside this helper's scope. Cleanup removes the exact private key
only after successful identity deletion. A refused cleanup retains all key files.

## Upload → worker → publication → retrieval

1. Ensure the local PostgreSQL `rag_level4` schema already has the migrations from
   [Guide 09](09-ingestion-worker-and-retries.md), MinIO has its configured bucket,
   and Compose's `indexing` profile runs Qdrant. This helper provisions none of these.
2. Configure `INGESTION_MODEL_PATH` to the pinned local MiniLM snapshot described
   in Guides 08/09, available to both the API and worker. A missing model path makes
   retrieval unavailable. Keep database, bucket and Qdrant configuration consistent.
3. Run setup, then its printed serve command. Authorize Swagger and check both auth
   debug endpoints. POST a small synthetic PDF to
   `/tenants/{tenant_id}/documents/upload`; retain returned document/version IDs.
   Upload success and source READY mean storage completed, not searchable publication.
4. Start the separate worker from the repo root, following Guide 09:

   ```bash
   PYTHONPATH=levels/level-4-production-rag .venv/bin/python levels/level-4-production-rag/scripts/run_ingestion_worker.py
   ```

   The worker handles queued jobs across the configured database, not only this
   demo. Do not start it if processing other local pending jobs is unwanted. It
   extracts, writes the manifest, embeds, stages, verifies and publishes the version.
5. Call `POST /tenants/{tenant_id}/documents/{document_id}/retrieve` with
   `{"query":"a fact in your synthetic PDF","limit":5}`. A 409 `document_not_ready`
   means there is no eligible publication; 503 may indicate configuration/services.
   A 200 with matching document/version chunks confirms usable published retrieval.
   For a stalled job, use read-only inspection by the exact document/version IDs:
   job SUCCEEDED plus matching active-version/publication records establish completion.
   Follow Guide 09 for retry/terminal failure semantics; do not reset jobs blindly.
6. If the JWT expires at any point, reauthorize using the original state file and
   continue with the same IDs. Stop worker/API before cleanup. Cleanup after uploads
   still deliberately refuses: renewal does not delete or bypass artifact safety.

Focused verification: **21 passed, 1 warning in 1.06s** (helper and JWT verifier).
Tests use temporary keys, captured tokens and fake sessions; no application data
was changed. Full opt-in/service integration tests were not run for this change.


## Adopt an existing legacy demo

Stop the old demo API first. From the repository root, using the original
owner-only legacy state file outside the repository:

```bash
PYTHONPATH=levels/level-4-production-rag .venv/bin/python levels/level-4-production-rag/scripts/local_swagger_demo.py adopt /absolute/path/to/legacy/state.json
```

Adoption verifies a loopback `rag_level4` configuration and checks the connected
`current_database()` before querying the exact existing user/tenant/membership.
All must exist and be ACTIVE, and the demo names/email must match. Missing or
inactive rows, wrong targets, invalid permissions and already-bound states are
refused before creating keys. No application rows are inserted, updated or deleted;
uploaded documents and their ownership remain unchanged. Because legacy state
never recorded a database target, it cannot prove the original server identity:
it establishes the binding to the currently verified local endpoint and matching
identity records. Verify your intended local instance before invoking adoption.

After verification, adoption writes a NEW owner-only temporary directory with a
fresh RSA key pair and bound state. It leaves the old state/public key untouched,
including on failure. This avoids partially overwriting the legacy key pair.
Retain the reported adoption directory if interrupted; never automatically rerun
an interrupted command without checking whether a complete new state exists.

Use the NEW printed `serve` command, then replace Swagger's token with the fresh
one-time adoption output. The old server must be restarted: its loaded public key
does not change automatically. New serve and reauthorization verify the new pinned
public/private key pair. Use only the new state for future renewal and cleanup;
archive the old state privately. Adoption does not delete legacy local files.
Cleanup after uploads still refuses and requires exact artifact review.

Adoption tests cover matching JWT/key identity, preserved legacy files, wrong
configured/connected targets, missing records and inactive identity refusal.
Focused helper/JWT tests: **26 passed, 1 warning in 1.53s**. These use fake database
sessions and temporary keys with captured token output; adoption was not run on
application data. No live OpenAI calls or full opt-in suite were run.


## Manual verification — user-reported, 2026-12-10

The local Swagger check returned **HTTP 200** from `/debug/auth/me`, and
retrieval found the expected Orchid “teal” evidence. This records the successful
manual authentication and retrieval check; it was not rerun during this documentation
review and does not establish answer generation or artifact cleanup behavior.
