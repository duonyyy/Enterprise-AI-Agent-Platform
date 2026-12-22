# Application services

Application service điều phối nghiệp vụ runtime; router chuyển HTTP sang service, còn repository quản lý persistence. Worker dùng facade [execution_api.py](../execution_api.py) để gắn tài nguyên theo scope đã cấu hình.

| Thành phần | Chủ sở hữu |
| --- | --- |
| [run_admission_service.py](run_admission_service.py) | Admission, idempotency và tiếp nhận job; resume approval hiện bị vô hiệu theo RD-09 |
| [run_data_service.py](run_data_service.py) | Input và hội thoại qua object store/persistence |
| [run_event_service.py](run_event_service.py) | History/SSE, metadata an toàn và quyền hiện hành |
| [run_lifecycle_service.py](run_lifecycle_service.py) | Cancel, expiry và điều phối vòng đời |
| [run_result_service.py](run_result_service.py) | Đọc/kích hoạt kết quả, người tạo và retention |
| [execution/state_owner.py](execution/state_owner.py) | Quyền và chuyển trạng thái dưới lease/fence |
| [execution/graph_executor.py](execution/graph_executor.py) | Điều phối LangGraph, kiểm tra quyền và giám sát execution |
| [execution/model_adapter.py](execution/model_adapter.py) | Nối model execution với gateway/receipt |
| [execution/result_finalizer.py](execution/result_finalizer.py) | Đối soát và hoàn tất kết quả bền vững |

Luồng thực thi dùng [engines/langgraph](../engines/README.md) và [persistence](../persistence/README.md). Không dùng `state_graph.py`, `approval_manager.py` hay `outbox_dispatcher.py` làm backend production: đây là các helper tương thích được ghi rõ trong [LEGACY_COMPATIBILITY.md](../LEGACY_COMPATIBILITY.md).

Xem [README runtime](../README.md) cho giới hạn fixed_plan và hướng dẫn kiểm chứng. Thành công chỉ được công bố sau khi kết quả và trạng thái cuối đã được xác nhận bền vững.
