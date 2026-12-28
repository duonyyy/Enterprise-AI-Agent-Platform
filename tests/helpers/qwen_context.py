"""Pinned, loopback-only Qwen fixture. No credentials or downloaded weights."""

import json

import httpx
from agent_contracts.manifest import build_agent_manifest, compute_bundle_sha256

MODEL = "qwen2.5:3b"
HOST = "http://127.0.0.1:11537"
DIGEST = "357c53fb659c5076de1d65ccb0b397446227b71a42be9d1603d46168015c9e4b"


def route(model_id):
    with httpx.Client(base_url=HOST, trust_env=False) as client:
        models = client.get("/api/tags").raise_for_status().json()["models"]
        assert any(m["name"] == MODEL and m["digest"] == DIGEST for m in models)
        info = (
            client.post("/api/show", json={"model": MODEL}).raise_for_status().json()["model_info"]
        )
        # Byte-level BPE, fixed two-message template pinned by manifest digest.
        assert info["tokenizer.ggml.model"] == "gpt2" and info["tokenizer.ggml.pre"] == "qwen2"
        assert info["qwen2.context_length"] >= 4900
    return {
        "model_config_id": str(model_id),
        "adapter": "openai-chat",
        "endpoint_url": HOST + "/v1",
        "utf8_bound_verified": True,
        "profile": {
            "provider": "openai",
            "modelId": MODEL,
            "capabilities": dict.fromkeys(
                ["supportsTools", "supportsJsonSchema", "supportsStream", "supportsEmbeddings"],
                False,
            ),
            "contextLimits": {"contextWindow": 4900, "maxOutputTokens": 128},
            "pricing": {
                "pricingVersion": "local-qwen",
                "costPerPromptTokenUsd": "0",
                "costPerCompletionTokenUsd": "0",
            },
        },
    }


def publish_local(conn, fx, version, spec):
    agent, model = conn.execute(
        "SELECT agent_id,model_config_id FROM catalog.agent_versions WHERE id=%s", (fx["av_ok"],)
    ).fetchone()
    conn.execute(
        "UPDATE catalog.model_configs SET provider_model_id=%s,secret_ref='local-qwen' WHERE id=%s",
        (MODEL, model),
    )
    spec.update(
        schemaVersion="1.0",
        kind="Agent",
        metadata={"name": "context-local"},
        modelRef=MODEL,
        limits={"maxSteps": 1, "maxTotalTokens": 4900},
    )
    spec["persona"]["instructions"] = "Answer briefly and precisely."
    manifest = build_agent_manifest(
        agent_id=agent,
        slug="agent-ok",
        spec=spec,
        model={
            "modelConfigId": str(model),
            "provider": "openai",
            "providerModelId": MODEL,
            "effectiveSettings": {"max_output_tokens": 128, "temperature": 0},
        },
    )
    conn.execute(
        """INSERT INTO catalog.agent_versions(tenant_id,workspace_id,id,agent_id,version,schema_version,frozen_spec,bundle_sha256,bundle_manifest,model_config_id,published_by)
    VALUES (%s,%s,%s,%s,100,'1.0',%s::jsonb,%s,%s::jsonb,%s,%s)""",
        (
            fx["t_a"],
            fx["w_a1"],
            version,
            agent,
            json.dumps(spec),
            compute_bundle_sha256(manifest),
            json.dumps(manifest),
            model,
            fx["dev_a"],
        ),
    )
    conn.execute(
        """INSERT INTO ops.workspace_budgets(tenant_id,workspace_id,budget_limit_usd,period_start,period_end)
    VALUES (%s,%s,1,now()-interval '1 minute',now()+interval '1 day')""",
        (fx["t_a"], fx["w_a1"]),
    )
