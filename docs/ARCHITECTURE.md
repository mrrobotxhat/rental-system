# Kiến trúc & luồng nghiệp vụ

Tài liệu này để người review (hoặc chính chủ xe) hiểu nhanh hệ thống trước khi đọc code.

## 1. Thành phần

| Thành phần | File | Vai trò |
|---|---|---|
| Web app | `app/main.py` (FastAPI, ~3.150 dòng) | Trang chủ xe `/admin`, nhập liệu `/nhap-lieu`, tài xế `/taixe` + `/c/<token>`, API JSON, middleware |
| Telegram bot | `app/bot.py` (~1.550 dòng) | Tài xế khai doanh thu/kết ca trong chat; chủ xe nhận báo cáo + duyệt |
| OCR | `app/ocr.py` | Đọc số doanh thu/thưởng từ ảnh màn hình (pytesseract + Pillow) → chỉ để cảnh báo |
| Tính tiền | `money.py` + `compute_settlement()` trong `app/main.py` | Chia 50/50, ngày khoán, phụ phí, công nợ |
| CSDL | `schema.sql` (PostgreSQL 16) | 13 bảng, xem mục 3 |
| Hạ tầng | `docker-compose.yml` | 3 container: `db`, `app` (uvicorn :8000 → cổng host 8097), `bot` |

Không dùng ORM — gọi SQL trực tiếp bằng `psycopg` (tham số `%s`).

## 2. Các luồng nghiệp vụ

### 2.1 Mở ca → chạy → kết ca
1. Tài xế mở `/c/<login_token>` (hoặc đăng nhập `/taixe`) → POST `/c/<token>/start`: nhập **ODO đầu**, chọn `mode` (`app` | `flat`), upload ảnh ODO. Tạo `shifts` (status = `open`). Ràng buộc: mỗi tài xế / mỗi xe chỉ có **1 ca mở** (unique index một phần `uq_open_shift_per_driver/vehicle`).
2. Trong ca, tài xế gửi **ảnh doanh thu/thưởng** → `ocr.py` đọc số, lưu `ocr_reads`; số tài xế khai vào `revenues` + `revenue_days`.
3. Kết ca: POST `/c/<token>/close` → nhập ODO cuối, km, tiền app, thưởng, tiền ngoài, hỗ trợ tuần. Server:
   - tính `revenue_days` cho **từng ngày** trong khoảng `[started_at … ended_at]` theo giờ VN;
   - nếu ca vượt 00:00 → phân bổ phần doanh thu **luỹ kế theo ngày** (`net_cum`, `bonus_cum`, `net_part`, `bonus_part`);
   - so số OCR với số khai → đặt `mismatch_flag`, `revenue_days.mismatch`;
   - gửi báo cáo Telegram (`_report_close`).

> **Nguyên tắc tiền**: luôn theo **số tài xế khai**. OCR chỉ là cảnh báo, không sửa số.

### 2.2 Tính chia tiền (50/50)
- Mỗi ngày, `daily_stats()` gộp các `revenue_days` theo `(day, driver_id)`:
  - `net` = Σ `net_part`, `bonus` = Σ `bonus_part`, `outside` = Σ `outside_amount`,
  - trừ khoán ngày (`day_plans` cho `flat`), cộng hỗ trợ tuần nếu có, trừ phạt (`fines`).
- Tổng chia = `net + bonus + outside + support_weekly − fines` → chia theo `share_percent` (mặc định 50/50).
- **Ngày khoán (flat)**: tiền khoán cố định, toàn bộ doanh thu app + ngoài + thưởng vẫn chia 2.
- `compute_settlement()` tổng hợp theo tháng: `gross_shared`, `owner_share`, `driver_share`, `receivable`, `paid`.
- `outstanding_prev_map()` cộng **nợ tháng trước** vào "còn phải thanh toán".
- `payments` được tính cho **tháng theo `paid_on`** (không theo tháng phát sinh).

### 2.3 Chủ xe
| Trang | URL | Ghi chú |
|---|---|---|
| Hôm nay (dashboard) | `/admin` | 4 tab: Trong ngày · Tài xế · Tiền · Lịch xe; khối KPI tháng |
| Tháng | `/admin/thang/YYYY-MM` | Bảng tháng, bảng ngày, sửa nhanh inline (modal → POST `/admin/sua/{sid}` với `inline=1`) |
| Ảnh theo ca | `/admin/anh/YYYY-MM` | Ảnh app/thưởng/ODO; cảnh báo thiếu ảnh, lệch OCR |
| Thưởng theo ngày | `/admin/thuong/YYYY-MM` | Nhập thưởng cho **từng tài xế × từng ngày**; chia vào các ca theo `net_part` |
| Sửa ca | `/admin/sua/YYYY-MM` và `/admin/sua/{sid}` | Form đầy đủ: giờ vào/ra, ODO, km, ghi chú, tiền từng ngày |
| Người dùng | `/admin/users` | role: `owner`, `entry`, `driver` |
| Đổi mật khẩu | `/admin/password` | |

**Ghi vết**: mọi lần sửa ghi `admin_edits` (ai, khi nào, trước/sau) và `revenue_day_revisions` (version, `before_data`/`after_data`, `reason`).

**Sửa inline (`inline=1`)**:
- kiểm tra chéo (part ≤ cum, Σ part ≤ max ngày) bị **bỏ qua** để sửa nhanh được từng phần;
- sau khi lưu, server tự đồng bộ mốc ngày: 1 ca → `cum = part`; nhiều ca → `cum = GREATEST(cum, Σ part)`;
- trang sửa đầy đủ vẫn kiểm tra nghiêm.

