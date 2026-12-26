-- Dữ liệu khởi tạo: 1 xe + 2 tài xế (thầy sửa tên/biển số sau trong DB hoặc báo em)
INSERT INTO vehicles (plate, model, qr_code, odometer_start, status)
VALUES ('30F-XXXXX', 'VinFast VF5', 'HF-VF5-001', 0, 'active')
ON CONFLICT (plate) DO NOTHING;

INSERT INTO drivers (full_name, phone, login_token, share_percent, status) VALUES
  ('Tài xế A', '0900000001', 'tok-a-0000000001', 50, 'active'),
  ('Tài xế B', '0900000002', 'tok-b-0000000002', 50, 'active')
ON CONFLICT (phone) DO NOTHING;
