# clip-embedder distributed workers

## Architecture

The existing EmbedImage/EmbedText gRPC API enqueues an idempotent job into a
persistent SQLite WAL volume. Repeated input/model/checkpoint resolves the same
job. A caller deadline does not cancel queued work; retrying the same input can
receive the stored result. Queue responses wait at most 120 seconds. Stash's
missing-vector backfill retries independently, so worker absence does not lose
indexing work. Interactive searches may time out when no worker is available;
they do not produce delayed Telegram messages.

Workers load the exact ViT-B/32 / laion2b_s34b_b79k space (512 dimensions) and
execute one inference at a time. CPU and CUDA images use the same model,
checkpoint and pinned torch version. Floating point results may differ slightly
between devices. Changing embedding space requires a coordinated reindex and
consumer update; worker reports with a different space cannot claim jobs or
suppress the fallback. Responses include the pretrained checkpoint identity.

SQLite is a single-coordinator design, not replicated HA. The queue-data volume
must be included in backups; use sqlite3 backup API or stop the coordinator while
copying the database/WAL together. Never run multiple coordinators on the same
volume or delete the volume on deployment. This queue does not make server
storage or Caddy fault tolerant.

## Worker lifecycle and security

Workers poll outbound gRPC/TLS via Caddy every five seconds. Readiness is reported
every 20 seconds, expires after 90 seconds, and is scoped to a token's worker ID.
Claimed tasks use random lease IDs, renew every 20 seconds, and become claimable
again after expiry. Completion validates owner/instance/lease and rejects stale
results. Failed attempts back off, with at most five attempts. Queued jobs have
no TTL; terminal results are retained for 30 days since last access.

Inference runs only on remote workers. The server Compose stack contains no
fallback worker; when every remote worker is offline, queued jobs wait. Models must be present before a worker reports ready.
The server stores SHA-256 token hashes in a protected credential registry;
workers mount their own raw tokens as read-only secrets. Never commit real .env,
tokens or registry files. WORKER_UID/WORKER_GID must match the owner of token
files so non-root workers can read mode-600 secrets.

Only WorkerService is public through Caddy. Consumer APIs/database/cache ports
are private. The shared workers hostname routes distinct protobuf services;
no SSH tunnels or public inbound ports on Mac/WSL are needed.

## Running

Workers and their updater use `restart: always` so existing containers start
when Docker (including Colima) starts, even after a manual stop. `make down`
removes the containers and disables this automatic startup until `make up`.

Copy the matching .env.server.example, .env.mac.example or .env.wsl.example to
.env and fill machine paths/endpoint. The same make up/down/logs/restart/ps
commands select the server or worker Compose stack. .env sets models, IDs,
profiles, resource limits, tokens and autodeploy. make config-check validates it.

Mac enables `COMPOSE_PROFILES=cpu`. WSL enables `cpu,gpu` and selects
`WORKER_GPU_RUNTIME=wsl-direct` in its example. Existing WSL installations can
set that selector and run `make config-check` before recreating the GPU service.
This mode maps `/dev/dxg` and mounts the WSL driver directories read-only. It
avoids the NVIDIA legacy hook's cgroup startup failure and preserves the
worker's resource limits, non-root user, model cache and release updater.
`WORKER_GPU_RUNTIME=nvidia` selects the default NVIDIA reservation.

A 2 GB MX550 also running Whisper has little spare VRAM;
keep concurrency one and disable the gpu profile if allocation fails. Model
weights download to the named model-cache volume on the first worker startup.

## CI and autodeploy

CI uses Make to check, build and publish immutable CPU (amd64/arm64) and CUDA (amd64)
images to public GHCR packages. Only after the server deployment succeeds is the
stable release marker promoted. The server consumes the already published amd64
coordinator artifact by immutable digest with `make deploy-image`; it does not rebuild
application code. `make server-image` resolves that artifact for the exact SHA. WORKER_AUTODEPLOY=1 enables the container updater:
it downloads the approved digest, drains a busy worker, starts the replacement,
waits for Docker health, and rolls back on startup failure. Offline devices catch
up after returning. Machine .env and token mounts are preserved. The updater has
Docker socket access and manages only explicitly labelled workers in its own
Compose project. Its bootstrap source is vendored from transcriber's approved
updater at cd4dcb2393fdc159f76cb98570f99b724edc2384, adapted for these images.

make install installs pinned tools/dependencies; make format applies formatting;
make check is read-only analysis. Models, inference, production queues and Telegram
are not used by ordinary checks. make versions shows tool/image pins. Version
sources are makefiles/versions.mk, go.mod or pyproject.toml/uv.lock. Standalone worker
health reflects readiness reports; docker logs includes structured lifecycle,
attempt outcome and duration without media, descriptions or bearer credentials.