### 2.4 Đăng nhập & phân quyền
- `users`: mật khẩu băm **scrypt** (`scrypt$n$r$p$salt$hash`).
- Cookie phiên `sess` = `base64url(json{uid,exp}) + "." + HMAC-SHA256(SESSION_SECRET)`; `HttpOnly; Secure; SameSite=lax`; hạn 30 ngày.
- Tài xế còn có 2 đường vào: `drivers.login_token` (`/c/<token>`) và đăng nhập SĐT (`/taixe`).
- Rate limit: quá N lần sai → khoá tạm theo IP (`login_attempts`).
- Middleware `security_headers` (CSP, HSTS, X-Frame-Options DENY, nosniff, Referrer-Policy).
- Middleware `flash_off_url`: chuyển `ok=`/`err=` khỏi URL thành cookie flash (`fl`) → thanh địa chỉ gọn.

## 3. CSDL (13 bảng)

| Bảng | Khoá chính / cột đáng chú ý |
|---|---|
| `vehicles` | `plate`, `model`, `odometer_start`, `status` |
| `drivers` | `full_name`, `phone` (unique), `login_token` (unique), `share_percent`, `user_id` |
| `shifts` | `driver_id`, `vehicle_id`, `started_at`, `ended_at`, `odo_start`, `odo_end`, `km_run`, `mode` (`app`/`flat`), `status`, `*_photo`, `verified` |
| `day_plans` | kế hoạch/khoán theo ngày (mùa/giá) |
| `revenues` | 1 dòng / ca: `app_net_income`, `app_bonus`, `app_weekly_support`, `app_ocr_net`, `app_photo`, `bonus_photo`, `mismatch_flag`, `bonus_is_estimate` |
| `revenue_days` | **1 dòng / ca × ngày**: `net_cum`, `net_part`, `bonus_cum`, `bonus_part`, `outside_amount`, `mismatch`, `version`, `capture_state`, `captured_at`, `billing_mode` |
| `revenue_day_revisions` | audit thay đổi từng ngày (JSON before/after) |
| `revenue_day_submissions` | các lần tài xế gửi bù số của một ngày |
| `payments` | tài xế nộp tiền: `paid_on`, `amount`, `driver_id` |
| `settlements` | kỳ chốt (nếu dùng) |
| `expenses`, `fines` | chi phí, phạt nguội |
| `admin_edits` | audit mọi sửa của chủ xe |
| `ocr_reads` | kết quả OCR từng ảnh |
| `users` | tài khoản đăng nhập: `username`, `pass_hash` (scrypt), `role` (`owner`/`entry`/`driver`), `driver_id` |
| `login_attempts` | nhật ký đăng nhập (khoá tạm theo IP) |
| `settings` | cài đặt key/value |
| `monthly_bonuses` | thưởng theo tháng của hãng: `status` pending/confirmed/rejected |
| `bot_users` | phân quyền Telegram: `chat_id` ↔ role, `driver_id` |
| `bot_state` | trạng thái hội thoại bot (key/value) |

> Tổng **20 bảng** trong `schema.sql`. Hệ thống **không có mật khẩu mặc định** — tạo tài khoản bằng
> `docker compose exec app python /app/tools/admin_account.py admin 'MatKhau' --role owner`.

## 4. Những chỗ **biết trước là chưa đẹp** (rất mong review)

1. `app/main.py` là **monolith ~3.150 dòng** — chưa tách routers/schemas/services; chưa có `models.py`.
2. **Không có test tự động** (không pytest), chưa có Alembic (migration chạy tay bằng file `.sql`).
3. `daily_stats()` / `compute_settlement()` là nơi **dồn mọi quyết định tiền** — cần được soi kỹ về công thức & làm tròn.
4. `revenue_days` có mô hình kép `cum` (luỹ kế cả ngày) + `part` (phần của ca) — lịch sử: bug "sửa mà không thấy update" là do lệch 2 loại này.
5. Múi giờ `Asia/Ho_Chi_Minh` **hardcode** khá nhiều chỗ trong SQL.
5b. `schema.sql` từng thiếu 7 bảng (đã bổ sung 25/12/2026); chưa có Alembic — migration `.sql` chạy tay.
6. `flash_off_url` sửa `scope["query_string"]` (hơi kỹ thuật, cần review kỹ tác động).
7. Ảnh `/uploads` phục vụ cho tài xế cần xem; upload đã whitelist đuôi + giới hạn dung lượng (kiểm lại).
8. Chưa có CSRF token (dựa vào `SameSite=lax`).
9. `inline` edit cố tình nới kiểm tra chéo — cần xác nhận đánh đổi chấp nhận được.
10. Bot Telegram dùng polling; trạng thái hội thoại giữ trong DB (`bot_state`, `bot_users`) — cần review concurrency.

## 5. Cách chạy & kiểm tra

```bash
cp .env.example .env   # điền bí mật
docker compose up -d --build
curl localhost:8097/healthz
```

- Web: `http://localhost:8097` → `/login`.
- Đăng nhập chủ xe: `ADMIN_PASSWORD` trong `.env`.
- Nhập liệu: tài khoản role `entry`.
- Tài xế: đăng nhập bằng SĐT, hoặc mở `/c/<login_token>`.

## 6. Sổ tay dữ liệu (để đối chiếu khi review)

- 1 xe, 2 tài xế (chia 50/50), doanh thu ~ 20–25 triệu/tháng (VNĐ).
- Tiền tính theo **ngày**; ca qua 00:00 tách 2 ngày.
- Ảnh doanh thu/thưởng bắt buộc từ 02/12/2026; ảnh ODO đầu/cuối.
- Nợ tháng trước cộng vào phải thanh toán tháng hiện tại.
