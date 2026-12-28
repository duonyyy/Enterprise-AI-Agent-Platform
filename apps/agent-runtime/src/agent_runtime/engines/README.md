# Execution engine — LangGraph

Engine hiện có trong [langgraph/graph.py](langgraph/graph.py), dùng `langgraph.graph.StateGraph` và checkpointer được truyền từ composition.

```text
START → prepare_context → generate_answer → finalize_result → END
```

- [context.py](langgraph/context.py): kiểm tra fixed_plan single-turn, input và ngân sách context; từ chối các dependency chưa hỗ trợ.
- [state.py](langgraph/state.py): state và định danh model request ổn định.
- [graph.py](langgraph/graph.py): dựng graph, gọi model qua boundary được cung cấp và stage kết quả.
- [graph_executor.py](../application/execution/graph_executor.py): executor giám sát lease, quyền, cancellation và finalization.
- [checkpoint_saver.py](../persistence/checkpoint_saver.py): checkpoint PostgreSQL dùng trong composition của worker.

Graph END không đồng nghĩa run đã succeeded. [ResultFinalizer](../application/execution/result_finalizer.py) chịu trách nhiệm kích hoạt kết quả và giao dịch cuối. Không dùng `application/state_graph.py` làm bằng chứng LangGraph production; đó là helper tương thích cũ.

Các bộ kiểm chứng nằm ở `tests/integration/runtime/checkpoints/test_langgraph_persistence.py`, `test_langgraph_execution_data_real.py` và các bộ Step 07-C/D. Cần chạy với fixture thật để kết luận persistence/phục hồi; xem [README runtime](../README.md).
