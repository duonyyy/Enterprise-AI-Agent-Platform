# `context/` — Pure Context Planner và các helper reliability hiện có

> **Trạng thái** R1-C và R2 có đường chạy riêng trong Runtime. R1-C mặc định bật cho route text đủ điều kiện. R2 mặc định tắt.
> **Mã nguồn đã rà soát:** [`context/circuit_breaker.py`](circuit_breaker.py), [`context/fallback_ladder.py`](fallback_ladder.py), [`context/semantic_cache.py`](semantic_cache.py), [`context/__init__.py`](__init__.py)  
> **Tài liệu SPEC liên quan:** [`SPEC-MEMORY-001.md`](../../../../../docs/04-module-specs/memory/SPEC-MEMORY-001.md), [`FINOPS_GPU_CALCULATOR.md`](../../../../../docs/08-operations/FINOPS_GPU_CALCULATOR.md)

---

## Chạy R1 và R2 bằng Qwen local

Từ thư mục gốc, dùng PowerShell 7 với Docker Desktop, môi trường Python `.venv`,
image MinIO theo CONTRIBUTING và Ollama đã có đúng `qwen2.5:3b` theo digest
trong [fixture](../../../../../tests/helpers/qwen_context.py).

```powershell
pwsh -NoProfile -File scripts/acceptance/local-qwen-context.ps1
```

Script dùng Ollama tại `127.0.0.1:11537`, tự khởi động nếu cần và chỉ dừng
tiến trình do script mở. Ba ca dùng PostgreSQL, Redis, MinIO có versioning và dữ liệu
thử cô lập. Script không tải model, sửa `.env` hay cấu hình workspace Studio.
Worker đọc input từ MinIO, chạy LangGraph, gọi Qwen qua Model Gateway theo
giao thức OpenAI và ghi kết quả. Hai lượt sinh phải hoàn tất và mỗi lượt có đúng
một reservation đã quyết toán. Ca thứ ba dùng cùng nguồn R2 nhưng giảm cửa sổ
từ 4.900 xuống 4.400 token. Worker phải ghi `context_budget_exceeded` vào run
và dừng trước khi đặt ngân sách hay gọi model.

- **R1-C** dùng `TextContextRoutes` cho câu hỏi một lượt. Policy, chỉ dẫn Agent và
  input đều bắt buộc. Planner thuần còn hỗ trợ chọn nguyên nhóm optional.
- **R2** dùng `KnowledgeCompaction` cho Document QA. Bài chạy cấp ba đoạn thử
  qua reader kiểm soát, giữ nguyên hai đoạn cuối và chỉ cho trích một vùng ở
  đoạn đầu. Trước khi gửi, bài chạy kiểm checkpoint đã kích hoạt, nội dung
  trích nguyên văn và ID của cả ba nguồn. Ledger hiện ghi câu hỏi làm mục tiêu.
  Ràng buộc, lỗi và bước tiếp theo trong ví dụ nằm trong vùng nguồn đã đánh dấu.
  Chưa có luồng tự nhận dạng các thông tin này trong lịch sử chat.
- Số trước và sau nén là cận trên UTF-8 của toàn request. Số input/output
  do Qwen báo riêng. Profile local chỉ dùng với template và tokenizer đã ghim.
  Thử nghiệm này chưa kiểm upload, E5, tìm kiếm thực hay giao diện Studio.

Khi tắt kích hoạt mới bằng `RUN_KNOWLEDGE_COMPACTION_ENABLED=false`, vẫn
giữ reader, khóa cũ và route đã ghim cho những run có artifact đang hoạt động.

## MC-CORE-001 R1-B — ContextPlanner thuần

Luồng thư viện nội bộ:

```python
from agent_runtime.context.planning.boundary import snapshot_from_dto, to_contract
from agent_runtime.context.planning.planner import ContextPlanner

snapshot = snapshot_from_dto(request_dto)  # R1-A DTO, trusted backend-resolved sources
outcome = ContextPlanner().plan(snapshot, local_renderer_counter)
contract = to_contract(outcome)  # ContextBuildResult hoặc ContextBuildError v1.0
```

Phần R1-B nằm gọn trong ba file chính của `planning/`:

```text
planning/
├── models.py    # Kiểu bất biến, port counter và lỗi
├── planner.py   # Validate, tính budget, chọn nhóm
└── boundary.py  # Chuyển DTO R1-A ↔ domain
```

