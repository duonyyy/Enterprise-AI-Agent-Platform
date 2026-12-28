"""Gold validity and metrics must not turn missing evidence into acceptance."""

import pytest

from evals.document_qa import identity, load_dataset, retrieval_metrics


def test_authored_gold_and_finite_live_plan():
    data = load_dataset()
    assert len(data["cases"]) == 17
    assert sum(c["lane"] in {"generation", "browser"} for c in data["cases"]) == 11
    assert {c["split"] for c in data["cases"]} == {"development", "final"}
    assert len(identity()["dataset_sha256"]) == 64


@pytest.mark.parametrize(
    "expected,actual,status,recall",
    [
        (["a", "b"], ["a", "c"], "FAIL", 0.5),
        (["a"], ["a", "c"], "PASS", 1.0),
        (["a"], [], "FAIL", 0.0),
        ([], ["a"], "NOT_EVALUATED", None),
    ],
)
def test_retrieval_denominators(expected, actual, status, recall):
    observed = retrieval_metrics(expected, actual)
    assert observed["status"] == status
    assert observed.get("recall_at_5") == recall


def test_live_batch_authority_is_exclusive_before_any_network(tmp_path, monkeypatch):
    from tests.helpers.live_gemini_acceptance import LiveGeminiProvider
    from tests.helpers.step09c_live import Step09cLiveProvider

    monkeypatch.setenv("STEP09C_LIVE_AUTHORITY", "20261226-12calls-0.10usd")
    monkeypatch.setattr(LiveGeminiProvider, "__init__", lambda *_: None)
    Step09cLiveProvider(tmp_path)
    with pytest.raises(FileExistsError):
        Step09cLiveProvider(tmp_path)


@pytest.mark.parametrize("calls,reserved", [(12, "0"), (0, "0.10")])
def test_live_caps_deny_before_forwarding(tmp_path, monkeypatch, calls, reserved):
    from decimal import Decimal

    from agent_contracts.model_contracts import ModelMessage
    from agent_runtime.llm.adapters.gemini_tokens import text_count_payload

    from tests.helpers.live_gemini_acceptance import LiveGeminiProvider, fingerprint
    from tests.helpers.step09c_live import Step09cLiveProvider

    monkeypatch.setenv("STEP09C_LIVE_AUTHORITY", "20261226-12calls-0.10usd")
    monkeypatch.setattr(LiveGeminiProvider, "__init__", lambda *_: None)
    provider = Step09cLiveProvider(tmp_path)
    messages = [{"role": "user", "content": "synthetic"}]
    body = {"model": "gemini-3.5-flash-lite", "messages": messages, "max_tokens": 2048}
    provider.calls = [body] * calls
    provider.reserved = Decimal(reserved)
    provider.counts = {
        fingerprint(
            text_count_payload([ModelMessage.model_validate(m) for m in messages], body["model"])
        ): 8192
    }
    forwarded = []
    monkeypatch.setattr(LiveGeminiProvider, "forward", lambda *_: forwarded.append(True))
    with pytest.raises(ValueError):
        provider.forward("/chat/completions", body)
    assert forwarded == []
