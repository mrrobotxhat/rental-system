-- ============================================================================
-- 2026-12-25 · Bổ sung 7 bảng còn thiếu (users, login_attempts, settings,
--   ocr_reads, monthly_bonuses, bot_users, bot_state) — dùng cho DB cũ.
-- Chạy: docker exec -i rental-db psql -U rental -d rental < migrations/20261225_extra_tables.sql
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