`planning/boundary.py` tái kiểm cấu trúc DTO và copy sang dataclasses frozen/slots cùng tuple;
không giữ alias đến các list trong DTO. R1-A validation/resource loading nằm tại
boundary, bên ngoài `ContextPlanner.plan`. Structural errors tại ingress vẫn là
Pydantic ValidationError; không tạo request UUID giả cho payload sai. Planner trả
`ContextFailure` cho semantic/budget/counting failures của snapshot hợp lệ cấu trúc.

`planning/planner.py` chứa các hàm kiểm ID/order, group, completed call/result pairing,
C-11 UTF-8 byte caps, allowance và provenance của measurement. `ContextPlanner` đo
toàn bộ mandatory candidate, thử optional groups theo `(priority, first_order)`,
giữ thứ tự render gốc và không cắt text. `planning/models.py` chứa immutable domain
values, port counter và lỗi; result/error không giữ prompt text.

Core nhận các cặp tool call/result tuần tự: mỗi call phải có result đúng ref/group
trước call tiếp theo. Dữ liệu không mang tool-call ref có thể xen giữa một cặp;
parallel/overlapping calls bị từ chối trước counter vì cần protocol riêng ở bước sau.

`models.LocalRendererCounter` phải render/count toàn bộ candidate, gồm declarations,
wrappers và output settings, hoàn toàn local/deterministic. Chưa có production
adapter/tokenizer trong R1-B. Adapter dùng `None` hoặc `CounterUnsupportedError` khi
không đo an toàn được; planner không retry. Unexpected programming exceptions vẫn
propagate, không bị đổi thành một plan thành công. Test counters chỉ ở fixtures.

Scope/provenance không tự cấp quyền; profile label và measurement basis không chứng
minh provider qualification. `test_exact` chỉ cho profile test. Profile test không
được dùng để gọi production. Runtime kiểm quyền và Gateway kiểm lại ngân sách
trước khi gửi. Planner thuần không tự gọi Tool, cache hoặc memory.

Kiểm thư viện: `uv run --locked pytest -q tests/unit/context tests/contract/context/test_planning.py`.

## 1. Mục đích

Package `context/` hiện chứa **Tam giác độ tin cậy** (Reliability Triangle - Track 2 Day 25) của nền tảng: một bộ ngắt mạch 3 pha (Circuit Breaker) ngăn chặn sự cố sụp đổ dây chuyền, một thang dự phòng 5 tầng (Fallback Ladder) kèm cơ chế kiểm soát chất lượng đầu ra đảm bảo hệ thống suy thoái êm dịu (graceful degradation), và một bộ đệm vector ngữ nghĩa (Semantic Vector Cache) phản hồi câu hỏi dưới một mili-giây với chi phí gọi mô hình bằng 0.

---

## 2. Trách nhiệm & Phạm vi không thuộc về module (Non-goals)

**Trách nhiệm của module:**
- Ngắt nhanh (fast-fail) các lệnh gọi tới dịch vụ downstream không khỏe mạnh thông qua cơ chế ngắt mạch 3 pha (`CLOSED`, `OPEN`, `HALF_OPEN`).
- Tính toán thời gian chờ lũy thừa ngẫu nhiên hoàn toàn (Full Jitter Exponential Backoff).
- Thực thi chuyển tầng dự phòng tuần tự qua các cấp mô hình/nhà cung cấp với cơ chế tự động thẩm định chất lượng đầu ra.
- Đối sánh bộ đệm ngữ nghĩa bằng khoảng cách Cosine trên tần suất từ (ngưỡng mặc định 90%) kèm cơ chế loại bỏ FIFO và thời hạn hiệu lực (TTL).

**Phạm vi không thuộc về module:**
- Bộ nhớ hội thoại dài hạn hoặc hồ sơ cá nhân của người dùng xuyên suốt các lần chạy (được giao cho `memory/`).
- Lưu trữ vector chính hoặc embeddings cho hệ thống RAG (được giao cho `knowledge/`).
- Quản lý API key nhà cung cấp hoặc kết nối mạng trực tiếp tới model (được giao cho `llm/`).

---

## 3. Trạng thái triển khai

