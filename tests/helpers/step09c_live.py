"""09-C's separately authorized finite relay; reuse 09-A egress and one-call journal.

An exclusive batch marker disallows rerunning this authorization. Each dispatch
also uses the existing durable one-call marker. Unknown calls retain their full
reservation; no automatic retry, refund, resumption or local-budget reuse.
"""

import json
import os
import threading
from decimal import Decimal

from tests.helpers.live_gemini_acceptance import (
    INPUT_RATE,
    OUTPUT_RATE,
    LiveGeminiProvider,
    fingerprint,
)


class Step09cLiveProvider(LiveGeminiProvider):
    COUNT_CALL_LIMIT = 144

    def __init__(self, evidence):
        if os.environ.get("STEP09C_LIVE_AUTHORITY") != "20261226-12calls-0.10usd":
            raise RuntimeError("Missing separate 09-C authority")
        evidence.mkdir(parents=True, exist_ok=True)
        marker = evidence / "09c-authorization-started.json"
        with marker.open("x", encoding="utf8") as stream:
            json.dump({"call_cap": 12, "reserved_cap_usd": "0.10"}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        super().__init__(evidence)
        self.reserved = Decimal(0)
        self.batch_guard = threading.Lock()

    def forward(self, path, body):
        with self.batch_guard:
            return self._forward(path, body)

    def _forward(self, path, body):
        generation = path.endswith("/chat/completions")
        if generation:
            if len(self.calls) >= 12:
                raise ValueError("09-C generation cap exhausted")
            # Parent validates payload, count identity and per-call limit again.
            from agent_contracts.model_contracts import ModelMessage
            from agent_runtime.llm.adapters.gemini_tokens import text_count_payload

            messages = [ModelMessage.model_validate(m) for m in body["messages"]]
            measured = self.counts[fingerprint(text_count_payload(messages, body["model"]))]
            maximum = measured * INPUT_RATE + body["max_tokens"] * OUTPUT_RATE
            if self.reserved + maximum > Decimal("0.10"):
                raise ValueError("09-C cumulative conservative reservation exhausted")
            self.journal = self.evidence / f"generation-{len(self.calls) + 1:02d}-consumed.json"
            self.reserved += maximum
        result = super().forward(path, body)
        if generation:
            index = len(self.calls)
            response = self.evidence / "provider-response.json"
            if response.exists():
                response.replace(self.evidence / f"provider-response-{index:02d}.json")
            self.summary.update(
                generation_calls=index,
                cumulative_reserved_max_usd=str(self.reserved),
            )
            self.write_summary()
        return result
