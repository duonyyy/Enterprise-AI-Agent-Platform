"""Build-only Transformers initialization, retaining its exact backend state.

The offline runner uses the same tokenizers engine with this complete serialized
state. It never approximates raw tokenizer.json or imports the model framework.
"""

import hashlib
import json
import sys
from importlib.metadata import version
from pathlib import Path

sys.path.insert(0, "/opt/text/code")
from jobs_worker.knowledge.text_adapters import TOKENIZER_ASSETS, LocalE5Tokenizer
from platform_common.e5_identity import EMBEDDING_REVISION

tokenizer = LocalE5Tokenizer(Path("/opt/text/assets") / EMBEDDING_REVISION, immutable_snapshot=True)
target = Path("/opt/text/e5-backend.json")
target.write_text(tokenizer._tokenizer.to_str(), encoding="utf-8")
Path("/opt/text/e5-backend-source.json").write_text(
    json.dumps(
        {
            "revision": EMBEDDING_REVISION,
            "source_assets": {k: v[1] for k, v in TOKENIZER_ASSETS.items()},
            "transformers": version("transformers"),
            "tokenizers": version("tokenizers"),
            "backend_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
        },
        sort_keys=True,
    )
)
