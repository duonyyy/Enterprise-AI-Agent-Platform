"""Trusted worker startup; never derive execution configuration from a job.

One process owns one scope/profile. This composes existing owners; it does not
issue grants, qualify profiles, provision collections or register generic jobs.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Literal, TypedDict
from uuid import UUID

from agent_contracts.knowledge_intake import canonical_intake
from agent_contracts.knowledge_processing import parse_processing
from agent_runtime.knowledge_api import QdrantVectorIndex, RuntimeSettings, model_gateway_resources
from platform_common.ingest_authority import IngestGrantCipher
from platform_common.ingest_sessions import RedisIngestSessionAuthority
from platform_common.object_store import S3SigV4ObjectStore
from platform_common.runtime_keys import KeyScope, ScopedRuntimeKeyResolver
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from jobs_worker.worker import JobWorker, parse_bool_env

from .bilingual_ocr import BilingualRasterSandbox
from .index_consumer import IndexConsumer, _index_io
from .index_repository import IndexRepository
from .maintenance import KnowledgeMaintenance
from .office_consumer import OfficeProcessingConsumer
from .office_sandbox import OfficeSandbox
from .pdf_consumer import PdfProcessingConsumer
from .pdf_ocr_consumer import PdfOcrProcessingConsumer
from .pdf_ocr_sandbox import PdfOcrSandbox
from .pdf_sandbox import PdfSandbox
from .processing_repository import ProcessingRepository
from .processing_storage import ProcessingObjects, ProcessingStorage
from .purge import KnowledgePurge
from .text_adapters import LocalE5Tokenizer, UnicodeGraphemes
from .text_consumer import TextProcessingConsumer
from .text_sandbox import TextSandbox

PARSER_FLAGS = {
    "fixed-text-markdown": "KNOWLEDGE_TEXT_PROCESSING_ENABLED",
    "fixed-ooxml": "KNOWLEDGE_OFFICE_PROCESSING_ENABLED",
    "docling-pdfium-text": "KNOWLEDGE_PDF_TEXT_PROCESSING_ENABLED",
    "docling-pdfium-ocr": "KNOWLEDGE_PDF_OCR_PROCESSING_ENABLED",
}


class KnowledgeWorkerConfigurationError(RuntimeError):
    """Safe startup reason; no environment values or credential contents."""


class _RepositoryOptions(TypedDict):
    tenant_id: UUID
    workspace_id: UUID
    cipher: IngestGrantCipher
    sessions: RedisIngestSessionAuthority
    profile_sha256: str
    enabled: bool
    backend_available: bool


class KnowledgeWorkerConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    schema_version: Literal["1.0"]
    profile_path: Path
    profile_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    grant_key_env: dict[str, str] = Field(min_length=1, max_length=32)
    model_config_id: UUID | None = None
    collection: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,100}$")
    docker_executable: Path | None = None
    docker_context: Literal["default", "desktop-linux"] = "default"
    journal_directory: Path | None = None
    ocr_config_path: Path | None = None


def _read(path: Path, limit: int = 65536) -> bytes:
    if not path.is_absolute() or not path.is_file():
        raise KnowledgeWorkerConfigurationError("knowledge_worker_file_unavailable")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if not raw or len(raw) > limit:
        raise KnowledgeWorkerConfigurationError("knowledge_worker_file_limit")
    return raw


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise KnowledgeWorkerConfigurationError("knowledge_worker_duplicate_key")
        result[key] = value
    return result


def load_configuration(path: Path) -> tuple[KnowledgeWorkerConfiguration, bytes]:
    import re

    try:
        config = KnowledgeWorkerConfiguration.model_validate(
            json.loads(_read(path), object_pairs_hook=_pairs)
        )
        raw = _read(config.profile_path)
        profile = parse_processing("ProfilePin", raw, limit_bytes=65536)
        if (
            canonical_intake(profile) != raw
            or hashlib.sha256(raw).hexdigest() != config.profile_sha256
            or profile["parser_id"] not in PARSER_FLAGS
            or any(
                not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key)
                or not re.fullmatch(r"KNOWLEDGE_INGEST_KEY_[A-Z0-9_]+", reference)
                for key, reference in config.grant_key_env.items()
            )
        ):
            raise KnowledgeWorkerConfigurationError("knowledge_worker_profile_or_key_invalid")
        return config, raw
    except (OSError, ValueError, ValidationError):
        raise KnowledgeWorkerConfigurationError("knowledge_worker_configuration_invalid") from None


def _keys(
    config: KnowledgeWorkerConfiguration, tenant: UUID, workspace: UUID
) -> ScopedRuntimeKeyResolver:
    registry: dict[KeyScope, bytes] = {}
    for key_id, reference in config.grant_key_env.items():
        try:
            key = base64.b64decode(os.environ.get(reference, ""), validate=True)
        except ValueError:
            raise KnowledgeWorkerConfigurationError("knowledge_worker_key_unavailable") from None
        if len(key) != 32:
            raise KnowledgeWorkerConfigurationError("knowledge_worker_key_unavailable")
        registry[("knowledge-processing", tenant, workspace, "knowledge_parse_chunk", key_id)] = key
    return ScopedRuntimeKeyResolver(registry)


@asynccontextmanager
async def worker_resources() -> AsyncIterator[JobWorker]:
    enabled = {parser: parse_bool_env(flag, default=False) for parser, flag in PARSER_FLAGS.items()}
    index_enabled = parse_bool_env("KNOWLEDGE_INDEX_PROCESSING_ENABLED", default=False)
    rebuild_enabled = parse_bool_env("KNOWLEDGE_REBUILD_ENABLED", default=False)
    purge_enabled = parse_bool_env("KNOWLEDGE_PURGE_ENABLED", default=False)
    if (
        not any(enabled.values())
        and not index_enabled
        and not rebuild_enabled
        and not purge_enabled
    ):
        worker = JobWorker.from_environment()
        try:
            yield worker
        finally:
            worker.stop()
            await worker.aclose()
        return
    try:
        config, profile_bytes = load_configuration(
            Path(os.environ.get("KNOWLEDGE_WORKER_CONFIG_PATH", ""))
        )
        tenant = UUID(os.environ.get("WORKER_TENANT_ID", ""))
        workspace = UUID(os.environ.get("WORKER_WORKSPACE_ID", ""))
        database = make_url(os.environ.get("DATABASE_URL", ""))
        if database.drivername not in {"postgresql", "postgresql+psycopg"}:
            raise ValueError
    except (OSError, ValueError):
        raise KnowledgeWorkerConfigurationError("knowledge_worker_configuration_invalid") from None
    profile = parse_processing("ProfilePin", profile_bytes, limit_bytes=65536)
    parser_id = str(profile["parser_id"])
    if any(value and parser != parser_id for parser, value in enabled.items()):
        raise KnowledgeWorkerConfigurationError("knowledge_worker_profile_flag_mismatch")
    settings = RuntimeSettings()
    async with AsyncExitStack() as resources, AsyncExitStack() as pending:
        keys = _keys(config, tenant, workspace)
        resources.callback(keys.close)
        sessions = RedisIngestSessionAuthority(settings.redis_url)
        resources.push_async_callback(sessions.aclose)
        store = S3SigV4ObjectStore(
            endpoint=settings.s3_endpoint,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            bucket=settings.s3_bucket,
            region=settings.s3_region,
            timeout_seconds=settings.s3_timeout_seconds,
        )
        resources.push_async_callback(store.aclose)
        if not store.is_configured:
            raise KnowledgeWorkerConfigurationError("knowledge_worker_storage_unavailable")
        engine = create_async_engine(
            # Keep the queue's synchronous psycopg connection unchanged. Async
            # ingest sessions use the same asyncpg driver as the existing API;
            # this also supports Windows' default Proactor event loop.
            database.set(drivername="postgresql+asyncpg"),
            hide_parameters=True,
            pool_pre_ping=True,
            pool_size=3,
            max_overflow=1,
            connect_args={"timeout": 5},
        )
        resources.push_async_callback(engine.dispose)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        common: _RepositoryOptions = {
            "tenant_id": tenant,
            "workspace_id": workspace,
            "cipher": IngestGrantCipher(keys),
            "sessions": sessions,
            "profile_sha256": config.profile_sha256,
            "enabled": True,
            "backend_available": True,
        }
        text: TextProcessingConsumer | None = None
        office: OfficeProcessingConsumer | None = None
        pdf: PdfProcessingConsumer | None = None
        ocr: PdfOcrProcessingConsumer | None = None
        if any(enabled.values()):
            if config.docker_executable is None or config.journal_directory is None:
                raise KnowledgeWorkerConfigurationError("knowledge_worker_sandbox_configuration")
            counter = LocalE5Tokenizer(Path(settings.e5_model_snapshot))
            repository = ProcessingRepository(factory, **common)
            image = "sha256:" + str(profile["image_sha256"])
            args = {"image_id": image, "context": config.docker_context}
            if parser_id == "fixed-text-markdown":
                sandbox = TextSandbox(
                    config.docker_executable,
                    **args,
                    journal_path=config.journal_directory / "text.json",
                )
                pending.push_async_callback(sandbox.aclose)
                storage = ProcessingStorage(
                    repository,
                    ProcessingObjects(store),
                    counter,
                    UnicodeGraphemes(),
                    text_preparation=sandbox,
                )
                text = TextProcessingConsumer(
                    repository, storage, sandbox, profile_bytes=profile_bytes
                )
                await sandbox.reconcile()
                ready = await sandbox.check_ready()
            elif parser_id == "fixed-ooxml":
                office_sandbox = OfficeSandbox(
                    config.docker_executable,
                    **args,
                    journal_path=config.journal_directory / "office.json",
                )
                pending.push_async_callback(office_sandbox.aclose)
                storage = ProcessingStorage(
                    repository,
                    ProcessingObjects(store),
                    counter,
                    UnicodeGraphemes(),
                    office_preparation=office_sandbox,
                )
                office = OfficeProcessingConsumer(
                    repository, storage, office_sandbox, profile_bytes=profile_bytes
                )
                await office_sandbox.reconcile()
                ready = await office_sandbox.check_ready()
            else:
                pdf_sandbox = PdfSandbox(
                    config.docker_executable,
                    **args,
                    journal_path=config.journal_directory / "pdf.json",
                )
                pending.push_async_callback(pdf_sandbox.aclose)
                if parser_id == "docling-pdfium-text":
                    storage = ProcessingStorage(
                        repository,
                        ProcessingObjects(store),
                        counter,
                        UnicodeGraphemes(),
                        pdf=pdf_sandbox,
                    )
                    pdf = PdfProcessingConsumer(
                        repository, storage, pdf_sandbox, profile_bytes=profile_bytes
                    )
                    await pdf_sandbox.reconcile()
                    ready = await pdf_sandbox.check_ready()
                else:
                    if config.ocr_config_path is None:
                        raise KnowledgeWorkerConfigurationError(
                            "knowledge_worker_ocr_configuration"
                        )
                    ocr_bytes = _read(config.ocr_config_path)
                    ocr_config = json.loads(ocr_bytes, object_pairs_hook=_pairs)
                    bilingual = BilingualRasterSandbox(
                        config.docker_executable,
                        vietnamese_image_id=ocr_config["vietnamese_image"],
                        english_image_id=ocr_config["english_image"],
                        context=config.docker_context,
                        vietnamese_journal=config.journal_directory / "ocr-vie.json",
                        english_journal=config.journal_directory / "ocr-eng.json",
                    )
                    pending.push_async_callback(bilingual.aclose)
                    compound = PdfOcrSandbox(pdf_sandbox, bilingual, config_bytes=ocr_bytes)
                    storage = ProcessingStorage(
                        repository,
                        ProcessingObjects(store),
                        counter,
                        UnicodeGraphemes(),
                        pdf_ocr_preparation=compound,
                    )
                    ocr = PdfOcrProcessingConsumer(
                        repository, storage, compound, profile_bytes=profile_bytes
                    )
                    await compound.reconcile()
                    ready = await compound.check_ready()
            if not ready:
                raise KnowledgeWorkerConfigurationError("knowledge_worker_sandbox_unavailable")
        index_consumer = None
        if index_enabled:
            if config.model_config_id is None or config.collection is None:
                raise KnowledgeWorkerConfigurationError("knowledge_worker_model_configuration")
            gateway = await resources.enter_async_context(model_gateway_resources(settings))
            index = QdrantVectorIndex(
                url=os.environ.get("KNOWLEDGE_QDRANT_URL", ""),
                collection=config.collection,
                api_key=os.environ.get("KNOWLEDGE_QDRANT_API_KEY") or None,
            )
            pending.push_async_callback(_index_io, index.close)
            await _index_io(index.check_collection)
            index_consumer = IndexConsumer(
                IndexRepository(factory, **common, index_stage=True),
                ProcessingObjects(store),
                gateway,
                index,
                model_config_id=config.model_config_id,
                collection=config.collection,
            )
        maintenance = None
        if rebuild_enabled:
            if config.collection is None:
                raise KnowledgeWorkerConfigurationError("maintenance_collection_unconfigured")
            repair_index = QdrantVectorIndex(
                url=os.environ.get("KNOWLEDGE_QDRANT_URL", ""),
                collection=config.collection,
                api_key=os.environ.get("KNOWLEDGE_QDRANT_API_KEY") or None,
            )
            pending.push_async_callback(_index_io, repair_index.close)
            maintenance = KnowledgeMaintenance(
                factory,
                tenant,
                workspace,
                common["cipher"],
                sessions,
                ProcessingObjects(store),
                repair_index,
            )
        purge = None
        if purge_enabled:
            if config.collection is None:
                raise KnowledgeWorkerConfigurationError("purge_collection_unconfigured")
            try:
                purge_database = make_url(os.environ.get("KNOWLEDGE_PURGE_DATABASE_URL", ""))
                if purge_database.drivername not in {"postgresql", "postgresql+psycopg"}:
                    raise ValueError
            except ValueError:
                raise KnowledgeWorkerConfigurationError("purge_database_unconfigured") from None
            purge_engine = create_async_engine(
                purge_database.set(drivername="postgresql+asyncpg"),
                hide_parameters=True,
                pool_pre_ping=True,
                pool_size=1,
                max_overflow=0,
                connect_args={
                    "timeout": 5,
                    "server_settings": {"role": "platform_knowledge_purge"},
                },
            )
            resources.push_async_callback(purge_engine.dispose)
            purge_index = QdrantVectorIndex(
                url=os.environ.get("KNOWLEDGE_QDRANT_URL", ""),
                collection=config.collection,
                api_key=os.environ.get("KNOWLEDGE_QDRANT_API_KEY") or None,
            )
            pending.push_async_callback(_index_io, purge_index.close)
            purge = KnowledgePurge(
                async_sessionmaker(purge_engine, expire_on_commit=False),
                tenant,
                workspace,
                store,
                purge_index,
            )
            async with purge.transaction() as session:
                await purge._role(session)
            continuation = os.environ.get("KNOWLEDGE_PURGE_CONTINUE_DOCUMENT_ID", "")
            if continuation:
                await purge.continue_claim(UUID(continuation))
        worker = JobWorker.from_environment(
            text_processing=text,
            office_processing=office,
            pdf_processing=pdf,
            pdf_ocr_processing=ocr,
            index_processing=index_consumer,
            knowledge_maintenance=maintenance,
            knowledge_purge=purge,
        )
        # Consumers now own their sandbox/index clients. On construction failure,
        # pending closes them; on success worker closes them before other resources.
        pending.pop_all()
        resources.push_async_callback(worker.aclose)
        try:
            yield worker
        finally:
            worker.stop()
