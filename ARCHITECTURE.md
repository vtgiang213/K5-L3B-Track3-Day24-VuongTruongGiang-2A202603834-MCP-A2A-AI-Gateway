# Architecture Record · Day 24 · Track 3

Tài liệu mô tả kiến trúc thực tế của hệ multi-agent trong `src/student_agent/workflow.py` và hạ tầng độ bền trong `src/student_agent/resilience.py`.

## 1. System overview

Luồng xử lý một khiếu nại từ `inputs/<case_id>.json`:

```text
inputs/<case_id>.json
   │
   ▼
Coordinator (_investigate)
   ├── task_assigned ──► order-agent (get_order, get_order_items)
   ├── task_assigned ──► refund-agent (get_refunds)        [nếu đơn canceled/unavailable]
   ├── task_assigned ──► shipment-agent (get_shipment)     [nếu lời khách có từ khoá giao hàng]
   ├── task_assigned ──► payment-agent (get_payments)      [các trường hợp thanh toán]
   └── task_assigned ──► policy-agent (get_policy)         [lấy luật theo topic]
                             │
                             ▼ (tất cả đi qua ResilientGateway)
                       MCP Evidence Gateway (day24 mock-server)
                             │
                             ▼ (evidence + evidence_ref + handoff)
                       Verifier (Investigation.verify)
                             │
                             ▼
            outputs/<case_id>.json + traces/trace.jsonl
```

## 2. Agent ownership

| Actor | Input | Trách nhiệm | Output/handoff |
| --- | --- | --- | --- |
| Coordinator | `case` (`case_id`, `referenced_order_ids`, `customer_message`, `received_at`) | Kiểm tra `order_id` hợp lệ, điều phối specialist theo trạng thái đơn và nội dung khiếu nại, tổng hợp bản nháp kết luận | Giao việc (`task_assigned`), nhận kết quả và chuyển cho `verifier` |
| Order/item | `order_id` | Gọi `get_order` và `get_order_items`; ghi nhận `order_ids`, `item_ids`, `seller_ids` | `handoff` (`EVIDENCE_READY` hoặc `SOURCE_NOT_FOUND` nếu `found=false`) |
| Payment | `order_id` | Gọi `get_payments`; lọc các giao dịch `captured`, phát hiện trừ tiền trùng (`duplicate_charge`), thu thừa (`payment_mismatch`), trả nhiều phần (`valid_split_payment`) | `handoff` kèm `payment_references` và `evidence_ref` |
| Shipment | `order_id` | Gọi `get_shipment`; đối chiếu `delivered_at` với `order_delivered_customer_date` và `order_estimated_delivery_date`, kiểm tra `handed_to_carrier_at` so với `shipping_limit_date` | `handoff` kèm `shipment_ids` và `evidence_ref` |
| Refund | `order_id` | Gọi `get_refunds`; kiểm tra trạng thái hoàn tiền (`failed`, `pending` trong SLA) hoặc tổng tiền đã thu của đơn `canceled`/`unavailable` | `handoff` kèm `refund_id`, `payment_references` và `evidence_ref` |
| Policy | `topic` (`payments`, `refund`, `refund_sla`, `late_delivery`, `data_sources`) | Gọi `get_policy(topic)` để lấy quy tắc nghiệp vụ chính thức từ gateway | `handoff` kèm dữ liệu chính sách và `evidence_ref` |
| Verifier | Output nháp + danh sách `refs`, `entities`, `refund_ids` đã thu thập | Kiểm tra chéo bất biến trước khi xuất kết quả; hạ cấp thành `insufficient_evidence` nếu vi phạm | `verification_completed` (`PASS` hoặc mã lỗi `UNVERIFIED_*` / `INVALID_*`) |

Mỗi specialist agent chỉ gọi đúng các tool thuộc miền của mình thông qua `Investigation.consult(...)`; `coordinator` và `verifier` không gọi MCP tool trực tiếp.

## 3. Giao tiếp giữa các agent

- **Message envelope & correlation**: Mọi lời gọi specialist đi qua `Investigation.consult(agent, task, tool, **arguments)` gắn chặt với `self.case_id`.
- **Trình tự trace**: `coordinator` phát `task_assigned` (`target=agent`, `decision_code=task`) → agent gọi `gateway.call(tool, case_id=self.case_id, ...)` và phát `tool_result_consumed` kèm `evidence_refs=[ref]` → agent phát `handoff` (`target="coordinator"`, `decision_code="EVIDENCE_READY"` hoặc `"SOURCE_NOT_FOUND"`).
- **Tránh vòng lặp & timeout**: Luồng điều phối là DAG tuyến tính theo từng nhánh (`_refund_decision`, `_delivery_decision`, `_payment_decision`), không có vòng lặp giữa các agent. Mỗi lời gọi MCP có `call_timeout=60.0` giây trong `RetryPolicy`.