GPU workers default to mixed FP16 weights to fit alongside Whisper on the MX550;
CPU uses FP32. GPU_PRECISION/CPU_PRECISION select the supported modes in .env.
Output normalization runs in FP32. The model/checkpoint/512-dimensional space is
identical; vectors are not guaranteed bitwise identical across precisions.

### Private coordinator route for a Docker Desktop GPU worker

If the worker cannot reach the public TLS endpoint and the coordinator is
reachable over Headscale, the GPU worker can use its own tailnet sidecar.
Set the following values in the worker checkout and run `make config-check`.
Use a single-use, expiring registration key owned by the deployment account
and place it in a mode-0600 file. Preserve the sidecar's state volume.

```dotenv
GPU_WORKER_TAILNET=1
GPU_WORKER_TAILNET_HOSTNAME=clip-gpu-wsl
HEADSCALE_LOGIN_SERVER=https://headscale.example.com
HEADSCALE_AUTHKEY_PATH=/absolute/private/path/to/headscale.key
GPU_WORKER_COORDINATOR_HOST=workers.example.com
GPU_WORKER_COORDINATOR_IP=100.64.0.5
```

Use the hostname from `WORKER_ENDPOINT` in `GPU_WORKER_COORDINATOR_HOST`.
The worker keeps its usual TLS endpoint and certificate verification. The
sidecar maps that hostname to the coordinator's tailnet address and uses a
dedicated network namespace. CPU workers continue to use the ordinary network.

## Monitoring

The private Prometheus endpoint binds only its prometheus-net alias, with no
published host port or Caddy route. Scrape failures return HTTP 503; stale values
are never emitted as a successful scrape. The coordinator snapshots queue state
and the latest compatible readiness reports, with explicit zero series for all
credential-registry worker IDs. Metrics contain no media, text, task IDs, token
values or instance UUID labels. Readiness has the same 90-second TTL as claiming.

Completion, failure, retry and lease-expiration counters are stored transactionally
with queue state and survive process restarts and terminal-job cleanup. Their
history starts at this rollout; old results are not retroactively counted.
P50/P95 duration gauges use successful jobs completed in the last 24 hours,
measured from coordinator lease acquisition and enqueue time respectively.
They include transport/model-loading time and are not device benchmarks.
Legacy results without recorded timestamps do not contribute to durations.

Startup runs the additive monitoring migration under the existing database lock;
source items and queue payload/results are preserved. This is an explicit
continuation of this project's startup-migration policy. Backups must include
queue metadata and counters as well as stored results.

`make monitoring-install` installs only this project's files into
MONITORING_DATA_DIR (default ~/.monitoring). Server `make up` calls it automatically;
worker stacks never change shared monitoring files. The existing Prometheus
file discovery and Grafana file provisioning pick up changes without restarts.

The shared dashboard is owned by Stash at /d/compute-workers and uses this
service's compute_* metrics with service="clip-embedder". The SQLite migration
ledger is separate from queue schema initialization and applied under one
writer transaction; the metrics reader uses a read-only WAL snapshot.

## Repository layout and local operation

The root contains one Makefile. Version pins live in `makefiles/versions.mk`.
Compose configurations live in `compose/`:

- `server.yml`: coordinator and persistent storage, without an inference worker.
- `workers.yml`: device workers and their model cache/runtime.
- `workers.wsl-gpu.yml`: direct WSL GPU device and driver mounts.
- `workers.gpu-tailnet.yml`: optional private coordinator route for the GPU worker.
- `workers.autodeploy.yml`: optional approved-release updater.

Use Make commands from the checkout root; Compose uses an explicit project
directory so relative paths, project names and named volumes survive this move.
Copy the appropriate machine example to `.env`; keep existing secrets and volumes
when updating an existing machine. `make config-check-examples` validates all
examples without reading production secrets. `make config-check` validates the
selected role, profiles, TLS transport, worker identities and secret mounts.
Remote workers use TLS and individual credentials. The server fallback's
plaintext transport is restricted to its private Compose service endpoint.

`make run` starts the coordinator in the foreground using exported configuration;
Ctrl-C stops it. The coordinator requires the database/storage configuration and
credential registry described in the server example. Prefer `make up` to run the
complete stack; `make down` stops it without deleting named volumes. Model downloads
and inference are excluded from ordinary checks.

The former monolithic `src/server.py` and unused base Compose file were removed.
`make run` starts the durable coordinator; inference runs only in workers.
`make test` checks scoped credentials and durable queue behavior with isolated
SQLite files and synthetic results; it never loads a model.

