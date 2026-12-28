# Knowledge publication Kafka pilot

This opt-in development mode forwards `knowledge.document.published.v1` from PostgreSQL to `dev.knowledge.document.published`. It runs on the host with a loopback PostgreSQL application connection and a trusted loopback Kafka listener. The current upload, ingestion, Publish API and search paths keep their existing database contracts.

## Run locally

From the repository root, install the worker's Kafka extra and start the Kafka profile:

```powershell
uv sync --locked --package jobs-worker --extra kafka-pilot
docker compose --env-file .env -f infra/compose/docker-compose.dev.yml --profile kafka up -d kafka
docker compose --env-file .env -f infra/compose/docker-compose.dev.yml --profile kafka exec kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server kafka:29092 --create --if-not-exists --topic dev.knowledge.document.published --partitions 1 --replication-factor 1 --config cleanup.policy=delete --config retention.ms=86400000
```

In the worker shell, set `DATABASE_URL` to the local application role's PostgreSQL URL with host `127.0.0.1` and no query options. Set `WORKER_TENANT_ID` and `WORKER_WORKSPACE_ID` to the UUIDs of a dedicated test workspace. Then run:

```powershell
$env:KNOWLEDGE_KAFKA_PILOT_ENABLED='true'
$env:KAFKA_BOOTSTRAP_SERVERS='127.0.0.1:9092'
.venv/Scripts/python.exe -m jobs_worker.main --mode knowledge-kafka
```

The command reads process environment and does not load `.env`. Leave application `EVENT_BUS_TYPE=postgres_outbox`. Add `--once` to try up to one due event. The first run can pick up existing pending publication events in the configured workspace. Use an isolated workspace with synthetic documents during the pilot.

Stop the relay or unset its opt-in flag to roll it back. Pending rows stay in PostgreSQL. In-flight rows can be reclaimed after their lease expires. Do not reset delivered rows simply to replay Kafka messages.

## Delivery contract

- The Publish transaction inserts the outbox row. The relay reads only `knowledge.document.published.v1` for the selected workspace and releases its SQL transaction before sending.
- Kafka key is `tenant_id:workspace_id`, and the `idempotency-key` header is the unchanged outbox event UUID. The CloudEvents JSON value validates against [`knowledge-publication-cloud-event.v1.schema.json`](../../contracts/jsonschema/knowledge-publication-cloud-event.v1.schema.json). Scope IDs are inside `data`. The relay serializes only the typed publication metadata and drops incoming outbox headers.
- Kafka ACK is required before `delivered`. An unconfirmed send goes back to `pending` with backoff capped at 64 seconds. A malformed row goes to `dead` in PostgreSQL for inspection. The 30-second lease uses `available_at` and the attempt counter fences late updates. A failure between Kafka ACK and SQL delivery can lead to a repeated event with the same UUID.
- A consumer should commit its durable work or receipt before committing the Kafka offset. The integration probe uses the `integration.inbox_receipts` uniqueness constraint. The pilot makes no claim of end-to-end exactly-once delivery or revision ordering across retries.
- This profile uses plaintext on a trusted development machine. Production rollout requires authenticated transport, topic ACL, broker durability and monitoring review. This pilot adds no migration, external webhook or production consumer.

## Tests

```powershell
.venv/Scripts/python.exe -m pytest apps/jobs-worker/tests/knowledge/indexing/test_publication_relay.py -q
.venv/Scripts/python.exe -m pytest tests/integration/knowledge/indexing/test_publication_events.py -q
```

The integration case uses separate PostgreSQL and Kafka containers to exercise rollback, scoping, invalid records, temporary broker outage and replay after ACK before SQL completion. With the existing E5 snapshot and Knowledge fixture assets provisioned, run the complete HTTP Publish-to-Kafka test:

```powershell
.venv/Scripts/python.exe -m pytest tests/integration/knowledge/indexing/test_index_publication.py -k kafka_publication -q
```
