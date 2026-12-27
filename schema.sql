-- Hệ thống điểm danh ca + thống kê doanh thu cho thuê xe (1 xe, 2 tài xế)
-- PostgreSQL. Tiền lưu bằng BIGINT (đơn vị: đồng), không dùng float để tránh sai số.

CREATE TABLE IF NOT EXISTS vehicles (
    id              SERIAL PRIMARY KEY,
    plate           TEXT NOT NULL UNIQUE,          -- biển số, dùng để tra phạt nguội
    model           TEXT,                          -- VD: VinFast VF5
    qr_code         TEXT UNIQUE,                   -- mã QR dán trên xe
    odometer_start  INT NOT NULL DEFAULT 0,        -- km ban đầu khi bắt đầu quản lý
    status          TEXT NOT NULL DEFAULT 'active',-- active | maintenance | retired
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS drivers (
    id              SERIAL PRIMARY KEY,
    full_name       TEXT NOT NULL,
    phone           TEXT NOT NULL UNIQUE,          -- dùng để đăng nhập link check-in
    id_card_no      TEXT,                          -- CCCD
    license_no      TEXT,                          -- GPLX
    login_token     TEXT UNIQUE,                   -- token cố định gửi qua SMS/Zalo cho tài xế
    share_percent   INT NOT NULL DEFAULT 50,       -- % doanh thu tài xế được hưởng
    status          TEXT NOT NULL DEFAULT 'active',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Ca chạy xe: mỗi lần tài xế bấm "Bắt đầu ca" -> 1 dòng; "Kết thúc ca" -> điền end_*
CREATE TABLE IF NOT EXISTS shifts (
    id              SERIAL PRIMARY KEY,
    vehicle_id      INT NOT NULL REFERENCES vehicles(id),
    driver_id       INT NOT NULL REFERENCES drivers(id),
    started_at      TIMESTAMPTZ NOT NULL,
    ended_at        TIMESTAMPTZ,
    odo_start       INT,                           -- km đầu ca (OCR từ ảnh đồng hồ)
    odo_end         INT,                           -- km cuối ca
    km_run          INT GENERATED ALWAYS AS (CASE WHEN odo_end IS NOT NULL AND odo_start IS NOT NULL THEN odo_end - odo_start END) STORED,
    start_photo     TEXT,                          -- đường dẫn ảnh km đầu ca
    end_photo       TEXT,
    start_lat       NUMERIC(10,7), start_lng NUMERIC(10,7),
    end_lat         NUMERIC(10,7), end_lng   NUMERIC(10,7),
    note            TEXT,
    status          TEXT NOT NULL DEFAULT 'open',  -- open | closed | disputed
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_shifts_time ON shifts (started_at, ended_at);
CREATE INDEX IF NOT EXISTS idx_shifts_driver ON shifts (driver_id, started_at);

-- Loại ngày: quyết định cách chia tiền
--   share50 = chia 50/50 toàn bộ doanh thu trong ngày
--   flat    = thuê khoán cả ngày với giá cố định (doanh thu vẫn ghi nhận để thống kê)
CREATE TABLE IF NOT EXISTS day_plans (
    id              SERIAL PRIMARY KEY,
    vehicle_id      INT NOT NULL REFERENCES vehicles(id),
    day             DATE NOT NULL,
    day_type        TEXT NOT NULL DEFAULT 'share50',   -- share50 | flat | off
    flat_fee        BIGINT NOT NULL DEFAULT 0,          -- giá khoán (chỉ dùng khi day_type='flat')
    flat_driver_id  INT REFERENCES drivers(id),         -- ai trả tiền khoán
    note            TEXT,
    UNIQUE (vehicle_id, day)
);

-- Doanh thu khai báo theo ca (app + chạy ngoài)
-- Doanh thu khai báo theo ca.
-- App Xanh SM có 3 khoản tách biệt (đọc từ 2 màn hình "Thu nhập"):
--   app_gross_sales  = "Doanh số"        (gộp, nền tảng đã trừ hoa hồng -> KHÔNG chia khoản này)
--   app_net_income   = "Thu nhập ròng"   (chưa gồm thưởng/hỗ trợ tuần)  -> CHIA
--   app_bonus        = "Thưởng dự kiến"  (theo chương trình, vd Mùa đông xanh)  -> CHIA
--   app_weekly_support = "Hỗ trợ tuần"   (nếu có, chốt theo tuần)  -> CHIA
CREATE TABLE IF NOT EXISTS revenues (
    id              SERIAL PRIMARY KEY,
    shift_id        INT NOT NULL REFERENCES shifts(id) ON DELETE CASCADE,
    app_net_income  BIGINT NOT NULL DEFAULT 0,     -- thu nhập ròng (số chia tiền)
    app_bonus       BIGINT NOT NULL DEFAULT 0,     -- thưởng dự kiến theo chương trình
    app_weekly_support BIGINT NOT NULL DEFAULT 0,  -- hỗ trợ tuần (nếu có)
    app_gross_sales BIGINT NOT NULL DEFAULT 0,     -- doanh số gộp (chỉ để đối chiếu/thống kê)
    bonus_program   TEXT,                          -- vd 'Mùa đông xanh'
    bonus_is_estimate BOOLEAN NOT NULL DEFAULT TRUE,-- TRUE: thưởng dự kiến, chưa chốt
    outside_amount  BIGINT NOT NULL DEFAULT 0,     -- doanh thu chạy ngoài (tài xế khai + ảnh)
    app_ocr_net     BIGINT,                        -- số OCR đọc được (để so sánh với số khai)
    app_ocr_bonus   BIGINT,
    app_photo       TEXT,                          -- ảnh màn hình thu nhập
    bonus_photo     TEXT,                          -- ảnh màn hình thưởng
    outside_photo   TEXT,                          -- ảnh bằng chứng chạy ngoài
    -- chỉ số vận hành đọc từ app (để phân tích + chống khai thiếu)
    online_hours    NUMERIC(6,2),                  -- "Số giờ online"
    operating_hours NUMERIC(6,2),                  -- "Số giờ vận doanh"
    accept_rate     NUMERIC(5,2),                  -- "Tỉ lệ nhận chuyến" (%)
    complete_rate   NUMERIC(5,2),                  -- "Tỉ lệ hoàn thành" (%)
    cancel_rate     NUMERIC(5,2),                  -- "Tỉ lệ hủy chuyến" (%)
    operating_km    NUMERIC(8,2),                  -- "Km vận doanh"
    trips_count     INT,
    declared_by     INT REFERENCES drivers(id),
    verified        BOOLEAN NOT NULL DEFAULT FALSE, -- chủ xe đã duyệt
    mismatch_flag   BOOLEAN NOT NULL DEFAULT FALSE, -- lệch giữa OCR và số khai
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (shift_id)
);

-- Chi phí (sạc điện, bảo dưỡng...). Chi phí sạc chia 50/50 theo cấu hình.
CREATE TABLE IF NOT EXISTS expenses (
    id              SERIAL PRIMARY KEY,
    vehicle_id      INT NOT NULL REFERENCES vehicles(id),
    shift_id        INT REFERENCES shifts(id),
    kind            TEXT NOT NULL,                 -- charging | maintenance | insurance | other
    amount          BIGINT NOT NULL,
    split_driver    BOOLEAN NOT NULL DEFAULT TRUE, -- TRUE: tài xế chịu 50%
    incurred_on     DATE NOT NULL,
    note            TEXT,
    photo           TEXT
);

-- Phạt nguội: tự động lấy từ csgt.vn hoặc nhập tay
CREATE TABLE IF NOT EXISTS fines (
    id              SERIAL PRIMARY KEY,
    vehicle_id      INT NOT NULL REFERENCES vehicles(id),
    violated_at     TIMESTAMPTZ,                   -- thời điểm vi phạm (quan trọng nhất)
    location        TEXT,
    violation       TEXT,                          -- lỗi
    amount          BIGINT NOT NULL DEFAULT 0,
    plate           TEXT,
    detected_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    source          TEXT NOT NULL DEFAULT 'manual',-- csgt_vn | manual
    assigned_driver INT REFERENCES drivers(id),    -- tài xế chịu trách nhiệm (tự gán theo ca)
    assigned_shift  INT REFERENCES shifts(id),
    confidence      TEXT,                          -- high | overlap | no_shift  (độ tin cậy khi gán)
    status          TEXT NOT NULL DEFAULT 'open',  -- open | paid | disputed | cancelled
    photo           TEXT,
    raw             JSONB
);

-- Thanh toán tài xế trả thầy (chốt đầu tháng)
CREATE TABLE IF NOT EXISTS payments (
    id              SERIAL PRIMARY KEY,
    driver_id       INT NOT NULL REFERENCES drivers(id),
    paid_on         DATE NOT NULL,
    amount          BIGINT NOT NULL,
    method          TEXT NOT NULL DEFAULT 'cash',  -- cash | bank
    period_from     DATE,
    period_to       DATE,
    note            TEXT,
    receipt_photo   TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Bảng chốt tháng (materialized, tính lại được)
CREATE TABLE IF NOT EXISTS settlements (
    id              SERIAL PRIMARY KEY,
    driver_id       INT NOT NULL REFERENCES drivers(id),
    month           TEXT NOT NULL,                 -- '2026-11'
    gross_shared    BIGINT NOT NULL,               -- doanh thu thuộc diện chia 50/50
    driver_share    BIGINT NOT NULL,               -- phần tài xế
    owner_share     BIGINT NOT NULL,               -- phần chủ xe từ chia
    flat_total      BIGINT NOT NULL,               -- tổng tiền khoán
    charging_total  BIGINT NOT NULL,               -- tổng tiền sạc (nếu có)
    charging_split  BIGINT NOT NULL,               -- phần tài xế chịu
    fines_total     BIGINT NOT NULL,               -- phạt nguội gán cho tài xế
    owner_receivable BIGINT NOT NULL,              -- tổng tài xế phải trả thầy
    driver_receivable BIGINT NOT NULL,             -- (nếu âm) thầy phải trả tài xế
    paid_total      BIGINT NOT NULL DEFAULT 0,
    computed_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (driver_id, month)
);

-- ============================================================================
-- 2026-12-04 · Doanh thu TÁCH THEO TỪNG NGÀY của ca (ca qua 00:00 = 2 dòng)
--   net_cum / bonus_cum = số LŨY KẾ đọc trên app
--   net_part / bonus_part = phần doanh thu thuộc đúng ngày đó (đã trừ mốc ngày trước)
-- ============================================================================
CREATE TABLE IF NOT EXISTS revenue_days (
    id              SERIAL PRIMARY KEY,
    shift_id        INTEGER NOT NULL REFERENCES shifts(id) ON DELETE CASCADE,
    driver_id       INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
    day             DATE    NOT NULL,
    net_cum         BIGINT  NOT NULL DEFAULT 0,
    bonus_cum       BIGINT  NOT NULL DEFAULT 0,
    outside_amount  BIGINT  NOT NULL DEFAULT 0,
    net_part        BIGINT  NOT NULL DEFAULT 0,
    bonus_part      BIGINT  NOT NULL DEFAULT 0,
    app_photo       TEXT,
    bonus_photo     TEXT,
    ocr_net         BIGINT,
    ocr_bonus       BIGINT,
    mismatch        BOOLEAN NOT NULL DEFAULT FALSE,
    -- mốc chốt / lịch sử (2026-12-04)
    capture_state   TEXT NOT NULL DEFAULT 'final',   -- provisional | final | verified
    captured_at     TIMESTAMPTZ,
    cutoff_at       TIMESTAMPTZ,
    capture_source  TEXT,                            -- pre_midnight | close_form | close_form_late | legacy
    version         INTEGER NOT NULL DEFAULT 1,
    finalized_at    TIMESTAMPTZ,
    finalized_by    TEXT,
    billing_mode    TEXT,                            -- app | flat (chốt lúc final)
    net_epoch_id    BIGINT,                          -- mốc app bị reset
    bonus_epoch_id  BIGINT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ,
    UNIQUE (shift_id, day)
);
CREATE INDEX IF NOT EXISTS idx_revdays_driver_day ON revenue_days (driver_id, day);

CREATE TABLE IF NOT EXISTS revenue_day_revisions (
    id              BIGSERIAL PRIMARY KEY,
    revenue_day_id  INTEGER REFERENCES revenue_days(id) ON DELETE CASCADE,
    shift_id        INTEGER NOT NULL,
    day             DATE    NOT NULL,
    version         INTEGER NOT NULL,
    before_data     JSONB,
    after_data      JSONB,
    actor_type      TEXT    NOT NULL,
    actor_id        BIGINT,
    reason          TEXT,
    request_id      UUID,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_revday_rev_shift_day ON revenue_day_revisions (shift_id, day);

CREATE TABLE IF NOT EXISTS revenue_day_submissions (
    id             BIGSERIAL PRIMARY KEY,
    request_id     UUID NOT NULL UNIQUE,
    shift_id       INTEGER NOT NULL,
    day            DATE,
    payload_hash   TEXT,
    result_version INTEGER,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_revday_sub_shift ON revenue_day_submissions (shift_id);

-- Mỗi tài xế / mỗi xe chỉ được 1 ca mở (bàn giao tài xế = đóng ca cũ rồi mở ca mới)
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_shift_per_driver  ON shifts (driver_id)  WHERE status = 'open';
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_shift_per_vehicle ON shifts (vehicle_id) WHERE status = 'open';

-- Bảng ghi vết khi chủ xe sửa tay thông tin ca (thêm 12/2026)
CREATE TABLE IF NOT EXISTS admin_edits (
  id           BIGSERIAL PRIMARY KEY,
  at           TIMESTAMPTZ NOT NULL DEFAULT now(),
  actor        TEXT NOT NULL,
  shift_id     INTEGER NOT NULL,
  day          DATE,
  kind         TEXT NOT NULL,
  before_data  JSONB,
  after_data   JSONB,
  reason       TEXT
);
CREATE INDEX IF NOT EXISTS idx_admin_edits_shift ON admin_edits(shift_id);

-- ============================================================================
-- Bảng bổ sung — đồng bộ với CSDL thật (25/12/2026)
-- Trước đây các bảng này được thêm tay vào DB chứ chưa nằm trong file này,
-- nên người mới clone không dựng được hệ thống. Đã bổ sung đủ.
-- ============================================================================

-- Tài khoản đăng nhập web (/login, /admin, /nhap-lieu, /taixe)
CREATE TABLE IF NOT EXISTS users (
  id            SERIAL PRIMARY KEY,
  username      TEXT NOT NULL UNIQUE,
  pass_hash     TEXT NOT NULL,                    -- scrypt$n$r$p$salt$hash
  role          TEXT NOT NULL DEFAULT 'owner',    -- owner | entry | driver
  active        BOOLEAN NOT NULL DEFAULT TRUE,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_login_at TIMESTAMPTZ,
  driver_id     INT REFERENCES drivers(id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_users_driver ON users (driver_id) WHERE driver_id IS NOT NULL;

-- Nhật ký đăng nhập (khoá tạm khi sai quá nhiều)
CREATE TABLE IF NOT EXISTS login_attempts (
  id       BIGSERIAL PRIMARY KEY,
  ip       TEXT NOT NULL,
  username TEXT,
  success  BOOLEAN NOT NULL,
  at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_login_attempts_ip_at ON login_attempts (ip, at DESC);

-- Cài đặt chung (key/value)
CREATE TABLE IF NOT EXISTS settings (
  key        TEXT PRIMARY KEY,
  value      TEXT,
  updated_at TIMESTAMPTZ DEFAULT now()
);

-- Kết quả OCR ảnh doanh thu / thưởng (chỉ để cảnh báo, không dùng tính tiền)
CREATE TABLE IF NOT EXISTS ocr_reads (
  id            SERIAL PRIMARY KEY,
  shift_id      INT REFERENCES shifts(id) ON DELETE CASCADE,
  driver_id     INT REFERENCES drivers(id),
  net           BIGINT,
  bonus         BIGINT,
  gross         BIGINT,
  online_hours  NUMERIC(5,2),
  accept_rate   NUMERIC(5,2),
  raw_income    TEXT,
  raw_bonus     TEXT,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_ocr_shift ON ocr_reads (shift_id, created_at DESC);

-- Thưởng theo tháng (chương trình của hãng) — tài xế báo, chủ xe duyệt
CREATE TABLE IF NOT EXISTS monthly_bonuses (
  id           SERIAL PRIMARY KEY,
  driver_id    INT REFERENCES drivers(id),
  month        CHAR(7) NOT NULL,                 -- YYYY-MM
  amount       BIGINT NOT NULL,
  program      TEXT,
  note         TEXT,
  photo        TEXT,
  status       TEXT NOT NULL DEFAULT 'pending',  -- pending | confirmed | rejected
  declared_by  TEXT,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  confirmed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_mb_month ON monthly_bonuses (month, status);

-- Phân quyền Telegram bot: chat_id ↔ vai trò
CREATE TABLE IF NOT EXISTS bot_users (
  chat_id   BIGINT PRIMARY KEY,
  name      TEXT,
  role      TEXT NOT NULL DEFAULT 'entry',
  active    BOOLEAN NOT NULL DEFAULT TRUE,
  added_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  driver_id INT REFERENCES drivers(id)
);

-- Trạng thái hội thoại bot (key/value)
CREATE TABLE IF NOT EXISTS bot_state (
  key   TEXT PRIMARY KEY,
  value TEXT
);
