# Runtime persistence

Module này sở hữu các adapter lưu trữ dùng bởi runtime và worker. Schema/migration chuẩn nằm ở `database/migrations/`; không thêm bảng hoặc sửa migration đã phát hành từ README này.

| Thành phần | Trách nhiệm |
| --- | --- |
| [database.py](database.py) | Async engine, session factory, transaction scoped RLS và đóng pool |
| [object_store.py](object_store.py) | Adapter S3-compatible cho nội dung bền vững |
| [checkpoint_saver.py](checkpoint_saver.py) | LangGraph PostgreSQL checkpoints, lease binding và thread ID |
| [checkpoint_crypto.py](checkpoint_crypto.py) | Bảo vệ dữ liệu checkpoint theo cơ chế hiện hữu |
| [execution_repository.py](execution_repository.py) | Trạng thái execution dưới quyền/lease hiện hành |
| [run_admission_repository.py](run_admission_repository.py) | Admission và idempotency |
| [run_data_repository.py](run_data_repository.py) | Input, hội thoại và retention |
| [run_event_repository.py](run_event_repository.py) | Lịch sử sự kiện có scope |
| [run_lifecycle_repository.py](run_lifecycle_repository.py) | Cancel, expiry và phục hồi vòng đời |
| [run_result_repository.py](run_result_repository.py) | Kết quả, kích hoạt và quyền đọc |

`scoped_session(tenant_id, workspace_id, user_id=None)` gọi helper RLS dùng chung `platform_common.rls.set_rls_context`. Các biến context có phạm vi transaction (`set_config(..., true)`); không dùng context từ payload model làm authority.

Checkpoint, nội dung object và metadata PostgreSQL là những boundary khác nhau. Backup/restore và lỗi ghi giữa chừng cần integration test; việc adapter import được không chứng minh dữ liệu khôi phục được. Xem [README runtime](../README.md) và CONTRIBUTING cho cách chạy fixture thật.
