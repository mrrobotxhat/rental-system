-- ============================================================================
-- 2026-12-04 · P2: mốc chốt theo ngày + lịch sử sửa + chống ghi trùng
-- CHỈ THÊM cột/bảng. KHÔNG sửa, KHÔNG tính lại bất kỳ số tiền nào đang có.
-- Chạy: docker exec -i rental-db psql -U rental -d rental < migrations/20261204_day_capture.sql
-- ============================================================================

-- 1) Trạng thái + mốc thời gian của từng ngày ---------------------------------
ALTER TABLE revenue_days ADD COLUMN IF NOT EXISTS capture_state  TEXT NOT NULL DEFAULT 'final';
ALTER TABLE revenue_days ADD COLUMN IF NOT EXISTS captured_at    TIMESTAMPTZ;
ALTER TABLE revenue_days ADD COLUMN IF NOT EXISTS cutoff_at      TIMESTAMPTZ;
ALTER TABLE revenue_days ADD COLUMN IF NOT EXISTS capture_source TEXT;
ALTER TABLE revenue_days ADD COLUMN IF NOT EXISTS version        INTEGER NOT NULL DEFAULT 1;
ALTER TABLE revenue_days ADD COLUMN IF NOT EXISTS finalized_at   TIMESTAMPTZ;
ALTER TABLE revenue_days ADD COLUMN IF NOT EXISTS finalized_by   TEXT;
ALTER TABLE revenue_days ADD COLUMN IF NOT EXISTS billing_mode   TEXT;
ALTER TABLE revenue_days ADD COLUMN IF NOT EXISTS net_epoch_id   BIGINT;
ALTER TABLE revenue_days ADD COLUMN IF NOT EXISTS bonus_epoch_id BIGINT;
ALTER TABLE revenue_days ADD COLUMN IF NOT EXISTS updated_at     TIMESTAMPTZ;

-- 2) Dữ liệu cũ: gắn nhãn 'final' + lấy created_at làm giờ chốt --------------
--    KHÔNG đổi net_cum / bonus_cum / net_part / bonus_part / ảnh.
UPDATE revenue_days
   SET captured_at = COALESCE(captured_at, created_at),
       finalized_at = COALESCE(finalized_at, created_at),
       capture_source = COALESCE(capture_source, 'legacy')
 WHERE captured_at IS NULL OR capture_source IS NULL;

-- 3) billing_mode cho dữ liệu cũ: chỉ là nhãn đọc, KHÔNG dùng để tính lại tiền
UPDATE revenue_days rd
   SET billing_mode = CASE WHEN s.mode = 'flat' THEN 'flat' ELSE 'app' END
  FROM shifts s
 WHERE s.id = rd.shift_id AND rd.billing_mode IS NULL;

-- 4) Lịch sử sửa (audit) — không bao giờ xoá, không bao giờ ghi đè -----------
CREATE TABLE IF NOT EXISTS revenue_day_revisions (
    id              BIGSERIAL PRIMARY KEY,
    revenue_day_id  INTEGER REFERENCES revenue_days(id) ON DELETE CASCADE,
    shift_id        INTEGER NOT NULL,
    day             DATE    NOT NULL,
    version         INTEGER NOT NULL,
    before_data     JSONB,
    after_data      JSONB,
    actor_type      TEXT    NOT NULL,           -- driver | owner | system
    actor_id        BIGINT,
    reason          TEXT,
    request_id      UUID,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_revday_rev_shift_day ON revenue_day_revisions (shift_id, day);

-- 5) Chống ghi trùng (idempotency) — khoá thật nằm ở DB, không phải JS ------
CREATE TABLE IF NOT EXISTS revenue_day_submissions (
    id             BIGSERIAL PRIMARY KEY,
    request_id     UUID NOT NULL UNIQUE,
    shift_id       INTEGER NOT NULL,
    day            DATE,
    payload_hash   TEXT,
    result_version INTEGER,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_revday_sub_shift ON revenue_day_submissions (shift_id);

-- 6) Mỗi tài xế chỉ 1 ca mở; mỗi xe chỉ 1 ca mở (bàn giao phải đóng ca cũ) ---
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_shift_per_driver
    ON shifts (driver_id) WHERE status = 'open';
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_shift_per_vehicle
    ON shifts (vehicle_id) WHERE status = 'open';
