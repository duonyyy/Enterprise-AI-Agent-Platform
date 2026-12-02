"""Approved model setting rules, independent of Agent persistence and API errors."""

from __future__ import annotations

import math
import re
from typing import Any

from agent_contracts.manifest import CanonicalizationError, canonicalize_json


class ModelSettingsPolicyError(ValueError):
    """A settings value violates the existing snapshot policy."""

    def __init__(self, message: str, *, code: str = "invalid_model_setting") -> None:
        super().__init__(message)
        self.code = code


# Approved non-secret model generation settings for manifest snapshot.
# Secret values (api_key, credentials, tokens) are NEVER included.
# This allowlist follows R04-SNAPSHOT; changes require manifest contract review.
MODEL_SETTINGS_ALLOWLIST = frozenset(
    {
        "temperature",
        "top_p",
        "top_k",
        "max_output_tokens",
        "frequency_penalty",
        "presence_penalty",
        "stop_sequences",
        "response_format",
        "seed",
    }
)

MODEL_SETTINGS_DENYLIST = frozenset(
    {
        "api_key",
        "api_secret",
        "token",
        "credential",
        "password",
        "secret",
        "access_key",
        "private_key",
        "authorization",
        "x-api-key",
    }
)

# JSON Schema map keywords whose immediate keys are output field/definition names,
# not credential-bearing provider configuration keys (RF04-06).
_JSON_SCHEMA_NAME_MAP_KEYS = frozenset(
    {
        "properties",
        "patternProperties",
        "dependentRequired",
        "dependentSchemas",
        "$defs",
        "definitions",
    }
)

# Patterns identifying actual embedded raw credential material in string values.
_EMBEDDED_CREDENTIAL_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(r"\bbasic\s+[A-Za-z0-9+/=]{12,}", re.IGNORECASE),
    re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(
        r"\b(?:api[_-]?key|api[_-]?secret|access[_-]?key|private[_-]?key|"
        r"client[_-]?secret|password|passwd|auth[_-]?token|access[_-]?token|"
        r"refresh[_-]?token|secret[_-]?key)\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=-]{8,}",
        re.IGNORECASE,
    ),
)


def _contains_embedded_credential(text_value: str) -> bool:
    """Return True if a string value appears to contain raw credential material."""
    return any(pattern.search(text_value) for pattern in _EMBEDDED_CREDENTIAL_PATTERNS)


def _validate_response_format_node(
    node: Any,
    *,
    in_schema: bool,
    is_name_map: bool,
) -> None:
    """Recursively validate response_format while distinguishing schema field names from config keys."""
    if isinstance(node, str):
        if _contains_embedded_credential(node):
            raise ModelSettingsPolicyError(
                "Setting 'response_format' contains forbidden embedded credential material",
                code="invalid_model_setting",
            )
        return
    if isinstance(node, list):
        for item in node:
            _validate_response_format_node(item, in_schema=in_schema, is_name_map=False)
        return
    if isinstance(node, dict):
        for k, v in node.items():
            k_str = str(k)
            k_lower = k_str.lower()
            if not is_name_map and any(deny in k_lower for deny in MODEL_SETTINGS_DENYLIST):
                raise ModelSettingsPolicyError(
                    f"Forbidden key in response_format: '{k_str}'",
                    code="invalid_model_setting",
                )
            if is_name_map:
                _validate_response_format_node(v, in_schema=True, is_name_map=False)
            else:
                child_in_schema = in_schema or (k_str == "schema")
                child_is_name_map = child_in_schema and (k_str in _JSON_SCHEMA_NAME_MAP_KEYS)
                _validate_response_format_node(
                    v,
                    in_schema=child_in_schema,
                    is_name_map=child_is_name_map,
                )


def _validate_snapshot_setting(key: str, value: Any) -> Any:
    """Validate snapshot setting type, bounds, canonicalizability, and ensure no secrets."""
    if key in ("temperature", "top_p", "frequency_penalty", "presence_penalty"):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ModelSettingsPolicyError(
                f"Setting '{key}' must be a number", code="invalid_model_setting"
            )
        if not math.isfinite(value):
            raise ModelSettingsPolicyError(
                f"Setting '{key}' must be finite", code="invalid_model_setting"
            )
        if key == "temperature" and not (0.0 <= value <= 2.0):
            raise ModelSettingsPolicyError(
                f"Setting '{key}' out of range [0.0, 2.0]", code="invalid_model_setting"
            )
        if key == "top_p" and not (0.0 <= value <= 1.0):
            raise ModelSettingsPolicyError(
                f"Setting '{key}' out of range [0.0, 1.0]", code="invalid_model_setting"
            )
        if key in ("frequency_penalty", "presence_penalty") and not (-2.0 <= value <= 2.0):
            raise ModelSettingsPolicyError(
                f"Setting '{key}' out of range [-2.0, 2.0]", code="invalid_model_setting"
            )
        return value
    if key in ("top_k", "max_output_tokens"):
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ModelSettingsPolicyError(
                f"Setting '{key}' must be a positive integer", code="invalid_model_setting"
            )
        return value
    if key == "seed":
        if not isinstance(value, int) or isinstance(value, bool):
            raise ModelSettingsPolicyError(
                "Setting 'seed' must be an integer", code="invalid_model_setting"
            )
        return value
    if key == "stop_sequences":
        if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
            raise ModelSettingsPolicyError(
                "Setting 'stop_sequences' must be a list of strings", code="invalid_model_setting"
            )
        for s in value:
            if _contains_embedded_credential(s):
                raise ModelSettingsPolicyError(
                    "Setting 'stop_sequences' contains forbidden embedded credential material",
                    code="invalid_model_setting",
                )
        return value
    if key == "response_format":
        if isinstance(value, str):
            if _contains_embedded_credential(value):
                raise ModelSettingsPolicyError(
                    "Setting 'response_format' contains forbidden embedded credential material",
                    code="invalid_model_setting",
                )
            return value
        if isinstance(value, dict):
            _validate_response_format_node(value, in_schema=False, is_name_map=False)
            return value
        raise ModelSettingsPolicyError(
            "Setting 'response_format' must be an object or string", code="invalid_model_setting"
        )
    return value


def extract_effective_model_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Filter model settings through the approved non-secret allowlist and validate values."""
    effective_settings: dict[str, Any] = {}
    for key, value in settings.items():
        if key not in MODEL_SETTINGS_ALLOWLIST:
            continue
        effective_settings[key] = _validate_snapshot_setting(key, value)
    try:
        canonicalize_json(effective_settings)
    except CanonicalizationError as exc:
        raise ModelSettingsPolicyError(
            "Allowlisted model settings cannot be canonically serialized under RFC 8785",
            code="invalid_model_setting",
        ) from exc
    return effective_settings
