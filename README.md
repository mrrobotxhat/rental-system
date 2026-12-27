# 🚗 Rental System — quản lý xe cho thuê (1 xe · nhiều tài xế)

Hệ thống tự dựng cho **một chiếc xe taxi chạy app** (Grab/Be…): tài xế nhập doanh thu hằng ngày, hệ thống tính chia 50/50, theo dõi công nợ, lưu ảnh đối chứng và báo cáo Telegram cho chủ xe.

Viết bằng **FastAPI + PostgreSQL + Telegram Bot**, chạy gọn trong Docker Compose trên một VPS nhỏ (ở nhà hoặc VPS rẻ nhất cũng chạy được).

---

## ✨ Tính năng

### Cho tài xế
- Mở ca bằng **link riêng** (`/c/<token>`) — nhập ODO đầu, chụp ảnh ODO.
- Kết ca: nhập ODO cuối, **doanh thu app**, **thưởng**, **tiền chạy ngoài**, số km thực chạy; chụp ảnh màn hình doanh thu & thưởng (bắt buộc).
- Doanh thu **tính theo ngày**: ca chạy qua 00:00 được tách phần hôm trước / hôm sau theo đúng số tài xế khai.
- Xem thu nhập của mình, khoản phải nộp, nợ tháng trước (nếu có).

### Cho chủ xe (`/admin`)
- **Trang hôm nay**: xe đang rảnh/chạy, doanh thu hôm nay, ca đang mở, nút duyệt.
- **Trang tháng** (`/admin/thang/2026-12`): tổng quan từng tháng, bảng từng ngày, tổng chia thầy/tài xế, sửa nhanh ngay trong bảng (bấm ✏️ — không cần rời trang).
- **Ảnh vận doanh** (`/admin/anh/2026-12`): toàn bộ ảnh theo ca (app / thưởng / ODO), phát hiện ca thiếu ảnh hoặc ảnh lệch với số khai.
- **Thưởng theo ngày** (`/admin/thuong/2026-12`): mỗi dòng là 1 tài xế × 1 ngày (2 tài xế cùng ngày = 2 dòng).
- **Sửa ca** (`/admin/sua/134`): sửa giờ vào/ra, ODO, km, ghi chú, tiền từng ngày — **có kiểm tra khéo léo** để không phá tổng.
- **Ghi vết mọi thay đổi**: `admin_edits` + `revenue_day_revisions` lưu giá trị trước/sau, ai sửa, lý do.
- **Người dùng & phân quyền** (`/admin/users`): chủ xe · nhập liệu · tài xế.
- Đăng nhập có **khoá tạm** khi sai quá nhiều (tránh dò mật khẩu).

### Telegram bot (tuỳ chọn)
- Tài xế xác thực bằng số điện thoại lần đầu, khai doanh thu/kết ca ngay trong chat.
- Chủ xe nhận **báo cáo khi ca kết thúc**, thông báo thưởng, nút duyệt ngay trên Telegram.
- Chủ xe xem nhanh thu nhập, công nợ, ai đang chạy bằng lệnh `/hôm nay`…

### Chống bịa số · đối chứng
- **OCR ảnh màn hình** (Tesseract) đọc số doanh thu/thưởng, so với số tài xế khai → nếu lệch thì đánh dấu `mismatch_flag` để chủ xe duyệt. **Tiền luôn theo số tài xế khai**, OCR chỉ cảnh báo.

### Phạt nguội (tuỳ chọn, có sẵn script)
- `tools/csgt_lookup.py`: tự tra cứu csgt.bocongan.gov.vn bằng trình duyệt headless + cookie phiên, trả về `ok / no_violation / quota / need_login`.
- `tools/fines_sync.py`: đồng bộ kết quả vào DB và báo Telegram chủ xe.
- `tools/save_csgt_cookies.py`: lưu cookie phiên sau khi đăng nhập tay 1 lần.

---

## 🖥 Cài đặt nhanh

```bash
git clone <repo-url> rental-system && cd rental-system
cp .env.example .env      # ĐIỀN mật khẩu + SESSION_SECRET
docker compose up -d --build
```

**Tạo tài khoản chủ xe đầu tiên** (hệ thống không có mật khẩu mặc định):

```bash
docker compose exec app python /app/tools/admin_account.py admin 'MatKhauManhCuaThay' --role owner
# nhân viên nhập liệu:
docker compose exec app python /app/tools/admin_account.py nhaplieu 'MatKhauKhac' --role entry
# xem danh sách tài khoản:
docker compose exec app python /app/tools/admin_account.py admin 'x' --list
```

- Web: `http://localhost:8097` (đăng nhập `/login` bằng tài khoản vừa tạo)
- Postgres: `127.0.0.1:5443` (user `rental`, db `rental`) — **chỉ bind localhost**
- Database tự khởi tạo từ `schema.sql` + `seed.sql` (1 xe giả + 2 tài xế giả — thầy sửa lại trong DB)