| Khả năng | Trạng thái | Bằng chứng mã nguồn |
|---|---|---|
| Bộ ngắt mạch 3 pha (Circuit Breaker) | `IMPLEMENTED` | [`context/circuit_breaker.py::CircuitBreaker`](circuit_breaker.py#L23) |
| Chờ lũy thừa ngẫu nhiên (Full Jitter Backoff) | `IMPLEMENTED` | [`context/circuit_breaker.py::CircuitBreaker.compute_backoff`](circuit_breaker.py#L80) |
| Thang dự phòng 5 tầng (Fallback Ladder) | `IMPLEMENTED` | [`context/fallback_ladder.py::FallbackLadder`](fallback_ladder.py#L14) |
| Kiểm soát chất lượng đầu ra | `IMPLEMENTED` | [`context/fallback_ladder.py::FallbackLadder`](fallback_ladder.py#L33) |
| Bộ đệm vector ngữ nghĩa (Semantic Cache) | `IMPLEMENTED` | [`context/semantic_cache.py::SemanticVectorCache`](semantic_cache.py#L12) |
| Chọn context trong ngân sách token | `PURE_CORE` | `ContextPlanner` và port local counter; không rendering/provider integration hoặc compaction |

---

## 4. Sơ đồ File và Ký hiệu (Symbol Map)

| Tệp tin | Ký hiệu (Symbol) | Trách nhiệm |
|---|---|---|
| [`circuit_breaker.py`](circuit_breaker.py) | `CircuitState` | Enum trạng thái ngắt mạch: `CLOSED`, `OPEN`, `HALF_OPEN`. |
| [`circuit_breaker.py`](circuit_breaker.py) | `CircuitBreakerOpenException` | Ngoại lệ ném ra khi cố gắng thực thi lệnh gọi trên một mạch đang mở (`OPEN`). |
| [`circuit_breaker.py`](circuit_breaker.py) | `CircuitBreaker` | Theo dõi ngưỡng lỗi và cửa sổ thời gian hồi phục để ngắt nhanh các cuộc gọi trong < 0.1ms. |
| [`fallback_ladder.py`](fallback_ladder.py) | `FallbackLadder` | Lặp tuần tự qua các hàm của từng tầng cho đến khi kết quả vượt qua hàm callback thẩm định chất lượng. |
| [`fallback_ladder.py`](fallback_ladder.py) | `QualityGuardrailFailed` | Ngoại lệ ném ra khi kết quả của tầng không đạt ngưỡng chất lượng hoặc tính trung thực (faithfulness). |
| [`semantic_cache.py`](semantic_cache.py) | `SemanticVectorCache` | Vectorizer tần suất từ và đối sánh độ tương đồng Cosine trong bộ nhớ RAM kèm cơ chế hết hạn TTL. |

---

## 5. Giao diện công khai & Hợp đồng dữ liệu (Interfaces & Contracts)

### Chữ ký các thành phần
```python
# 1. Bộ ngắt mạch (Circuit Breaker)
cb = CircuitBreaker(failure_threshold=3, recovery_time_seconds=4.0, half_open_success_threshold=2)
result = cb.call(func, *args, **kwargs)
delay = cb.compute_backoff(attempt=2, base_delay=0.5, max_delay=8.0)

# 2. Thang dự phòng (Fallback Ladder)
ladder = FallbackLadder(tiers=[("primary", fn1), ("secondary", fn2)], validator=quality_fn)
outcome = ladder.execute_with_fallback(*args, **kwargs)
# outcome: {"success": bool, "resolved_tier": str, "result": Any, "fallbacks_attempted": list}

# 3. Bộ đệm vector ngữ nghĩa (Semantic Vector Cache)
cache = SemanticVectorCache(similarity_threshold=0.90, max_entries=10000, ttl_seconds=86400.0)
answer, score, latency_ms = cache.lookup(query: str)
cache.store(query: str, response: str)
```

---

## 6. Luồng xử lý (Processing Flow)

### Thực thi qua Tam giác độ tin cậy
```mermaid
flowchart TD
    Query["Câu hỏi từ người dùng"] --> CacheCheck["SemanticVectorCache.lookup(query)"]
    CacheCheck -->|Cosine >= 0.90 & Chưa hết hạn| CacheHit["Trả về kết quả từ Cache (< 2ms, $0)"]
    
    CacheCheck -->|Cache Miss (Không thấy)| Ladder["FallbackLadder.execute_with_fallback()"]
    
    subgraph Thực thi các tầng qua Circuit Breaker
        Ladder --> Tier1["Tầng 1: Mô hình hiệu năng cao"]
        Tier1 --> CB1{"CircuitBreaker.call()"}
        CB1 -->|Mạch Mở / Lỗi| Tier2["Tầng 2: Mô hình tối ưu chi phí"]
        Tier2 --> CB2{"CircuitBreaker.call()"}
        CB2 -->|Mạch Mở / Lỗi| SafeDegrade["Thông báo suy thoái an toàn tất định"]
    end

    CB1 -->|Thành công & Đạt chất lượng| StoreCache["SemanticVectorCache.store(query, res)"]
    CB2 -->|Thành công & Đạt chất lượng| StoreCache
    StoreCache --> ReturnRes["Trả kết quả cho người dùng"]
```

---

## 7. Phụ thuộc & Tương tác liên module

- **Triển khai siêu nhẹ:** Hoạt động hoàn toàn bằng các module Python thuần `math`, `random`, `re`, `time`.
- **Luồng hiện hành:** Model Gateway được ghép tại `llm/composition.py` và gọi từ `application/execution/`. Không suy việc các helper reliability đã được nối vào mọi route chỉ từ sự tồn tại của module.

---

## 8. Ranh giới Bảo mật, Phân vùng Tenant & Chính sách

1. **Khoảng trống phân vùng Tenant trong Cache:** `SemanticVectorCache` hiện là một danh sách unpartitioned trong bộ nhớ RAM. Việc lưu cache câu hỏi giữa các tenant mà không phân vùng theo `workspace_id` có nguy cơ rò rỉ dữ liệu.
2. **Thực thi chất lượng:** `FallbackLadder` chủ động từ chối các kết quả ảo giác (hallucination) hoặc có độ trung thực thấp thông qua callback `validator` do đối tượng gọi cung cấp.

---

## 9. Trạng thái, Tác dụng phụ (Side Effects) & Khôi phục sự cố

- **Cam kết không sập hệ thống (Zero-Crash Guarantee):** `FallbackLadder.execute_with_fallback()` bắt toàn bộ các ngoại lệ và bảo đảm luôn giải quyết về tầng `"safe_deterministic_degradation"` với `"success": False` thay vì để sập luồng xử lý của tiến trình.
- **Tự động phục hồi trạng thái mạch:** Sau khi hết thời gian `recovery_time_seconds`, `CircuitBreaker` chuyển sang trạng thái thăm dò `HALF_OPEN` để kiểm tra lại sức khỏe dịch vụ downstream.

---

## 10. Kiểm thử & Gỡ lỗi

### Các lệnh kiểm thử thực tế đã xác minh
```powershell
# Chạy bộ test hợp đồng Tam giác độ tin cậy
python -m pytest tests/contract/platform/test_cache_circuit_and_fallback.py -v
```
*Bằng chứng thực tế*: **4 passed in 0.14s**.

---

## 11. Các khoảng trống kỹ thuật & Nợ kỹ thuật (Known Gaps / Technical Debt)

- `INTEGRATION_GAP`: Cần kiểm chứng từng profile và nguồn Knowledge khi triển khai ngoài môi trường thử. Các helper reliability dưới đây không được planner dùng làm fallback hoặc bộ nhớ chuẩn.
- `CODE_GAP`: `SemanticVectorCache` chưa phân vùng các mục lưu đệm theo `tenant_id` và `workspace_id`.
- `CODE_GAP`: Phương thức `SemanticVectorCache._text_to_vector` sử dụng đếm tần suất từ đơn giản thay vì mô hình dense embeddings đa ngôn ngữ.

---

## 12. Tài liệu liên quan & Quy tắc bảo trì

- Mục lục gốc: [`agent_runtime/README.md`](../README.md)
- Đặc tả kiến trúc: [`SPEC-MEMORY-001.md`](../../../../../docs/04-module-specs/memory/SPEC-MEMORY-001.md)
- Hướng dẫn vận hành: [`FINOPS_GPU_CALCULATOR.md`](../../../../../docs/08-operations/FINOPS_GPU_CALCULATOR.md)
- Điều kiện cập nhật: Cập nhật tài liệu này khi chuyển các thành phần phục hồi sang package hạ tầng chuyên biệt hoặc triển khai logic quản lý token ngữ cảnh prompt.
