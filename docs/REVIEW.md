# Mời ChatGPT cùng review & build lại hệ thống

Hướng dẫn cho chủ xe (thầy) + mẫu lời nhờ ChatGPT review.

---

## 0. Chuẩn bị (xong rồi)

- Repo **public**: https://github.com/mrrobotxhat/rental-system
- Đọc trước: `README.md` (tổng quan) và `docs/ARCHITECTURE.md` (kiến trúc, luồng tiền, danh sách "chỗ biết là chưa đẹp").
- Repo **không chứa** mật khẩu/`.env`/dữ liệu thật — tên tài xế, SĐT, biển số, chat id, domain đã được che.
  → Vẫn **đừng dán** `.env` hay mật khẩu thật vào cửa sổ chat AI.

## 1. Câu mở đầu để dán vào ChatGPT

> Tôi có một hệ thống quản lý xe cho thuê (1 xe taxi chạy app, 2 tài xế chia 50/50) tự viết bằng FastAPI + PostgreSQL + Telegram bot.
> Mã nguồn công khai: https://github.com/mrrobotxhat/rental-system
> Hãy đọc `README.md` và `docs/ARCHITECTURE.md` trước, rồi review mã nguồn theo thứ tự ưu tiên:
> 1) **Đúng đắn nghiệp vụ tiền** — `compute_settlement()`, `daily_stats()` trong `app/main.py`, `money.py`: chia 50/50, ngày khoán, thưởng, nợ tháng trước, làm tròn, ca qua 00:00 (tách theo ngày bằng `net_part`/`bonus_part`).
> 2) **Rủi ro mất/ sai dữ liệu** — chỗ nào ghi đè số cũ, chỗ nào không ghi vết, chỗ nào dùng số dẫn xuất mà không tính lại.
> 3) **Bảo mật** — xác thực cookie/phiên, phân quyền `owner/entry/driver`, link `/c/<token>`, upload ảnh, CSRF, rate limit, SQL injection.
> 4) **Lỗi tiềm ẩn (bugs)** — hãy chỉ ra file + dòng + kịch bản tái hiện nếu có.
> 5) **Kiến trúc & khả năng bảo trì** — `app/main.py` đang ~3.150 dòng, không có test, không có Alembic. Đề xuất lộ trình refactor **theo từng bước nhỏ, không làm gián đoạn hệ thống đang chạy**.
>
> Yêu cầu cách trả lời: chia mục rõ ràng, mỗi vấn đề ghi **mức độ (chặn / cao / vừa / thấp) – vị trí (file:dòng) – vì sao – cách sửa kèm đoạn code mẫu – đánh đổi**. Đừng đề xuất viết lại toàn bộ; ưu tiên thay đổi nhỏ, an toàn. Cuối cùng cho tôi **danh sách việc nên làm theo thứ tự**, mỗi việc kèm cách kiểm chứng.

## 2. Những câu nên hỏi tiếp (từng câu, đừng dồn)

- "Soi lại `revenue_days.net_cum/net_part` — nếu 2 ca cùng ngày có số lẻ, cách chia có thể sinh tổng sai 1–2 đồng không? Cho ví dụ số cụ thể."
- "Viết bộ test cho `compute_settlement()` và `daily_stats()` (pytest) từ công thức trong `money.py`. Chạy được bằng `pytest`."
- "Đề xuất cách tách `app/main.py` thành routers (`admin`, `driver`, `api`) + `services/` mà **không đổi URL nào** và **không đổi 1 dòng DB nào**."
- "Cách thêm CSRF token cho các form POST mà không làm hỏng luồng tài xế đang dùng mobile webview."
- "Kiểm tra middleware `flash_off_url`: có thể sinh lỗi trong trường hợp nào (redirect loop, cookie malformed, HEAD request…)?"
- "Thiết kế migration cho PostgreSQL dùng Alembic từ `schema.sql` hiện tại — bước đầu tiên nên làm gì?"

## 3. Quy trình phối hợp với em (Hermes)

1. Thầy nhận đề xuất từ ChatGPT → thầy gửi em (dán nguyên đoạn, hoặc nói "làm ý #2").
2. Em sẽ **luôn backup** (`/root/backup-rental/main.py.bak-…`, `pg_dump …`) trước khi sửa.
3. Em sửa → chạy thử trên bản đang chạy (kiểm tra 200 + curl kịch bản + xem log) → báo cáo ngắn.
4. Nếu có rủi ro phải thay đổi dữ liệu/lịch sử, em hỏi trước khi làm.
5. Cập nhật repo public sau mỗi đợt: **phải che lại PII** (tên, SĐT, biển số, chat id, domain) rồi mới push.

> ChatGPT chỉ đọc được repo, không vào được máy chủ — mọi thay đổi vẫn do em thực thi và kiểm chứng. Cũng đừng chụp màn hình chứa mật khẩu hay dữ liệu tài xế thật rồi đưa cho AI.

## 4. Trạng thái repo tại thời điểm mời review (25/12/2026)

- 20 bảng trong `schema.sql` (đã bổ sung 7 bảng trước đây thiếu: `users`, `login_attempts`, `settings`, `ocr_reads`, `monthly_bonuses`, `bot_users`, `bot_state`).
- Thêm `app/tools/admin_account.py` để tạo/đặt lại mật khẩu tài khoản (không có mật khẩu mặc định).
- `schema.sql` + `seed.sql` đã được chạy thử trên PostgreSQL 16 sạch: **20 bảng tạo thành công**.
- Chưa có: test tự động, Alembic, CSRF token, tách module.