**Tạo khoá phiên:**
```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

**Kiểm tra:** `curl http://localhost:8097/healthz` → `{"ok":true}`

---

## 🧩 Kiến trúc

```
app/
  main.py          FastAPI: trang chủ xe, tài xế, nhập liệu, API, middleware URL sạch + security headers
  bot.py           Telegram bot (khai doanh thu, báo cáo, duyệt)
  ocr.py           Đọc số từ ảnh màn hình (pytesseract)
  templates/       Jinja2 (mobile-first, CSS inline, không phụ thuộc CDN)
  tools/           script phạt nguội (chạy trong container app)
schema.sql         Bảng: vehicles, drivers, shifts, revenues, revenue_days, payments, …
seed.sql           Dữ liệu mẫu
migrations/        Nâng cấp schema (chỉ thêm cột/bảng, không phá dữ liệu cũ)
money.py           Hàm tính tiền (chia 50/50, khoán, phụ phí)
docker-compose.yml 3 service: db · app · bot
```

**Bảng chính**

| Bảng | Ý nghĩa |
|---|---|
| `shifts` | Mỗi ca chạy: ODO đầu/cuối, km, giờ bắt đầu/kết thúc, ảnh ODO |
| `revenues` | Doanh thu app, thưởng, chạy ngoài, hỗ trợ tuần, ảnh đối chứng, cờ cảnh báo |
| `revenue_days` | **Doanh thu từng ngày trong ca** (ca qua đêm tách 2 ngày) — phần của ca & luỹ kế cả ngày |
| `payments` | Tiền tài xế đã nộp (tính cho tháng theo ngày nộp) |
| `admin_edits` / `revenue_day_revisions` | Ghi vết từng lần chủ xe sửa số |

---

## 💰 Cách tính tiền (50/50)

Mỗi ngày, tổng tiền chia = **doanh thu ròng app + thưởng + hỗ trợ tuần + tiền chạy ngoài** (trừ khoán ngày nếu có).
- Chia đều 50% chủ xe – 50% tài xế (hoặc theo `share_percent` của từng tài xế).
- **Ngày khoán**: tiền khoán cố định; phần app + ngoài + thưởng vẫn chia 2 như thường.
- **Nợ tháng trước** tự cộng vào "còn phải thanh toán" của tháng này.
- Chỉ phần **doanh thu ròng** mới chia; khoán đã thu không chia.

> Công thức nằm trong `money.py` và `compute_settlement()` (app/main.py) — đọc trực tiếp nếu cần đối chiếu.

---

## 🔒 Bảo mật

- Mật khẩu băm bằng **scrypt** (muối riêng từng người), không lưu plaintext.
- Cookie phiên: `HttpOnly; Secure; SameSite=lax`, ký HMAC-SHA256 bằng `SESSION_SECRET`.
- Sai mật khẩu quá số lần → khoá tạm theo IP.
- Header: CSP, HSTS, X-Frame-Options DENY, nosniff, Referrer-Policy.
- SQL dùng tham số `%s` toàn bộ; ảnh tải lên được kiểm tra đuôi + giới hạn dung lượng.
- Trang tài xế ` /c/<token>`: token dài, dùng như mật khẩu riêng.
- **Không bao giờ commit `.env`** — xem `.gitignore`.

---

## 🧪 Giao diện

- Mobile-first (dùng ngoài đường trên điện thoại), không dùng framework JS nào.
- Thanh điều hướng chung: **Hôm nay** · **Tháng** → bên trong Tháng có **Tổng quan · Ảnh · Thưởng · Sửa ca**.
- URL gọn: `/admin/thang/2026-12`, `/admin/anh/2026-12`, `/admin/thuong/2026-12`, `/admin/sua/134`.
- Thông báo (ok/err) đi qua **cookie flash** → thanh địa chỉ không còn chuỗi `%C4%90...`.

---

## 📝 Ghi chú triển khai

- Chạy sau reverse proxy (Nginx/Caddy) có HTTPS; đặt `WEB_URL` trong `.env`.
- Ảnh lưu ở `uploads/` (volume `./uploads:/data/uploads`) — nhớ sao lưu cùng `pgdata/`.
- Backup DB: `docker exec rental-db pg_dump -U rental -d rental > backup.sql`
- Khôi phục: `docker exec -i rental-db psql -U rental -d rental < backup.sql`

---

## 📚 Tài liệu khác

- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) — kiến trúc, luồng nghiệp vụ, 20 bảng, danh sách điểm chưa đẹp cần review
- [`docs/REVIEW.md`](docs/REVIEW.md) — câu lệnh/checklist mời ChatGPT review & cùng refactor

## 📄 Giấy phép

MIT — xem [LICENSE](LICENSE).
