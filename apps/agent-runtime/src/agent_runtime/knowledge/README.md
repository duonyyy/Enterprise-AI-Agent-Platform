# Knowledge retrieval utilities

Đây là module retrieval của runtime. Admission/upload thuộc Control API; các consumer xử lý tài liệu thuộc `apps/jobs-worker`. Có ingestion worker không đồng nghĩa execution graph hiện đã hỗ trợ RAG.

| Thành phần | Vai trò |
| --- | --- |
| [embeddings.py](embeddings.py) | `intfloat/multilingual-e5-small`, snapshot offline, vector 384 chiều và prefix |
| [qdrant_index.py](qdrant_index.py) | Qdrant adapter, identity/payload có scope và kiểm tra phản hồi |
| [hybrid_retriever.py](hybrid_retriever.py) | Kết hợp dense retrieval với BM25/RRF và kiểm tra quyền |
| [retrieval_types.py](retrieval_types.py) | Scope, authorization, chunk và kết quả chuẩn hóa |
| [citation_verifier.py](citation_verifier.py) | Kiểm tra nguồn trích dẫn |
| [ingestion_quarantine.py](ingestion_quarantine.py) | Validation/quarantine theo contract |
| [hierarchical_chunker.py](hierarchical_chunker.py) | Helper chunking; kiểm tra consumer trước khi coi là pipeline đang chạy |

`feast_store.py` và `delta_audit_ledger.py` là helper học tập được giữ để tương thích, không phải kho RAM dự phòng cho production. Xem [LEGACY_COMPATIBILITY.md](../LEGACY_COMPATIBILITY.md).

Graph fixed_plan hiện từ chối knowledge references tại [engines/langgraph/context.py](../engines/langgraph/context.py). Việc nối retrieval vào hội thoại có nguồn cần triển khai và kiểm chứng riêng.

Contract checks nằm ở `tests/contract/knowledge/test_e5_retrieval.py` và `test_ingestion_quarantine.py`. E5/Qdrant thật dùng `tests/integration/knowledge/indexing/test_e5_embedding.py`, yêu cầu `E5_MODEL_SNAPSHOT` và cấu hình test thích hợp. Thiếu snapshot hoặc test bị skip phải ghi NOT_RUN; không coi kết quả contract là nghiệm thu model thật. Hướng dẫn tổng thể ở [README runtime](../README.md).
