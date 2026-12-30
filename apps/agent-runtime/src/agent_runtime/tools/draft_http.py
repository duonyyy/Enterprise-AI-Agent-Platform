"""Wire policy for the synthetic draft connector. Only ToolDispatcher owns dispatch."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import ssl
from dataclasses import dataclass, field
from time import monotonic
from typing import Any
from uuid import UUID

import httpx
from agent_contracts.manifest import canonicalize_json
from agent_contracts.tool_spec import parse_tool_body
from httpx import AsyncHTTPTransport

from agent_runtime.llm.adapters.egress import public_address, resolve_addresses, validate_endpoint
from agent_runtime.llm.errors import (
    ModelPolicyDeniedError,
    ModelUnavailableError,
    SecretAccessDeniedError,
    SecretNotFoundError,
)
from agent_runtime.llm.secrets import ScopedSecretResolver

_KEY = re.compile("[0-9a-f]{64}")
# The synthetic sink returns D- plus a UUID hex string. Short numeric IDs
# are also part of the demo contract. Never accept an arbitrary token.
_DRAFT = re.compile(r"D-(?:[0-9]{1,12}|[0-9a-f]{32})")
_HOST = re.compile(r"https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9-]+)*\.invalid")
MAX_BODY = 16_384


class DraftDenied(RuntimeError):
    """No request is authorized for this transport configuration."""


class DraftUnconfirmed(RuntimeError):
    """No trustworthy proof that a draft was committed or definitively absent."""


@dataclass(frozen=True, slots=True)
class DraftBinding:
    tenant: UUID
    workspace: UUID
    connection: UUID
    account: UUID
    origin: str
    ca_file: str = field(repr=False)
    read_ref: str = field(repr=False)
    write_ref: str = field(repr=False)

    def __post_init__(self) -> None:
        if not _HOST.fullmatch(self.origin) or not self.ca_file or not self.read_ref or not self.write_ref or (
            self.read_ref.casefold() == self.write_ref.casefold()
        ):
            raise DraftDenied("Invalid test connector profile")

    def target(self) -> dict[str, str]:
        return {
            "connectionId": str(self.connection), "method": "POST", "path": "/drafts",
            "normalizedOrigin": self.origin, "environment": "test",
            "connectorProfile": "synthetic-draft-v1", "accountBindingId": str(self.account),
        }


def _validate_addresses(addresses: tuple[str, ...]) -> str:
    try:
        parsed = [ipaddress.ip_address(address) for address in addresses]
    except ValueError:
        raise DraftDenied("Invalid synthetic DNS result") from None
    if not parsed or any(
        not public_address(str(ip)) or ip.is_multicast or ip.is_reserved or ip.is_link_local or "%" in str(ip)
        or (isinstance(ip, ipaddress.IPv6Address) and (
            ip.ipv4_mapped is not None or ip.sixtofour is not None or ip.teredo is not None
            or ip in ipaddress.ip_network("64:ff9b::/96")
        )) for ip in parsed
    ):
        raise DraftDenied("Non-public Tool destination")
    return str(parsed[0])


async def _output(response: httpx.Response, *, expected: int) -> dict[str, Any]:
    if (
        response.status_code != expected
        or response.headers.get("content-type", "").lower() != "application/json"
        or "content-encoding" in response.headers
    ):
        raise DraftUnconfirmed("Unverified synthetic response")
    length = response.headers.get("content-length")
    if length is not None and (not re.fullmatch("[0-9]{1,5}", length) or int(length) > MAX_BODY):
        raise DraftUnconfirmed("Synthetic response limit exceeded")
    body = bytearray()
    async for chunk in response.aiter_raw():
        if len(chunk) > MAX_BODY - len(body):
            raise DraftUnconfirmed("Synthetic response limit exceeded")
        body.extend(chunk)
    try:
        return parse_tool_body(bytes(body))
    except (ValueError, OverflowError, RecursionError):
        raise DraftUnconfirmed("Malformed synthetic receipt") from None


def _verified_draft(data: dict[str, Any], *, credential: str | None = None) -> dict[str, str]:
    draft = data.get("draftId")
    if set(data) != {"draftId"} or not isinstance(draft, str) or not _DRAFT.fullmatch(draft):
        raise DraftUnconfirmed("Untrusted draft identifier")
    if credential and credential in draft:
        raise DraftUnconfirmed("Invalid synthetic draft identifier")
    return {"draftId": draft}


@dataclass(frozen=True, slots=True)
class _PreparedDraft:
    """A single, bounded request to the server-owned endpoint. No generic URL or method input."""

    binding: DraftBinding
    key: str = field(repr=False)
    request_hash: str = field(repr=False)
    lookup: bool
    peer: str
    tls: ssl.SSLContext = field(repr=False)
    credential: str = field(repr=False)

    async def send(self, timeout: float, *, send_before: float | None = None) -> dict[str, str]:
        if timeout <= 0 or _validate_addresses((self.peer,)) != self.peer:
            raise DraftDenied("Invalid pin")
        host = httpx.URL(self.binding.origin).host
        path = f"/operations/{self.key}" if self.lookup else "/drafts"
        address = httpx.URL(self.binding.origin + path).copy_with(host=self.peer)
        headers = {
            "Host": host, "Authorization": "Bearer " + self.credential,
            "X-Account-Binding": str(self.binding.account), "Idempotency-Key": self.key,
            "X-Request-Hash": self.request_hash, "Accept": "application/json",
            "Accept-Encoding": "identity", "Connection": "close",
        }
        body = b""
        if not self.lookup:
            headers["Content-Type"] = "application/json"
            body = canonicalize_json({"itemCode": "DEMO-01", "quantity": 2})

        def check_start() -> None:
            if send_before is not None and monotonic() >= send_before:
                raise DraftDenied("Send permission expired")

        checked = False

        async def verify_peer(event: str, info: dict[str, Any]) -> None:
            nonlocal checked
            if event == "connection.start_tls.complete":
                peer = info["return_value"].get_extra_info("server_addr")
                if not peer or _validate_addresses((peer[0],)) != self.peer or peer[1] != 443:
                    raise DraftDenied("Unexpected TCP destination")
                checked = True
            if event.endswith("send_request_headers.started"):
                check_start()
                if not checked:
                    raise DraftDenied("Missing TLS peer proof")

        try:
            async with asyncio.timeout(timeout), AsyncHTTPTransport(
                verify=self.tls, trust_env=False, retries=0,
                limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
            ) as transport:
                request = httpx.Request(
                    "GET" if self.lookup else "POST", address, headers=headers, content=body,
                    extensions={"sni_hostname": host, "trace": verify_peer},
                )
                check_start()
                response = await transport.handle_async_request(request)
                try:
                    data = await _output(response, expected=200 if self.lookup else 201)
                finally:
                    await response.aclose()
        except (OSError, httpx.HTTPError, TimeoutError, ValueError, KeyError):
            raise DraftUnconfirmed("Synthetic response unavailable") from None
        if self.lookup:
            proof = {
                "accountBindingId": str(self.binding.account), "operationKey": self.key,
                "requestHash": self.request_hash, "state": "committed",
            }
            output = data.pop("output", None)
            if data != proof or not isinstance(output, dict):
                raise DraftUnconfirmed("Synthetic query proof mismatch")
            return _verified_draft(output, credential=self.credential)
        return _verified_draft(data, credential=self.credential)


async def prepare_draft(
    binding: DraftBinding, secrets: ScopedSecretResolver, *, key: str, request_hash: str,
    lookup: bool,
) -> _PreparedDraft:
    if not _KEY.fullmatch(key) or not _KEY.fullmatch(request_hash):
        raise DraftDenied("Invalid operation identity")
    try:
        endpoint = validate_endpoint(binding.origin)
        async with asyncio.timeout(3):
            addresses = await resolve_addresses(endpoint.host, 443)
        selected = _validate_addresses(tuple(addresses))
        tls = ssl.create_default_context(cafile=binding.ca_file)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        secret = secrets.resolve(
            "tool-query" if lookup else "tool-write", binding.tenant, binding.workspace,
            binding.read_ref if lookup else binding.write_ref,
        ).expose_secret()
        if not re.fullmatch("[a-zA-Z0-9_-]{32,128}", secret):
            raise DraftDenied("Synthetic credential unavailable")
    except (OSError, ValueError, ModelPolicyDeniedError, ModelUnavailableError, SecretAccessDeniedError, SecretNotFoundError, LookupError):
        raise DraftDenied("Synthetic egress unavailable") from None
    return _PreparedDraft(binding, key, request_hash, lookup, selected, tls, secret)
