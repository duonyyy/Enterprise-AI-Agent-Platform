"""Evaluate frozen synthetic questions through the existing 09-A stack."""

import hashlib
import json
import os
import time
from uuid import uuid4

import psycopg

from evals.document_qa import identity, load_dataset, retrieval_metrics
from tests.integration.knowledge.intake.test_uploads import headers


async def evaluate(
    env, client, runtime, version, base, agent_version, provider, run_worker, evidence, live
):
    if os.environ.get("STEP09C_RECOVERY_ONLY") == "1":
        assert not live, "Paid calls must never be killed"
        return await recover_rag(
            env, client, runtime, agent_version, provider, run_worker, evidence
        )
    data = load_dataset()
    frozen = identity()
    (evidence / "eval-identity.json").write_text(json.dumps(frozen, indent=2), encoding="utf8")
    with psycopg.connect(env["db"]["owner_url"]) as conn:
        chunks = conn.execute(
            "SELECT id,content FROM knowledge.chunks WHERE tenant_id=%s AND workspace_id=%s "
            "AND document_version_id=%s ORDER BY ordinal",
            (env["t"], env["w"], version),
        ).fetchall()
    assert chunks
    results = [
        {
            "case_id": case["case_id"],
            "group": case["group"],
            "split": case["split"],
            "expected_class": case["expected_class"],
            "status": "NOT_RUN",
        }
        for case in data["cases"]
    ]
    _write(evidence, frozen, results, live)
    for case, row in zip(data["cases"], results, strict=True):
        if case["lane"] not in {"generation", "retrieval"}:
            row["reason"] = "separate browser/operational JUnit evidence required"
            continue
        expected = {
            str(chunk_id)
            for chunk_id, text in chunks
            if any(label["quote"] in text for label in case["expected_sources"])
        }
        # Verify every authored label resolves before measuring retrieval.
        assert all(
            any(label["quote"] in text for _, text in chunks) for label in case["expected_sources"]
        ), case["case_id"]
        start = time.monotonic()
        found = await client.post(
            f"/v1/workspaces/{env['w']}/knowledge/bases/{base}/search",
            json={"query": case["question"], "top_k": 5},
            headers=headers(env),
        )
        row["retrieval_http_status"] = found.status_code
        if found.status_code != 200:
            row.update(status="FAIL", error_class="retrieval_dependency_or_policy_error")
            _write(evidence, frozen, results, live)
            continue
        hits = found.json()["hits"]
        row["retrieval"] = retrieval_metrics(expected, [hit["source"]["chunk_id"] for hit in hits])
        row["retrieval_latency_ms"] = round((time.monotonic() - start) * 1000, 2)
        if case["lane"] == "retrieval":
            row["status"] = row["retrieval"]["status"]
            _write(evidence, frozen, results, live)
            continue
        before = len(provider.calls)
        operation_key = str(uuid4())
        payload = {
            "workspace_id": str(env["w"]),
            "agent_version_id": agent_version,
            "inputs": {"question": case["question"], "environment": "development"},
        }
        admitted = await runtime.post(
            "/v1/runs", json=payload, headers={"Idempotency-Key": operation_key}
        )
        assert admitted.status_code == 202, admitted.text
        run_id = admitted.json()["run_id"]
        row["run_id"] = run_id
        row["operation_key"] = operation_key
        _write(evidence, frozen, results, live)
        # Same identity/body is an actual admission replay, not a new intent.
        replay = await runtime.post(
            "/v1/runs", json=payload, headers={"Idempotency-Key": operation_key}
        )
        assert replay.status_code == 202 and replay.json()["run_id"] == run_id, replay.text
        await run_worker(case["case_id"])
        meta = await runtime.get(f"/v1/runs/{run_id}")
        assert meta.status_code == 200
        row["run_status"] = meta.json()["status"]
        row["error_code"] = meta.json().get("error_code")
        row["provider_calls"] = len(provider.calls) - before
        row["end_to_end_latency_ms"] = round((time.monotonic() - start) * 1000, 2)
        if row["run_status"] != "succeeded":
            row.update(status="FAIL", error_class="execution_failure")
            _write(evidence, frozen, results, live)
            continue
        response = await runtime.get(f"/v1/runs/{run_id}/result")
        assert response.status_code == 200, response.text
        result = response.json()
        row["answer"] = result["output"]["text"]
        row["sources"] = result["output"]["sources"]
        envelope = json.loads(provider.calls[-1]["messages"][1]["content"].rsplit("\n", 1)[-1])
        assert [item["source"] for item in envelope["untrusted_document_evidence"]] == row[
            "sources"
        ]
        # Match the backend list with the exact evidence actually dispatched.
        row["request_sha256"] = hashlib.sha256(
            json.dumps(provider.calls[-1], sort_keys=True).encode()
        ).hexdigest()
        row["provenance"] = result.get("provenance")
        row["dispatched_envelope"] = envelope
        for source in row["sources"]:
            assert source["document_version_id"] == str(version)
            opened = await client.get(
                f"/v1/workspaces/{env['w']}/knowledge/document-versions/{version}/source",
                params={"chunk_id": source["chunk_id"]},
                headers=headers(env),
            )
            assert opened.status_code == 200, opened.text
            assert opened.json()["source"] == source
            assert (
                hashlib.sha256(opened.json()["text"].encode()).hexdigest()
                == source["content_sha256"]
            )
        with psycopg.connect(env["db"]["owner_url"]) as conn:
            usage = conn.execute(
                "SELECT provider,input_tokens,output_tokens,cost_usd,usage_source "
                "FROM ops.model_usage WHERE tenant_id=%s AND workspace_id=%s AND run_id=%s "
                "AND usage_source='provider'",
                (env["t"], env["w"], run_id),
            ).fetchall()
            assert len(usage) == 1 and row["provider_calls"] == 1, (usage, row)
            assert conn.execute(
                "SELECT count(*) FROM runtime.tool_operations WHERE run_id=%s", (run_id,)
            ).fetchone() == (0,)
            row["usage"] = {
                "provider": usage[0][0],
                "input_tokens": usage[0][1],
                "output_tokens": usage[0][2],
                "cost_usd": str(usage[0][3]),
                "basis": usage[0][4],
            }
        row.update(
            status="NEEDS_REVIEW" if live else "PASS",
            source_identity="PASS",
            accounting="PASS",
            answer_quality="NEEDS_REVIEW" if live else "NOT_EVALUATED",
            note="claim review required; controlled responses prove wiring only",
        )
        _write(evidence, frozen, results, live)
    assert identity() == frozen, "Dataset/rubric changed during evaluation"
    return len(provider.calls)


