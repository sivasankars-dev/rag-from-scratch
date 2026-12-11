# Day 13 — separate local API and worker services

`compose.app.yaml` is an opt-in overlay on `compose.yaml`. Both services use the
same `rag-level4-app:day13` image. API runs one Uvicorn process; worker runs
`scripts/run_ingestion_worker.py`, claiming one job at a time. No scheduler,
auto-migration, auth endpoint or deletion capability is introduced. Day 12 apply
remains disabled.

## Image and configuration

The Dockerfile pins Python 3.12.12 and uv 0.9.17 image digests and installs the
existing root `uv.lock` with `uv sync --frozen --no-dev --no-install-project`.
This pins build inputs; it does not claim bit-identical output across platforms.
The shared repository dependency set includes other levels and can produce a
large image (including platform-dependent Torch dependencies). A smaller dedicated
Level 4 lock is deferred. No dependency versions or ingestion profile are changed.

The Dockerfile-specific ignore file is an allowlist: only dependency metadata,
Level 4 Python source and Alembic configuration enter the build context. `.env`,
PEM/key files, data and caches are excluded. Models/keys are never image layers.
The runtime uses non-root UID/GID 10001, a read-only filesystem and writable `/tmp`.
No API key is passed; `ANSWER_PROVIDER=disabled` is fixed in the overlay.

Inside containers, PostgreSQL is `postgres:5432`, MinIO is `minio:9000`, and Qdrant
is `qdrant:6333`. Do not pass the host's localhost database URL. The overlay uses
the existing Compose local database credentials; if those credentials were changed
in the stored database, update both infrastructure and application configuration
consistently before use. They are development defaults, not production secrets.
MinIO credentials/bucket and JWT issuer/audience are explicitly interpolated;
no entire environment file is injected into the containers. Avoid printing rendered
Compose configuration with real credentials; use `config --quiet`.

The original PostgreSQL and MinIO external volume definitions are unchanged.
Qdrant uses the original named volume and pinned service image. The application
profile also enables Qdrant. Do not use `down -v`, remove volumes or run cleanup.

## Prerequisites

- Docker Engine and Compose v2 with profile/long bind-mount support.
- Existing local database/MinIO volumes and intended schema/bucket. Starting a
  worker will process any eligible jobs in that database, including existing demos;
  do not start it until that is intended.
- A complete local MiniLM snapshot matching Guide 08's pinned revision/hashes.
  Export `MODEL_DIRECTORY` as an absolute path to a **self-contained directory**.
  Hugging Face snapshot symlinks pointing outside the mount will not work: prepare
  a separate dereferenced copy outside the repo. Files/directories must be readable
  and traversable by container UID 10001. Both services mount it read-only at
  `/models/minilm`, and run with offline model loading.
- Export `JWT_PUBLIC_KEY_FILE` as an absolute path to an RSA **public** PEM that
  matches the signing key for your local token. Mount only the public file, never
  its directory or private key. It must be readable by UID 10001. For a Day 11
  owner-only key directory, make a separate readable copy of the public PEM rather
  than loosening the protected private-key/state permissions. Use matching issuer
  and audience and reauthorize the same demo as needed. Restart the API after any
  key rotation; a mounted file alone does not refresh the loaded verifier.

## Explicit setup and startup

Run from the repository root. Set the two non-secret mount path variables above.
The existing Level 4 `.env` supplies Compose interpolation, not build secrets.
This shell function avoids repeating the file selection:

```bash
level4_compose() {
  docker compose --env-file levels/level-4-production-rag/.env \
    -f levels/level-4-production-rag/compose.yaml \
    -f levels/level-4-production-rag/compose.app.yaml --profile application "$@"
}
level4_compose config --quiet
level4_compose build api
```

Start the backing services only when ready to use the configured existing volumes:

```bash
level4_compose up -d postgres minio qdrant
```