## 4. Evidence lifecycle

1. Mọi dữ liệu bên ngoài đều lấy qua `ResilientGateway.call(...)` (kiểm tra contract `day24-mcp-evidence-v1` ở tầng `mcp_client.py`).
2. Mỗi kết quả hợp lệ trả về `evidence_ref` từ server; `Investigation.consult` lưu `ref` vào `self.refs` và emit ngay sự kiện `tool_result_consumed` với `evidence_refs=[ref]`.
3. Các entity (`order_ids`, `item_ids`, `seller_ids`, `payment_references`, `shipment_ids`, `refund_ids`) chỉ được ghi nhận từ dữ liệu MCP đã nhận, không lấy từ lời khai của khách.
4. `idempotency_key(case_id, tool, args)` chứa `case_id` và `ResilientGateway.forget_case(case_id)` xoá cache sau khi xong case, đảm bảo evidence không bao giờ bị dùng chéo giữa các case.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`) | Hết lần retry thì `GatewayError(transient)`, case ra `insufficient_evidence` (`fallback.py`) | `verification_completed`, `FALLBACK_TOOL_TRANSIENT` |
| Not found | Không: cache âm theo idempotency key | Trả `data.found=false` (khi là entity thuộc case) hoặc `GatewayError(not_found)` | `handoff` `SOURCE_NOT_FOUND` hoặc `FALLBACK_TOOL_NOT_FOUND` |
| Response sai evidence contract | Không | Fallback, không dùng dữ liệu đó | `FALLBACK_TOOL_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc (bản hiện tại chạy 100% rules-only, không dùng LLM) | Không trace prompt |
| Source conflict | Không retry; gọi `get_policy(topic="data_sources")` để phân xử | Ghi nhận vào `data_conflicts`; nếu `selected_source` là `shipment` theo policy thì tiếp tục dùng nguồn ưu tiên, nếu không xác định được nguồn chuẩn thì hạ cấp `insufficient_evidence` (`UNRESOLVED_DELIVERY_CONFLICT`) | `tool_result_consumed` (`get_policy`), `verification_completed` |
| Invalid specialist result | Không | `Investigation.verify()` từ chối output nháp và chuyển thành `insufficient_evidence` (`recommended_refund_brl=0`, `confidence=0.2`) | `verification_completed` với `UNVERIFIED_EVIDENCE`, `UNVERIFIED_ENTITIES`, `INVALID_REFUND`, `INVALID_STATUS`, hoặc `INVALID_CONFIDENCE` |

Kiểm thử offline: `day24 simulate` và `pytest -q` (xem `docs/resilience.md`).

Retry luôn có giới hạn (`max_attempts=3`) và idempotent. Không chuyển missing evidence thành dữ liệu phỏng đoán.

## 6. Verification invariants

Trước khi finalize mỗi case, `Investigation.verify()` kiểm tra các bất biến sau:
- **Evidence ownership**: `output["evidence_refs"]` phải là tập con của `self.refs` đã nhận từ MCP trong chính case đó (`UNVERIFIED_EVIDENCE`).
- **Entity scope**: Mọi ID trong `affected_entities` phải thuộc tập entity đã ghi nhận từ MCP (`UNVERIFIED_ENTITIES`).
- **Money totals & refund linkage**: `recommended_refund_brl` phải bằng tổng `amount_brl` của `refund_lines`, mọi dòng phải có `amount_brl > 0` và `entity_id` thuộc `order_ids ∪ payment_references ∪ refund_ids` (`INVALID_REFUND`).
- **Status/action consistency**: Nếu `case_status != "action_required"` thì tổng tiền hoàn phải bằng `0`; nếu `case_status == "action_required"` thì `resolution_actions` không được rỗng (`INVALID_STATUS`).
- **Confidence bounds**: `0 <= confidence <= 1`, và nếu `primary_issue == "insufficient_evidence"` thì `confidence <= 0.3` và `case_status == "needs_investigation"` (`INVALID_CONFIDENCE`).

## 7. Reproducibility

- **Chế độ suy luận**: Rules-only (`src/student_agent/workflow.py`, không gọi LLM ngoài), `Decimal` làm tròn `ROUND_HALF_UP` tới `0.01` BRL.
- **Cài đặt & môi trường**: Python 3.11+, cài bằng `pip install -e ".[dev]"` trong `.venv`; cấu hình qua `.env` (`MCP_API_KEY`, `MCP_ENDPOINT`).
- **Lệnh chạy tái lập**:
  - Server không lỗi: `day24 mock-server` (mặc định `--fault-rate 0`).
  - Chạy bộ 100 case: `day24 run --note "final"` và `day24 validate`.
  - Đóng gói & kiểm tra: `day24 package` và `day24 verify --mssv 2A202603834`.
