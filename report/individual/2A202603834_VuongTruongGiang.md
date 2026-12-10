# Báo cáo Day 24 · Track 3 · Vương Trường Giang · 2A202603834

Fork: https://github.com/vtgiang213/K5-L3B-Track3-Day24-VuongTruongGiang-2A202603834-MCP-A2A-AI-Gateway

## 0. Dự đoán (viết và commit TRƯỚC khi chạy thí nghiệm)

Commit dự đoán: 54e9d71

| Điều kiện | Dự đoán `retries` | Dự đoán `fallback_cases` | Vì sao |
|---|---|---|---|
| `fault=0` | 0 | 0 | Server không tiêm lỗi (`--fault-rate 0`), tất cả ~371 request đều thành công ở lần thử đầu tiên. |
| `fault=0.05` | ~19–20 | 0 | Với ~371 request và `max_attempts=3`, kỳ vọng số retry là `371 * (0.05 + 0.05^2) ≈ 19.5`; xác suất lỗi cả 3 lần là `0.05^3 = 0.000125` (~0.046 case), nên retry che được hết lỗi. |
| `fault=0.2` | ~85–95 | ~3 | Với ~371 request và `max_attempts=3`, kỳ vọng số retry là `371 * (0.2 + 0.2^2) ≈ 89`; xác suất lỗi cả 3 lần là `0.2^3 = 0.008`, kỳ vọng `371 * 0.008 ≈ 2.97` case rơi vào fallback do `workflow.py` dùng `gateway.call()`. |

Sau khi chạy: dự đoán nào sai, sai vì cơ chế gì?

Cả 3 mức đều khớp rất sát với dự đoán:
- `fault=0`: thực tế `retries=0`, `fallback_cases=0` (khớp hoàn toàn).
- `fault=0.05`: thực tế `retries=14`, `fallback_cases=0` (thấp hơn mức kỳ vọng ~19.5 một chút do biến động ngẫu nhiên của phân phối nhị thức với `p=0.05` trên 371 request; vẫn không có case nào fallback).
- `fault=0.2`: thực tế `retries=96`, `fallback_cases=3` (sát ngưỡng dự đoán ~85–95 retry và ~3 fallback; lưu ý `requests` giảm từ 371 xuống 365 vì 3 case bị fallback sớm khi một tool fail cả 3 lần và không gọi các tool tiếp theo).

## 1. Thí nghiệm độ bền

Số lấy từ `results/runs.csv` (cột `note`, `requests`, `server_calls`, `retries`, `failures`,
`fallback_cases`).

| `note` | `workflow_sha` | `requests` | `server_calls` | `retries` | `failures` | `fallback_cases` |
|---|---|---|---|---|---|---|
| `fault=0` | `3745e7231503` | 371 | 371 | 0 | 0 | 0 |
| `fault=0.05` | `3745e7231503` | 371 | 385 | 14 | 0 | 0 |
| `fault=0.2` | `3745e7231503` | 365 | 461 | 96 | 3 | 3 |

Giải thích bằng số (nêu metric và điều kiện cho mọi so sánh):

- Retry che được lỗi tới mức `fault` nào? Với `max_attempts=3`, retry che được hoàn toàn lỗi ở `fault=0.05` (`retries=14`, `failures=0`, `fallback_cases=0`). Đến `fault=0.2`, dù đã retry 96 lần, vẫn có 3 request lỗi liên tiếp cả 3 lần thử (`failures=3`), khiến `fallback_cases=3`.
- Vì sao `server_calls` lớn hơn `requests` khi có lỗi, và lớn hơn bao nhiêu? Mỗi lần retry gửi thêm một request thực sự tới MCP server, nên `server_calls = requests + retries`: ở `fault=0` là `371 = 371 + 0` (chênh 0); ở `fault=0.05` là `385 = 371 + 14` (lớn hơn 14 lần gọi, tức +3.77%); ở `fault=0.2` là `461 = 365 + 96` (lớn hơn 96 lần gọi, tức +26.30%).
- Case nào bị fallback ở `fault=0.2`, và điều đó ảnh hưởng gì tới kết luận của case? 3 case bị fallback là `L3A_MOCK_018`, `L3A_MOCK_073`, và `L3A_MOCK_089` (cả 3 đều gặp lỗi `503 service unavailable` sau 3 lần thử). Khi `gateway.call()` raise `GatewayError`, CLI fallback ghi `primary_issue="insufficient_evidence"`, `case_status="needs_investigation"`, `confidence=0.2`, `recommended_refund_brl=0`, `evidence_refs=[]`, `cause_code="TOOL_TRANSIENT"` và `ESCALATE_TO_MANUAL_REVIEW` thay vì kết luận nghiệp vụ thật của đơn hàng.

## 2. Naive so với resilient (`day24 simulate`)