Provision the configured MinIO bucket separately if needed, following Guide 07/08.
Neither API startup nor worker startup runs migrations. Review the target and
backup requirements, then explicitly apply the schema (a write operation):

```bash
level4_compose run --rm --no-deps api python -m alembic upgrade head
```

This uses the container database address and image's Alembic files. Expected
current head is `a51c3e92d047`. Then start the processes:

```bash
level4_compose up -d api worker
level4_compose ps
curl --fail http://127.0.0.1:8000/health
curl --fail http://127.0.0.1:8000/ready
```

Stop any host API already using port 8000 first. Swagger is at
`http://127.0.0.1:8000/docs`. The container listens internally on 0.0.0.0, but the
host port is published **only on 127.0.0.1**. Use the matching RS256 token and
existing active tenant membership. Follow Guide 11 for upload and retrieval.
Answer generation remains disabled; do not expect paid answers from this setup.

## Health, shutdown and limits

PostgreSQL health gates initial process startup. MinIO/Qdrant dependencies require
only container start, not application readiness. Startup can fail if services are
not ready; inspect logs and start the failed service again after resolving the
cause. No automatic restart loop is configured. The worker provisions/validates
its Qdrant collection on startup, as described in [Guide 09](09-ingestion-worker-and-retries.md).

API `/ready` checks initialized embedding state, not continuous DB/MinIO/Qdrant
health. The worker has no HTTP health endpoint: inspect its process/logs and exact
job/publication state. A running process alone does not prove ingestion success.
Do not add a fabricated worker healthcheck that equates idle time with failure.

Each process has a separate DB pool: defaults allow `2 × (5 + 1) = 12` total
connections for one API and one worker, excluding migration/admin clients. API
admission remains four concurrent uploads per API process. Model memory is also
per-process; the API may load separate debug and retrieval encoder instances.

```bash
level4_compose stop api worker
```

`init: true` forwards signals; the worker handles SIGTERM cooperatively. Both
services get a 60-second grace period. Work exceeding it can be killed; existing
lease fencing/recovery handles interruption, not guaranteed job completion at
shutdown. Stop leaves backing services and all volumes intact. Starting/restarting
workers can consume further bounded attempts on interrupted jobs.

## Validation performed

Configuration tests render base+overlay using synthetic environment values and
`--env-file /dev/null`; no daemon/service starts or application data writes are
needed. They check shared image/separate commands, internal service addresses,
loopback exposure, disabled generation, read-only mounts and preserved backing
service/volume definitions. Registry inspection resolved the two pinned image
digests without starting containers.

Latest local validation built the ARM64 application image successfully and ran
the API and worker against disposable PostgreSQL, MinIO and Qdrant services:

- API `/health` and `/ready` both returned **HTTP 200**.
- The worker connected to PostgreSQL and initialized its isolated Qdrant collection.
- Service-name networking and MinIO connectivity passed. Model/public-key mounts
  were read-only; attempted writes were rejected with `EROFS`.
- Migrations were run manually against the disposable database; startup did not
  run them. Paid generation remained disabled, with no OpenAI key injected.
- On SIGTERM, the idle worker exited **0**. The API logged completed graceful
  application shutdown and exited **143**, consistent with Uvicorn re-raising
  SIGTERM after shutdown. Neither process was OOM-killed.

Validation used a temporary Compose configuration with **all backing volumes
replaced by tmpfs**, a separate network, an ephemeral loopback API port, and
temporary model/public-key copies. Its containers and network were removed
afterward. Existing application volumes and demo data were untouched. Future
validation must likewise replace the external volumes: a different project name
alone does not isolate the existing explicitly named external volumes.

Focused render/build-contract checks: **4 passed in 0.71s**. `git diff --check`
passed. Compose CLI used: v2.34.0; checks used synthetic configuration values.
The full suite, full ingestion flow and shutdown during an active job were
**not verified** in this validation. Other image architectures and production
readiness are not established by these local startup and idle-shutdown checks.
