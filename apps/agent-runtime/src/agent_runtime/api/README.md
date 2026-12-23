# Runtime HTTP API

[main.py](../main.py) đăng ký router health, runs và events. Router xác thực/validate request rồi gọi application service; không chạy đồ thị trong request handler.

| Route | File / service |
| --- | --- |
| `POST /v1/runs` | [runs.py](runs.py), `RunAdmissionService` |
| `GET /v1/runs/{run_id}` | [runs.py](runs.py), metadata theo scope/quyền |
| `POST /v1/runs/{run_id}/cancel` | [runs.py](runs.py), `RunLifecycleService` |
| `GET /v1/runs/{run_id}/result` | [runs.py](runs.py), `RunResultService` |
| `GET /v1/runs/{run_id}/history` | [events.py](events.py), `RunEventService` |
| `GET /v1/runs/{run_id}/events` | [events.py](events.py), SSE có tái kiểm tra quyền |
| `/health`, `/health/live`, `/health/ready`, `/health/deep` | [health.py](health.py) |

Admission yêu cầu `Idempotency-Key` và chỉ xác nhận queued sau khi lưu trạng thái cần thiết. Quyền đọc nội dung kết quả tách khỏi quyền xem metadata/vận hành; endpoint không được tự mở quyền dựa trên workspace ID của client.

Route `/internal/v1/runs/{run_id}/resume` vẫn có trong router, nhưng `RunAdmissionService.resume_run()` luôn từ chối cho tới khi proof approval bền vững được triển khai theo RD-09. Không dùng route này để hứa khả năng resume hiện tại.

Hợp đồng request/response chuẩn ở `contracts/openapi/`; các DTO ở `agent_contracts`. Xem [README runtime](../README.md) cho luồng worker, startup và kiểm chứng.
