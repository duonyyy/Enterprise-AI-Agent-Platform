"""Existing E5 identity shared by retrieval and offline text preparation."""

from typing import Final

EMBEDDING_MODEL: Final = "intfloat/multilingual-e5-small"
EMBEDDING_REVISION: Final = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
EMBEDDING_DIMENSIONS: Final = 384
MAX_EMBEDDING_TOKENS: Final = 512
MAX_EMBEDDING_BATCH: Final = 32
MAX_TEXT_BYTES: Final = 32_768
