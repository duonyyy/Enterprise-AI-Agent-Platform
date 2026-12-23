"""Forward committed publication metadata from one workspace to local Kafka."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime
from time import sleep
from typing import Literal, Protocol
from uuid import UUID

from agent_contracts.knowledge_indexing import DocumentPublishedEvent
from agent_contracts.knowledge_publication_event import KnowledgePublicationCloudEvent
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine, make_url
from sqlalchemy.exc import SQLAlchemyError

from jobs_worker.db_errors import is_recoverable_db_error

logger = logging.getLogger(__name__)
EVENT_TYPE = "knowledge.document.published.v1"
TOPIC = "dev.knowledge.document.published"
LEASE_SECONDS = 30


class KafkaDeliveryUnconfirmed(RuntimeError):
    """A delivery acknowledgement could not be obtained within the deadline."""


class PublicationTransport(Protocol):
    def send(self, *, key: str, event_id: UUID, payload: bytes) -> None: ...


class LocalKafkaPublicationTransport:
    def __init__(self, bootstrap: str) -> None:
        endpoint = re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]{0,4})", bootstrap)
        if endpoint is None or int(endpoint[1]) > 65535:
            raise ValueError("Knowledge Kafka pilot requires a loopback bootstrap endpoint")
        from confluent_kafka import Producer

        self._producer = Producer(
            {
                "bootstrap.servers": bootstrap,
                "acks": "all",
                "enable.idempotence": True,
                "delivery.timeout.ms": 4000,
                "request.timeout.ms": 2000,
                "allow.auto.create.topics": False,
                "log_level": 0,
            }
        )

    def send(self, *, key: str, event_id: UUID, payload: bytes) -> None:
        from confluent_kafka import KafkaError, KafkaException, Message

        acknowledged = False

        def on_delivery(error: KafkaError | None, _message: Message) -> None:
            nonlocal acknowledged
            acknowledged = error is None

        try:
            self._producer.produce(
                TOPIC,
                key=key.encode(),
                value=payload,
                headers=[
                    ("content-type", b"application/cloudevents+json"),
                    ("idempotency-key", str(event_id).encode()),
                ],
                on_delivery=on_delivery,
            )
            self._producer.flush(5)
        except (BufferError, KafkaException):
            raise KafkaDeliveryUnconfirmed from None
        if not acknowledged:
            raise KafkaDeliveryUnconfirmed


@dataclass(frozen=True, slots=True)
class ClaimedPublication:
    id: UUID
    document_id: UUID
    attempt: int
    occurred_at: datetime
    envelope: object


class PublicationRelay:
    def __init__(
        self, engine: Engine, tenant_id: UUID, workspace_id: UUID, transport: PublicationTransport
    ) -> None:
        self.engine, self.transport = engine, transport
        self.tenant_id, self.workspace_id = tenant_id, workspace_id

    @property
    def _scope(self) -> dict[str, str]:
        return {"tenant": str(self.tenant_id), "workspace": str(self.workspace_id)}

    @property
    def _key(self) -> str:
        return f"{self.tenant_id}:{self.workspace_id}"

    def _set_scope(self, connection: Connection) -> None:
        connection.execute(text("SET LOCAL statement_timeout='3s'"))
        connection.execute(text("SET LOCAL lock_timeout='1s'"))
        connection.execute(
            text("""SELECT set_config('app.tenant_id',:tenant,true),
                set_config('app.workspace_id',:workspace,true),set_config('app.user_id','',true)"""),
            self._scope,
        )

    def _claim(self) -> ClaimedPublication | None:
        # available_at is the retry time for pending rows and the lease deadline
        # for delivering rows. Only this event type follows this convention.
        with self.engine.begin() as conn:
            self._set_scope(conn)
            row = conn.execute(
                text("""WITH candidate AS (
                    SELECT id FROM integration.outbox_events
                    WHERE tenant_id=:tenant AND workspace_id=:workspace AND event_type=:event_type
                      AND aggregate_type='knowledge.document'
                      AND state IN ('pending','delivering') AND available_at<=clock_timestamp()
                    ORDER BY available_at,created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE integration.outbox_events e
                SET state='delivering',attempt=e.attempt+1,
                    available_at=clock_timestamp()+:lease_seconds*interval '1 second'
                FROM candidate WHERE e.id=candidate.id
                RETURNING e.id,e.aggregate_id,e.attempt,e.created_at,e.payload"""),
                {**self._scope, "event_type": EVENT_TYPE, "lease_seconds": LEASE_SECONDS},
            ).one_or_none()
        return ClaimedPublication(*row) if row is not None else None

    def _wire_event(self, claim: ClaimedPublication) -> KnowledgePublicationCloudEvent:
        envelope = claim.envelope
        if (
            not isinstance(envelope, dict)
            or envelope.get("id") != str(claim.id)
            or envelope.get("topic") != "knowledge.document.published"
            or envelope.get("partition_key") != self._key
        ):
            raise ValueError("publication_envelope_mismatch")
        event = DocumentPublishedEvent.model_validate(envelope.get("data"))
        if (event.tenant_id, event.workspace_id, event.document_id) != (
            self.tenant_id,
            self.workspace_id,
            claim.document_id,
        ):
            raise ValueError("publication_scope_mismatch")
        return KnowledgePublicationCloudEvent(
            specversion="1.0",
            id=claim.id,
            source="/enterprise/control-api/knowledge",
            type=EVENT_TYPE,
            time=claim.occurred_at,
            data=event,
        )

    def _finish(
        self, claim: ClaimedPublication, state: Literal["delivered", "pending", "dead"]
    ) -> None:
        # A replacement claim increments attempt. An expired owner cannot
        # record an ACK or push a replacement owner's retry back in time.
        with self.engine.begin() as conn:
            self._set_scope(conn)
            updated = conn.execute(
                text("""UPDATE integration.outbox_events SET state=:state,
                    delivered_at=CASE WHEN :state='delivered' THEN clock_timestamp() END,
                    available_at=CASE WHEN :state='pending'
                        THEN clock_timestamp()+power(2,LEAST(attempt,6))*interval '1 second'
                        ELSE available_at END
                    WHERE tenant_id=:tenant AND workspace_id=:workspace AND event_type=:event_type
                      AND id=:id AND attempt=:attempt AND state='delivering'
                      AND available_at>clock_timestamp()
                    RETURNING id"""),
                {
                    **self._scope,
                    "event_type": EVENT_TYPE,
                    "id": claim.id,
                    "attempt": claim.attempt,
                    "state": state,
                },
            ).scalar_one_or_none()
        if updated is None:
            logger.warning(
                "Publication relay lease lost, event=%s attempt=%d", claim.id, claim.attempt
            )

    def run_once(self) -> bool:
        claim = self._claim()
        if claim is None:
            return False
        try:
            event = self._wire_event(claim)
        except ValueError:
            self._finish(claim, "dead")
            logger.error("Publication event failed validation, event=%s", claim.id)
            return True
        try:
            self.transport.send(
                key=self._key, event_id=event.id, payload=event.model_dump_json().encode()
            )
        except KafkaDeliveryUnconfirmed:
            self._finish(claim, "pending")
            logger.warning(
                "Kafka delivery unconfirmed, event=%s attempt=%d", claim.id, claim.attempt
            )
        else:
            self._finish(claim, "delivered")
        return True

    def run_forever(self) -> None:
        while True:
            try:
                if self.run_once():
                    continue
            except SQLAlchemyError as exc:
                if not is_recoverable_db_error(exc):
                    raise
                logger.warning("Publication relay deferred after temporary SQL failure")
            sleep(1)


def run_publication_relay(*, once: bool) -> None:
    if os.getenv("KNOWLEDGE_KAFKA_PILOT_ENABLED", "").lower() != "true":
        raise RuntimeError("knowledge-kafka mode requires KNOWLEDGE_KAFKA_PILOT_ENABLED=true")
    tenant_id = UUID(os.environ["WORKER_TENANT_ID"])
    workspace_id = UUID(os.environ["WORKER_WORKSPACE_ID"])
    db = make_url(os.environ["DATABASE_URL"])
    if (
        db.drivername not in {"postgresql", "postgresql+psycopg"}
        or db.host != "127.0.0.1"
        or db.query
    ):
        raise ValueError("Knowledge Kafka pilot requires a loopback PostgreSQL endpoint")
    transport = LocalKafkaPublicationTransport(
        os.getenv("KAFKA_BOOTSTRAP_SERVERS", "127.0.0.1:9092")
    )
    engine = create_engine(
        db.set(drivername="postgresql+psycopg"),
        pool_pre_ping=True,
        pool_size=1,
        max_overflow=0,
        connect_args={"connect_timeout": 3, "hostaddr": "127.0.0.1"},
        hide_parameters=True,
    )
    relay = PublicationRelay(engine, tenant_id, workspace_id, transport)
    try:
        if once:
            relay.run_once()
        else:
            relay.run_forever()
    finally:
        engine.dispose()