```text
scenario           naive   calls | resilient calls retry dedup llm           detail
-----------------------------------------------------------------------------------
happy_path         OK          4 | OK            4     0     0 -             
transient_timeout  CRASH       2 | OK            3     1     0 -             naive: TimeoutError: MCP tool get_payments timed out
server_503_twice   CRASH       1 | OK            4     2     0 -             naive: RuntimeError: MCP tool get_order failed: 503 service unavailable
hung_call          OK          2 | OK            3     1     0 -             
full_outage        CRASH       2 | FALLBACK      4     2     0 -             transient -> insufficient_evidence
not_found          CRASH       1 | FALLBACK      1     0     0 -             not_found -> insufficient_evidence
bad_response       CRASH       2 | FALLBACK      2     0     0 -             invalid_response -> insufficient_evidence
duplicate_calls    OK          5 | OK            2     0     3 -             
llm_primary_down   CRASH       1 | OK            1     0     0 secondary     naive: LLMError: overloaded
llm_bad_json       CRASH       1 | OK            1     0     0 secondary     naive: ValueError: no JSON object in response
llm_all_down       CRASH       1 | FALLBACK      1     0     0 rule_fallback LLM down -> rule
```

Một kịch bản naive crash hoặc gọi trùng, và cơ chế nào trong `resilience.py` sửa nó: Ở kịch bản `server_503_twice`, hệ `naive` bị **CRASH** ngay ở lần gọi thứ 1 (`RuntimeError: MCP tool get_order failed: 503 service unavailable`). Trong `resilience.py`, hàm `classify()` nhận diện chuỗi `"503"` / `"unavailable"` thuộc `ErrorKind.TRANSIENT`, từ đó `ResilientGateway` kích hoạt cơ chế **retry với exponential backoff + jitter** (`RetryPolicy`, `max_attempts=3`), thử lại 2 lần (`retry=2`, tổng `calls=4`) và hoàn thành `OK`. Ngoài ra ở `duplicate_calls`, `ResilientGateway` dùng `idempotency_key(case_id, tool_name, arguments)` để cache kết quả và gộp các lời gọi trùng (`dedup=3`), giảm `server_calls` từ 5 xuống còn 2.

## 3. Phân tích 3 case

Mỗi case: lời khách nói gì, agent nào gọi tool nào, `evidence_ref` nào, kết luận và confidence.

### 3.1 Một case `insufficient_evidence`

- **Case**: `L3A_MOCK_007`
- **Lời khách nói**: `"I paid for order 17730abfa8d9d28e57620c6e99043790 and never heard back. What happened?"`
- **Agent & tool đã gọi**: `coordinator` giao `LOOKUP_ORDER` cho `order-agent` gọi `get_order(order_id="17730abfa8d9d28e57620c6e99043790")`. Server trả `data.found = false` (bằng chứng của sự vắng mặt) kèm `evidence_ref`: `ev_MOCK_S5WGvVk-FDySfRmEDJCGwL2BeO1zianJ`, và `order-agent` handoff `SOURCE_NOT_FOUND`.
- **Kết luận & confidence**: `primary_issue = "insufficient_evidence"`, `case_status = "needs_investigation"`, `cause_code = "ORDER_NOT_FOUND"`, `recommended_refund_brl = 0`, `resolution_actions = ["ESCALATE_TO_MANUAL_REVIEW"]`, `confidence = 0.2`.

### 3.2 Một case có `data_conflicts`

- **Case**: `L3A_MOCK_021`
- **Lời khách nói**: `"Order be8e82214fcaada34c6b645f54e20737 arrived 22 days late. I want compensation."`
- **Agent & tool đã gọi**:
  - `order-agent`: `get_order` (`ev_MOCK_LAacRfIlWLss1fAzLlqpVroanLyp239M`) và `get_order_items` (`ev_MOCK_bKuVdhiHCptN_ckgjn3du-pKz4tu7Crn`).
  - `shipment-agent`: `get_shipment` (`ev_MOCK_5rXGfF9wXuEER3fAXTwvoPBpoej7Gbre`), phát hiện `delivered_at` từ `shipment` khác `order_delivered_customer_date` từ `order`.
  - `policy-agent`: `get_policy(topic="data_sources")` (`ev_MOCK_V_HJZqf99Xz184HlmTr9FihxavhAcEPY`) xác nhận `shipment` là nguồn chuẩn (`PREFER_CARRIER_TRACKING`) và `get_policy(topic="late_delivery")` (`ev_MOCK_qrdxXOpz84Y24yxc0ERsf0jIqHZUYhVv`) để tính trách nhiệm và mức hoàn phí ship.
