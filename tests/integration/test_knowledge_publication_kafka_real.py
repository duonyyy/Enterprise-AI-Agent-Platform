"""Real PostgreSQL/Kafka pilot transport and idempotent probe consumer."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from agent_contracts.knowledge_indexing import DocumentPublishedEvent
from agent_contracts.knowledge_publication_event import KnowledgePublicationCloudEvent
from jobs_worker.knowledge.publication_relay import (
    EVENT_TYPE,
    TOPIC,
    LocalKafkaPublicationTransport,
    PublicationRelay,
)
from platform_common.event_bus import PostgresOutboxEventBus
from run_migrations import run_migrations
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from test_postgres_fixture import LABEL, docker, verify_owned

from tests.integration.test_model_budget_ledger_real_postgres import _async_url

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def publication_kafka_broker():
    from confluent_kafka.admin import AdminClient, NewTopic

    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    bootstrap = f"127.0.0.1:{port}"
    run_id = uuid4().hex
    work = ROOT / "artifacts/evidence/step01-fixtures" / run_id
    work.mkdir(parents=True)
    name = "knowledge-kafka-fixture-" + run_id
    marker = {"run_id": run_id, "container_name": name, "port": port}
    (work / "OWNERSHIP.json").write_text(json.dumps(marker), encoding="utf-8")
    broker = docker(
        "create",
        "--name",
        name,
        "--label",
        f"{LABEL}={run_id}",
        "--publish",
        f"{bootstrap}:9092",
        "--env",
        "KAFKA_NODE_ID=1",
        "--env",
        "KAFKA_PROCESS_ROLES=broker,controller",
        "--env",
        "KAFKA_LISTENERS=PLAINTEXT://:9092,CONTROLLER://:9093",
        "--env",
        f"KAFKA_ADVERTISED_LISTENERS=PLAINTEXT://{bootstrap}",
        "--env",
        "KAFKA_CONTROLLER_LISTENER_NAMES=CONTROLLER",
        "--env",
        "KAFKA_LISTENER_SECURITY_PROTOCOL_MAP=CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT",
        "--env",
        "KAFKA_CONTROLLER_QUORUM_VOTERS=1@localhost:9093",
        "--env",
        "KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR=1",
        "--env",
        "KAFKA_GROUP_INITIAL_REBALANCE_DELAY_MS=0",
        "--env",
        "KAFKA_AUTO_CREATE_TOPICS_ENABLE=false",
        "apache/kafka:3.7.0",
    )
    owned = {**marker, "container_id": broker}
    try:
        verify_owned(owned)
        docker("start", broker)
        admin = AdminClient({"bootstrap.servers": bootstrap, "log_level": 0})
        deadline = time.monotonic() + 45
        from confluent_kafka import KafkaException

        while True:
            try:
                admin.list_topics(timeout=2)
                break
            except KafkaException:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
        admin.create_topics(
            [
                NewTopic(
                    TOPIC,
                    num_partitions=1,
                    replication_factor=1,
                    config={"cleanup.policy": "delete", "retention.ms": "86400000"},
                )
            ]
        )[TOPIC].result(15)
        yield owned, bootstrap
    finally:
        verify_owned(owned)
        docker("rm", "--force", "--volumes", broker)
        (work / "CLEANUP.txt").write_text(
            "PASS: removed owned Kafka fixture and anonymous volumes\n"
        )


def read_events(bootstrap, count):
    from confluent_kafka import Consumer

    consumer = Consumer(
        {
            "bootstrap.servers": bootstrap,
            "group.id": str(uuid4()),
            "enable.auto.commit": False,
            "auto.offset.reset": "earliest",
            "log_level": 0,
        }
    )
    consumer.subscribe([TOPIC])
    try:
        deadline = time.monotonic() + 30
        for _ in range(count):
            while True:
                assert time.monotonic() < deadline, "Expected Kafka records did not arrive"
                message = consumer.poll(0.5)
                if message is not None:
                    assert message.error() is None, message.error()
                    break
            event = KnowledgePublicationCloudEvent.model_validate_json(message.value())
            assert message.key().decode() == f"{event.data.tenant_id}:{event.data.workspace_id}"
            headers = dict(message.headers())
            assert headers["idempotency-key"] == str(event.id).encode()
            assert headers["content-type"] == b"application/cloudevents+json"
            yield consumer, message, event
    finally:
        consumer.close()


def wait_for_ack(relay, db, event_id):
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        relay.run_once()
        if state(db, event_id)[0] == "delivered":
            return
        time.sleep(0.2)
    raise AssertionError(f"Publication relay did not recover, state={state(db, event_id)}")


def state(db, event_id):
    with psycopg.connect(db["owner_url"]) as conn:
        return conn.execute(
            "SELECT state,attempt FROM integration.outbox_events WHERE id=%s", (event_id,)
        ).fetchone()


def verify_published_wire_event(env, bootstrap, published):
    db = env["db"]
    with psycopg.connect(db["owner_url"]) as conn:
        publication = conn.execute(
            """SELECT id,state FROM integration.outbox_events WHERE event_type=%s
            AND tenant_id=%s AND workspace_id=%s AND aggregate_id=%s""",
            (EVENT_TYPE, env["t"], env["w"], published["document_id"]),
        ).fetchone()
    assert publication is not None and publication[1] == "pending"
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "jobs_worker.main", "--mode", "knowledge-kafka", "--once"],
        env={
            **os.environ,
            "KNOWLEDGE_KAFKA_PILOT_ENABLED": "true",
            "WORKER_TENANT_ID": str(env["t"]),
            "WORKER_WORKSPACE_ID": str(env["w"]),
            "KAFKA_BOOTSTRAP_SERVERS": bootstrap,
            "DATABASE_URL": _async_url(db["app_url"]).replace("+asyncpg", "+psycopg"),
        },
        timeout=25,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert state(db, publication[0]) == ("delivered", 1)
    with psycopg.connect(db["owner_url"]) as conn:
        untouched = conn.execute(
            "SELECT event_type,state,attempt FROM integration.outbox_events WHERE event_type<>%s",
            (EVENT_TYPE,),
        ).fetchall()
    assert {row[0] for row in untouched} >= {
        "knowledge.upload.accepted.v1",
        "knowledge.index.ready.v1",
    }
    assert all(row[1:] == ("pending", 0) for row in untouched)
    for _, _, event in read_events(bootstrap, 1):
        assert event.id == publication[0]
        assert (
            event.data.model_dump(mode="json", exclude={"tenant_id", "workspace_id"}) == published
        )


def test_rollback_outage_scope_expired_lease_and_receipt(
    isolated_database, publication_kafka_broker
):
    db = isolated_database
    broker, bootstrap = publication_kafka_broker
    run_migrations(db["owner_url"], ROOT / "database/migrations")
    tenant, workspace, other = uuid4(), uuid4(), uuid4()
    with psycopg.connect(db["owner_url"]) as conn:
        conn.execute(
            "INSERT INTO iam.tenants(id,slug,name) VALUES(%s,%s,'Pilot')",
            (tenant, "pilot-" + tenant.hex[:8]),
        )
        for w in (workspace, other):
            conn.execute(
                "INSERT INTO iam.workspaces(tenant_id,id,slug,name) VALUES(%s,%s,%s,'Pilot')",
                (tenant, w, "pilot-" + w.hex[:8]),
            )

    async def stage():
        engine = create_async_engine(_async_url(db["app_url"]), poolclass=NullPool)
        factory = async_sessionmaker(engine)
        bus = PostgresOutboxEventBus(factory)

        async def add(w, event_type=EVENT_TYPE, *, rollback=False, malformed=False):
            doc = uuid4()
            event = DocumentPublishedEvent(
                tenant_id=tenant,
                workspace_id=w,
                document_id=doc,
                document_version_id=uuid4(),
                revision=3,
            )
            async with factory() as s:
                event_id = await bus.publish_in_transaction(
                    s,
                    "knowledge.document.published",
                    f"{tenant}:{w}",
                    {
                        **event.model_dump(mode="json"),
                        **({"raw_text": "synthetic sentinel"} if malformed else {}),
                    },
                    aggregate_type="knowledge.document",
                    aggregate_id=doc,
                    event_type=event_type,
                    set_rls=True,
                )
                if rollback:
                    await s.rollback()
                else:
                    await s.commit()
                return event_id

        try:
            return (
                await add(workspace, rollback=True),
                await add(other),
                await add(workspace, "workspace.invitation.delivery_requested.v1"),
                await add(workspace, malformed=True),
                await add(workspace),
            )
        finally:
            await engine.dispose()

    rolled_back, cross_scope, invitation, malformed, publication = asyncio.run(stage())
    assert state(db, rolled_back) is None
    engine = create_engine(
        _async_url(db["app_url"]).replace("+asyncpg", "+psycopg"), poolclass=NullPool
    )
    relay = PublicationRelay(engine, tenant, workspace, LocalKafkaPublicationTransport(bootstrap))
    try:
        verify_owned(broker)
        docker("pause", broker["container_id"])
        try:
            assert relay.run_once() and relay.run_once()
            assert state(db, malformed) == ("dead", 1)
            assert state(db, publication) == ("pending", 1)
        finally:
            verify_owned(broker)
            docker("unpause", broker["container_id"])
        assert state(db, cross_scope) == state(db, invitation) == ("pending", 0)

        # Stop at the exact crash boundary: Kafka ACK already returned, SQL
        # delivery has not been recorded. Let the real SQL lease expire.
        deadline = time.monotonic() + 8
        while (claim := relay._claim()) is None:
            assert time.monotonic() < deadline
            time.sleep(0.2)
        cloud = relay._wire_event(claim)
        relay.transport.send(
            key=f"{tenant}:{workspace}", event_id=cloud.id, payload=cloud.model_dump_json().encode()
        )
        assert state(db, publication) == ("delivering", 2)
        restarted = PublicationRelay(
            engine, tenant, workspace, LocalKafkaPublicationTransport(bootstrap)
        )
        assert not restarted.run_once()
        wait_for_ack(restarted, db, publication)
        relay._finish(claim, "pending")
        assert state(db, publication) == ("delivered", 3)

        writes = []
        for consumer, message, event in read_events(bootstrap, 2):
            assert str(event.id) == publication
            with engine.begin() as conn:
                relay._set_scope(conn)
                writes.append(
                    conn.execute(
                        text("""INSERT INTO integration.inbox_receipts
                    (tenant_id,workspace_id,consumer_key,event_id)
                    VALUES(:tenant,:workspace,'knowledge-kafka-pilot',:event)
                    ON CONFLICT (tenant_id,workspace_id,consumer_key,event_id) DO NOTHING
                    RETURNING id"""),
                        {"tenant": tenant, "workspace": workspace, "event": event.id},
                    ).scalar_one_or_none()
                )
            consumer.commit(message=message, asynchronous=False)
        assert writes[0] is not None and writes[1] is None
        assert not restarted.run_once()
    finally:
        engine.dispose()
