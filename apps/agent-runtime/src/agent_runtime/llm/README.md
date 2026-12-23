# Model Gateway

Model Gateway là boundary dùng chung cho generation, streaming và embeddings. Luồng production được ghép tại [composition.py](composition.py), không nhận URL/secret tùy ý từ request hoặc model output.

| Thành phần | Trách nhiệm |
| --- | --- |
| [ports.py](ports.py), [errors.py](errors.py) | Interface và lỗi chuẩn hóa |
| [profile.py](profile.py) | Token/context admission theo profile đã xác thực |
| [authority.py](authority.py), [secrets.py](secrets.py) | Binding, quyền hiện hành và secret scoped |
| [budget.py](budget.py), [budget_ledger.py](budget_ledger.py) | Envelope, reservation, usage và reconciliation PostgreSQL |
| [gateway.py](gateway.py) | Điều phối admission, dispatch và settlement |
| [adapters/http_provider.py](adapters/http_provider.py) | HTTP generation/streaming tương thích OpenAI Chat |
| [adapters/egress.py](adapters/egress.py) | Chính sách endpoint và transport kiểm soát egress |
| [embedding_adapter.py](embedding_adapter.py) | E5 offline, prefix/shape/normalization |
| [response_receipt.py](response_receipt.py) | Receipt phản hồi phục vụ phục hồi outcome |

Composition hiện nhận adapter `openai-chat` và `e5`. Tên provider trong contract không chứng minh đã có adapter riêng cho mọi hãng. E5 yêu cầu snapshot được provision offline; provider thật cần route, pricing, quyền, secret và hạn mức đã cấu hình. Không fallback âm thầm sang dữ liệu giả khi thiếu backend.

Attempt đã dispatch có outcome mơ hồ phải được đối soát theo receipt/lease/fence; không retry mù. Worker nối gateway với response store và session factory qua [execution_api.py](../execution_api.py).

Contract tests: `tests/contract/test_model_gateway_adapters.py`, `test_model_gateway_resilience_policy.py`, `test_model_gateway_review_regressions.py`. Integration pipeline/security, outage và live provider có gate riêng. Xem [README runtime](../README.md) và CONTRIBUTING; không suy kết quả live từ unit test hoặc provider giả lập trong fixture.