def _write(evidence, frozen, rows, live):
    (evidence / "per-case.json").write_text(
        json.dumps(
            {
                "identity": frozen,
                "provider": "GEMINI_LIVE" if live else "CONTROLLED_HTTP",
                "cases": rows,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf8",
    )


async def recover_rag(env, client, runtime, agent_version, provider, run_worker, evidence):
    import asyncio

    outcomes = []
    for scenario in ("receipt_end", "cancel_end", "deleted_source_end"):
        selected = os.environ.get("STEP09C_RECOVERY_SCENARIO")
        if selected and scenario != selected:
            continue
        before = len(provider.calls)
        admitted = await runtime.post(
            "/v1/runs",
            headers={"Idempotency-Key": str(uuid4())},
            json={
                "workspace_id": str(env["w"]),
                "agent_version_id": agent_version,
                "inputs": {"question": "Ai duyệt nghỉ phép?", "environment": "development"},
            },
        )
        assert admitted.status_code == 202, admitted.text
        run = admitted.json()["run_id"]
        marker = await run_worker("crash-" + scenario, crash_run=run)
        row = {"scenario": scenario, "run_id": run, "barrier": marker, "status": "NOT_RUN"}
        outcomes.append(row)
        path = evidence / "rag-recovery.json"
        path.write_text(json.dumps(outcomes, indent=2), encoding="utf8")
        # A fresh authoritative connection observes the killed process's commit.
        with psycopg.connect(env["db"]["owner_url"]) as conn:
            settled = conn.execute(
                "SELECT r.status,a.status,a.response_sha256,a.response_ref IS NOT NULL,r.request_hash "
                "FROM ops.model_reservations r JOIN ops.model_attempts a ON a.reservation_id=r.id "
                "WHERE r.tenant_id=%s AND r.workspace_id=%s AND r.run_id=%s AND a.response_ref IS NOT NULL",
                (env["t"], env["w"], run),
            ).fetchall()
            assert len(settled) == 1 and settled[0][:2] == ("settled", "settled"), settled
            row["receipt_before_restart"] = [list(item) for item in settled]
            assert conn.execute(
                "SELECT status,output_ref FROM runtime.runs WHERE id=%s", (run,)
            ).fetchone() == ("running", None)
        assert len(provider.calls) == before + 1
        if scenario == "cancel_end":
            cancelled = await runtime.post(f"/v1/runs/{run}/cancel", json={})
            assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
        if scenario == "deleted_source_end":
            document = marker["sources"][0]["document_id"]
            resource = f"/v1/workspaces/{env['w']}/knowledge/documents/{document}"
            current = await client.get(resource, headers=headers(env))
            deleted = await client.delete(
                resource, headers={**headers(env), "If-Match": current.headers["etag"]}
            )
            assert deleted.status_code == 200, deleted.text
        # Observe natural lease expiry; do not clear/expire guards with SQL.
        async with asyncio.timeout(120):
            while True:
                with psycopg.connect(env["db"]["owner_url"]) as conn:
                    ready = conn.execute(
                        "SELECT leased_until IS NULL OR leased_until<=clock_timestamp() FROM runtime.jobs WHERE run_id=%s",
                        (run,),
                    ).fetchone()[0]
                if ready:
                    break
                await asyncio.sleep(0.1)
            attempt = 0
            while True:
                attempt += 1
                await run_worker(f"recover-{scenario}-{attempt}")
                meta = await runtime.get(f"/v1/runs/{run}")
                assert meta.status_code == 200
                if meta.json()["status"] in {"succeeded", "failed", "cancelled"}:
                    break
                await asyncio.sleep(0.2)
        final = meta.json()
        result = await runtime.get(f"/v1/runs/{run}/result")
        if scenario == "receipt_end":
            assert final["status"] == "succeeded", final
            assert result.status_code == 200, result.text
            assert result.json()["output"]["sources"] == marker["sources"]
        elif scenario == "cancel_end":
            assert final["status"] == "cancelled" and result.status_code == 409, (
                final,
                result.text,
            )
        else:
            assert final["status"] == "failed" and result.status_code != 200, (final, result.text)
            assert final["error_code"] == "execution_authority_denied", final
        with psycopg.connect(env["db"]["owner_url"]) as conn:
            usage = conn.execute(
                "SELECT input_tokens,output_tokens,cost_usd FROM ops.model_usage WHERE run_id=%s AND usage_source='provider'",
                (run,),
            ).fetchall()
            assert len(usage) == 1, usage
            events = conn.execute(
                "SELECT sequence,event_type FROM runtime.run_events WHERE run_id=%s ORDER BY sequence",
                (run,),
            ).fetchall()
            assert len({event[0] for event in events}) == len(events)
            assert sum(event[1] == "run.completed" for event in events) == (
                1 if scenario == "receipt_end" else 0
            )
            assert conn.execute(
                "SELECT count(*) FROM runtime.tool_operations WHERE run_id=%s", (run,)
            ).fetchone() == (0,)
        assert len(provider.calls) == before + 1, "RAG recovery dispatched again"
        row.update(
            status="PASS",
            final_status=final["status"],
            result_http_status=result.status_code,
            provider_calls=1,
            usage_rows=1,
            cost_usd=str(usage[0][2]),
            events=events,
            source_identity="exact END checkpoint descriptors",
            fresh_connection_verified=True,
        )
        path.write_text(json.dumps(outcomes, indent=2), encoding="utf8")
    return len(provider.calls)