- **Kết luận & confidence**: `primary_issue = "late_delivery_logistics"`, `case_status = "action_required"`, `responsible_parties = logistics_provider (carrier_loggi)`, `recommended_refund_brl = 14.1`, `resolution_actions = ["REFUND_SHIPPING"]`, `data_conflicts` ghi nhận xung đột `delivered_at` giữa `["order", "shipment"]` chọn `"shipment"`, `confidence = 0.97` (giảm nhẹ từ `0.99` do có xung đột nguồn).

### 3.3 Một case bạn làm sai hoặc không chắc

- **Case**: `L3A_MOCK_033` (`unsupported_claim`)
- **Lời khách nói**: `"Order cdd1432a23108f3aff0acc23792b8285 arrived more than a week late, I want a refund of the shipping."`
- **Agent & tool đã gọi**: `order-agent` gọi `get_order` (`ev_MOCK_EtV6WOktoJDKUtyTF8WJ4dRdiLhTZS-V`), `shipment-agent` gọi `get_shipment` (`ev_MOCK_X7ruLaOv8KbznUzo4RONN6XdVFrnjUjd`), `policy-agent` gọi `get_policy(topic="late_delivery")` (`ev_MOCK_si3UvFCRbH4tjei4O0DKtGslui76-1wZ`).
- **Kết luận & confidence**: `primary_issue = "unsupported_claim"`, `case_status = "no_action"`, `cause_code = "DELIVERY_WITHIN_PROMISED_DATE"`, `recommended_refund_brl = 0.0`, `confidence = 0.98`.
- **Vì sao không chắc & hướng sửa**: Trong `workflow.py`, `coordinator` phân nhánh giữa `_delivery_decision` và `_payment_decision` chỉ dựa trên danh sách từ khoá `DELIVERY_CUES` (`"late"`, `"promised date"`, ...). Nếu lời khách diễn đạt mơ hồ bằng từ đồng nghĩa ngoài danh sách (ví dụ `"took forever"`, `"delayed"`) hoặc vừa hỏi giao trễ vừa hỏi trừ tiền trùng, hệ thống có thể định tuyến sai nhánh và bỏ sót lỗi thanh toán/giao hàng. Cách sửa: dùng `llm_gateway` (có `rule_fallback`) để phân loại ý định đa nhãn hoặc kiểm tra chéo thêm payment/shipment khi nhánh đầu trả về `unsupported_claim`.

## 4. Giới hạn

Bài là **mô phỏng**. Với mỗi phần, nêu một hệ quả cụ thể cho kết luận của bạn:

| Phần mô phỏng | Hệ quả cho kết luận |
|---|---|
| Dữ liệu theo cấu trúc Olist, có tình huống được tiêm thêm | Các mẫu lỗi thanh toán (trừ trùng, thu thừa, hoàn tiền lỗi) và xung đột nguồn là dữ liệu tiêm thêm với tần suất cân bằng (~9–10 case/loại), không phản ánh phân phối lệch ngoài thực tế sản xuất. |
| Lời khiếu nại sinh từ mẫu câu | Lời khách tiếng Anh theo mẫu nên bộ lọc từ khoá `DELIVERY_CUES` phân nhánh chính xác 100% trên bộ 100 case, nhưng sẽ dễ định tuyến nhầm khi gặp tin nhắn tự do, sai chính tả hoặc đa ngôn ngữ. |
| Gateway chạy local, lỗi tiêm ngẫu nhiên theo `--fault-rate` | Lỗi 503 độc lập giữa các lần gọi giúp `RetryPolicy(max_attempts=3)` che hết lỗi ở `fault=0.05` (`0` fallback); ngoài thực tế sự cố kéo dài (burst/outage) sẽ làm retry hết hiệu lực nhanh hơn dù tỷ lệ lỗi trung bình thấp. |
| Chấm bằng scorer so với đáp án có sẵn | Scorer đánh giá theo nhãn chuẩn và cấu trúc JSON cố định; các quyết định trung gian như giảm nhẹ `confidence` từ `0.99` xuống `0.97` khi có `data_conflicts` chưa phản ánh được chi phí xử lý nghiệp vụ thực tế của CSKH. |

## 5. Ghi nhận hỗ trợ

AI đã dùng (công cụ, cho phần nào), tài liệu đã đọc, người đã trao đổi:

- Tài liệu đã đọc: `README.md`, `CHECKPOINTS.md`, `docs/GUIDE.md`, `docs/mock-server.md`, `docs/resilience.md`, `report/individual/README.md`.
- Công cụ AI hỗ trợ: Antigravity (Gemini) hỗ trợ chạy thí nghiệm đo độ bền ở các mức `fault=0, 0.05, 0.2`, chạy `day24 simulate`, đối chiếu số liệu từ `results/runs.csv` và hoàn thiện `ARCHITECTURE.md` cùng báo cáo cá nhân.

## 6. Bonus (nếu làm)

Không làm phần bonus.
