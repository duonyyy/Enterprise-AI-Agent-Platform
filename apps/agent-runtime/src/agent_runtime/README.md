# Agent Runtime

Runtime tiếp nhận run, cung cấp lịch sử/SSE và kết quả; `apps/jobs-worker` nhận job và thực thi bằng LangGraph. Đây là bản đồ source hiện tại, không phải chứng nhận môi trường production đã được nghiệm thu.

## Luồng đang được triển khai

```mermaid
flowchart LR
    Client[Studio / Client] --> API[Run API]
    API --> PG[(PostgreSQL: run, job, event)]
    API --> Objects[(S3-compatible object store)]
    PG --> Worker[jobs-worker]
    Worker --> Facade[execution_api.py]
    Facade --> Graph[LangGraph executor]
    Graph --> Gateway[Model Gateway]
    Graph --> Checkpoints[PostgreSQL checkpoints]
    Gateway --> Receipts[Durable response receipts]
    Graph --> Finalizer[ResultFinalizer]
    Finalizer --> PG
    Finalizer --> Objects
    PG --> SSE[History / SSE]
    SSE --> Client
```

1. [main.py](main.py) quản lý tài nguyên object store, Model Gateway, session verifier và database trong lifespan.
2. [api/runs.py](api/runs.py) gọi các application service để tiếp nhận, đọc, hủy và lấy kết quả run. Admission lưu dữ liệu bền vững và kiểm tra idempotency; HTTP `202` không có nghĩa đã chạy xong.
3. [JobWorker.from_environment](../../../jobs-worker/src/jobs_worker/worker.py) chỉ gắn executor khi `RUN_WORKER_EXECUTION_ENABLED` được bật và cấu hình hợp lệ. Khi tắt, worker không tự nhận RUN để tạo kết quả giả.
4. [execution_api.py](execution_api.py) là facade composition của worker: `ReceiptWorkerExecutor` nối Model Gateway, object store, checkpoint saver và result finalizer.
5. [engines/langgraph/graph.py](engines/langgraph/graph.py) chạy `prepare_context → generate_answer → finalize_result`. [graph_executor.py](application/execution/graph_executor.py) giám sát lease, quyền và kết quả.
6. [ResultFinalizer](application/execution/result_finalizer.py) đối soát receipt và kích hoạt kết quả qua giao dịch cuối. Đến graph END chưa đủ để kết luận thành công.

## Các điểm vào HTTP

| Route | Chủ sở hữu |
| --- | --- |
| `POST /v1/runs` | Admission, dữ liệu đầu vào và chống tạo trùng |
| `GET /v1/runs/{run_id}` | Metadata và quyền vận hành |
| `POST /v1/runs/{run_id}/cancel` | Hủy theo vòng đời và quyền hiện hành |
| `GET /v1/runs/{run_id}/result` | Nội dung kết quả, kiểm tra người tạo và retention |
| `GET /v1/runs/{run_id}/history` | Lịch sử sự kiện |
| `GET /v1/runs/{run_id}/events` | SSE, tái kiểm tra quyền trong khi stream |
| `/health`, `/health/live`, `/health/ready`, `/health/deep` | Health probes |

Route nội bộ `/internal/v1/runs/{run_id}/resume` còn tồn tại nhưng service từ chối theo RD-09; không coi đây là tính năng resume approval đã hoàn thiện. Xem hợp đồng phiên bản trong [OpenAPI contracts](../../../../contracts/openapi/) khi tích hợp client.

## Bản đồ module

| Module | Vai trò |
| --- | --- |
| [api](api/README.md), [application](application/README.md) | HTTP, admission, dữ liệu, sự kiện, cancellation và kết quả |
| [engines](engines/README.md) | LangGraph và chuẩn bị context cho lát cắt fixed_plan |
| [persistence](persistence/README.md) | PostgreSQL/RLS, checkpoint, object store và repository |
| [llm](llm/README.md) | Model Gateway, budget, usage, HTTP adapter và receipt |
| [knowledge](knowledge/README.md) | E5/Qdrant, hybrid retrieval và kiểm tra nguồn |
| [tools](tools/README.md), [skills](skills/README.md), [mcp](mcp/README.md) | Các boundary riêng; sự tồn tại của module không chứng minh đã nối vào graph |
| [context](context/README.md), [safety](safety/README.md), [observability](observability/README.md) | Reliability, guardrails và tracing |
| [LEGACY_COMPATIBILITY.md](LEGACY_COMPATIBILITY.md) | Phân biệt helper học tập cũ với luồng chạy thật |

## Phạm vi và giới hạn

- Graph hiện hỗ trợ single-turn `fixed_plan`. Validator từ chối tool/skill/knowledge/workflow references, approval policy và attachments chưa được hỗ trợ trong lát cắt này. Kho Knowledge có ingestion riêng ở worker; chưa đồng nghĩa graph đã dùng RAG.
- Model Gateway có HTTP generation/streaming tương thích OpenAI Chat và E5 offline. Chỉ các route được cấu hình phía server và được cấp quyền mới được dùng; không mặc định mọi provider đã được hỗ trợ.
- Quyền được kiểm tra bằng token, phiên cha và membership hiện hành. Database dùng context RLS trong transaction; token hợp lệ không thay thế kiểm tra thu hồi quyền.
- Input/output, checkpoint và response receipt có owner riêng. Quyền xem metadata không tự cấp quyền đọc nội dung; outcome mơ hồ không được tự dispatch lại.
- Các helper RAM trong tài liệu compatibility được giữ cho consumer cũ, không dùng làm durable execution backend.
- Không khẳng định tool loop, workflow tổng quát hoặc memory dài hạn đã nối vào execution chỉ dựa trên tên thư mục.

## Phát triển và kiểm chứng

Bootstrap và các biến cấu hình ở [CONTRIBUTING.md](../../../../CONTRIBUTING.md), [.env.example](../../../../.env.example) và [settings.py](settings.py). Chạy từ repository root sau khi đã cấu hình dịch vụ:

```powershell
uv run --all-packages --extra text-processing uvicorn agent_runtime.main:app --host 0.0.0.0 --port 8001
uv run --all-packages --extra text-processing pytest apps/agent-runtime/tests tests/contract/test_step07d_contracts.py -q
```

Integration riêng cho checkpoint/execution nằm trong `tests/integration/test_langgraph_*.py`; receipt, cancel và phục hồi nằm trong các bộ Step 07-C/D. Chúng cần fixture PostgreSQL/Redis/MinIO và tài nguyên phù hợp. Xem hướng dẫn CI trong CONTRIBUTING trước khi chạy bộ đầy đủ. Kết quả PASS phải gắn với lệnh, commit và môi trường thực chạy; không tái sử dụng số test từ README cũ.