Successful CI deployment records its immutable image in ignored
`.server-release.env`; subsequent Make commands retain it. The previous value is
kept in `.server-release.previous.env`. For a manual rollback, first select the
compatible Git revision, then pass its saved digest as `SERVER_IMAGE` to
`make deploy-image`; database migrations/data are not rolled back automatically.
Keep the pre-migration container images until the first successful rollout.

CI actions use the Node.js 24 runtime. This concerns the actions themselves,
not the application's Go/Python runtime. GitHub-hosted runners supply it;
self-hosted runners must meet the selected actions' minimum runner version.

## Container names

Compose uses explicit service names without replica numbers. Set
`CONTAINER_NAME_PREFIX` (for example `dev-`) for an additional local or CI stack
on the same Docker host. Keep Compose project/service labels and volume names
unchanged; clients address services or explicit network aliases.

## Migration from server

See [MIGRATION.md](MIGRATION.md) for the placement, data verification and rollback.

## Queue contention and log recovery

Migration 002 adds range indexes for terminal-job cleanup during worker reports
and the 24-hour duration query. The latter can read timing fields without loading
cached vectors. Startup builds the indexes once on the existing SQLite volume.
The retention policy and job data are unchanged. Older coordinator versions can
use the same database with both indexes present.

Status polling uses a read-only SQLite connection in WAL mode and does not take
`BEGIN IMMEDIATE`. Queue mutations retain their existing writer transaction and
FULL synchronous policy. A busy/locked database returns retryable gRPC
UNAVAILABLE, with the operation and numeric SQLite code in a warning. Other
SQLite failures return INTERNAL and remain errors, without disclosing database
paths or request payloads. Existing workers back off on RPC failures; consumers
can retry the same input without creating a second logical job. No queue or
model fallback on Russia is enabled by this change.

Metrics clients disconnecting during a scrape generate a debug event instead
of socketserver's multiline stderr traceback. Snapshot failures still return
503; unexpected handler failures produce an error with the exception type.
`make check` verifies read-side progress during a held writer transaction,
committed-state visibility, read-only enforcement, retryable/nonretryable RPC
mapping and disconnected HTTP responses with synthetic data only. These tests
do not prove that every possible runtime writer contention has disappeared.

## Настройки наблюдаемости

`monitoring/observability.json` описывает только компоненты и ресурсы этого
проекта: правила разбора логов, targets метрик и дашборды. Стандартные JSON/logfmt
логи и метрики контейнеров собираются общими средствами; пустой список ресурсов
не отключает общий сбор.

`make observability-check` проверяет пакет без сети, Docker и соседних checkout
(Python 3.9+). `make observability-export` создаёт `.observability/package.tar`;
CI публикует его как artifact. Экспорт содержит явно перечисленные файлы,
ревизию и SHA-256. Незакоммиченные ресурсы помечаются `source_state=worktree`.
Приватные `.env`, credentials и карта инфраструктуры в экспорт не входят.

В ресурсах задаётся логическое размещение `local` (сбор метрик рядом с сервисом)
или `central` (центральные провайдеры). Физическое размещение и набор других
пакетов задаются закрытой конфигурацией доставки. Сборщик строит итоговый файл
из закреплённых экспортов; обычная сборка этого проекта не зависит от них.
Копия Python-инструмента закреплена SHA-256 в `monitoring/tool.lock.json`.

## Coordinator health and rollout

Docker checks the local gRPC health of `embed.EmbedderService` with the native
probe pinned in `makefiles/versions.mk`. It runs every 60 seconds (every 5 seconds
during the first 30 seconds of startup), with 10 seconds for the entire check.
This avoids repeatedly importing Python and gRPC on a small host. Three
consecutive failures can delay detection to about 3.5 minutes.
Worker availability remains a separate metric. The probe never submits a job.

For a coordinator-only change, include `[coordinator-only]` in the push's head
commit message to skip publishing and promoting unchanged worker images.
When rolling back to an older image without the probe binary, use the matching
Compose revision and previous digest together. Preserve the queue volume.

## Coordinator artifact

The server role uses the `coordinator` Docker target and its own immutable
artifact. It exports only the gRPC/Protobuf dependency closure from the existing
`uv.lock`; the worker dependencies and lock remain unchanged. The coordinator
image contains no Torch, OpenCLIP, NumPy or Pillow and cannot execute inference.
CI builds it once, verifies imports in a read-only container with network
disabled, and publishes that tested artifact. Worker publishing and approval
remain separate. The dedicated `coordinator-sha-*` tag shares the existing
image repository so deployed read access stays valid. Previous worker-CPU
coordinator digests remain accepted for explicit rollback; normal deployment resolves the dedicated coordinator digest.
