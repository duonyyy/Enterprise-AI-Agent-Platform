"""One newly approved UI generation; reuse pinned egress and durable dispatch guard."""

import json
import os
from pathlib import Path

from tests.helpers.live_gemini_acceptance import LiveGeminiProvider
from tests.helpers.step09c_ui_authority import AUTHORITY_ID, load_approval


class Step09cUiLiveProvider(LiveGeminiProvider):
    def __init__(self, evidence: Path):
        if os.environ.get("MODEL_LIVE_MAX_USD") != "0.02":
            raise RuntimeError("UI authority requires the exact approved 0.02 USD tariff cap")
        approval, marker = load_approval(Path(__file__).resolve().parents[2])
        with marker.open("x", encoding="utf8") as stream:
            json.dump(
                {
                    "authority_id": AUTHORITY_ID,
                    "approval": approval,
                    "generation_cap": 1,
                    "count_cap": 12,
                    "tariff_cap_usd": "0.02",
                },
                stream,
            )
            stream.flush()
            os.fsync(stream.fileno())
        # A fixed journal independent of the chosen evidence/attempt directory.
        super().__init__(
            evidence, journal=marker.with_name(f"{AUTHORITY_ID}.generation-consumed.json")
        )
