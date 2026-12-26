#!/usr/bin/env python3
"""Đồng bộ vi phạm phạt nguội (từ csgt_lookup.py) vào hệ thống quản lý xe.

- Đọc JSON của csgt_lookup.py (qua stdin hoặc file)
- Bỏ qua vi phạm đã có (trùng giờ + địa điểm)
- Gán tài xế theo ca: giờ khách thuê → ca tài xế (±3 phút giao ca) → chưa gán
- Gửi Telegram cho chủ xe khi có vi phạm mới

Dùng: python3 csgt_lookup.py | python3 fines_sync.py
"""
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime

import psycopg
from psycopg.rows import dict_row

TOKEN_FILE = "/root/rental-system/.env"


def _env(key: str) -> str:
    try:
        for line in open(TOKEN_FILE, encoding="utf-8"):
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    return ""


DB = os.environ.get("DATABASE_URL") or \
    f"postgresql://rental:{_env('POSTGRES_PASSWORD')}@127.0.0.1:5443/rental"
DRY_RUN = os.environ.get("DRY_RUN", "") not in ("", "0", "false")
OWNER_CHAT = 123456789
GRACE_MIN = 3          # dung sai giao ca
VEHICLE_PLATE = "30A12345"


def db():
    return psycopg.connect(DB, row_factory=dict_row, autocommit=True)


def bot_token() -> str:
    return os.environ.get("TELEGRAM_TOKEN") or _env("TELEGRAM_TOKEN") or _env("BOT_TOKEN")


def send(text: str):
    if DRY_RUN:
        print("--- [DRY_RUN] Telegram sẽ gửi ---\n" + text + "\n--- hết ---")
        return
    tok = bot_token()
    if not tok:
        print("[cảnh báo] không có BOT_TOKEN, không gửi Telegram", file=sys.stderr)
        return
    data = urllib.parse.urlencode({
        "chat_id": OWNER_CHAT, "text": text,
        "parse_mode": "HTML", "disable_web_page_preview": "true",
    }).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=20)
    except Exception as e:
        print(f"[cảnh báo] gửi Telegram lỗi: {e}", file=sys.stderr)


def vnd(n: int) -> str:
    return f"{int(n):,}".replace(",", ".") + "đ"


def parse_time(s: str):
    """Đọc giờ vi phạm từ chuỗi kiểu '10:35 27/11/2026' hoặc '2026-11-27 10:35:00'."""
    s = (s or "").strip()
    pats = [
        (r"(\d{1,2})[:h](\d{2})\s*,?\s*(?:ngày\s*)?(\d{1,2})/(\d{1,2})/(\d{4})",
         lambda m: f"{m[5]}-{int(m[4]):02d}-{int(m[3]):02d} {int(m[1]):02d}:{m[2]}:00"),
        (r"(\d{1,2})/(\d{1,2})/(\d{4})\s*(\d{1,2})[:h](\d{2})",
         lambda m: f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d} {int(m[4]):02d}:{m[5]}:00"),
        (r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})",
         lambda m: f"{m[1]}-{m[2]}-{m[3]} {m[4]}:{m[5]}:00"),
    ]
    for pat, f in pats:
        m = re.search(pat, s)
        if m:
            try:
                return f(m)
            except Exception:
                continue
    return None


def parse_amount(joined: str) -> int:
    m = re.search(r"(\d{1,3}(?:[.,]\d{3})+|\d{6,9})\s*(?:đ|VNĐ|VND|đồng)?", joined or "")
    if not m:
        return 0
    raw = re.sub(r"[.,]", "", m.group(1))
    try:
        v = int(raw)
        return v if 50_000 <= v <= 100_000_000 else 0
    except Exception:
        return 0


def assign(conn, vehicle_id: int, when: str):
    """Trả về (driver_id, shift_id, confidence, in_rental, note)."""
    # 1) trong cửa sổ khách thuê xe → trừ tài xế giao xe
    rent = conn.execute("""
        SELECT flat_driver_id, rental_customer FROM day_plans
        WHERE vehicle_id=%s AND rental_start IS NOT NULL AND rental_end IS NOT NULL
          AND %s::timestamptz BETWEEN rental_start AND rental_end
        ORDER BY rental_start DESC LIMIT 1""", (vehicle_id, when)).fetchone()
    if rent and rent["flat_driver_id"]:
        return rent["flat_driver_id"], None, "rental", True, "trong giờ khách thuê xe"

    # 2) trong ca tài xế (± dung sai giao ca) — so sánh hoàn toàn trong SQL
    sh = conn.execute("""
        SELECT id, driver_id,
               CASE WHEN %s::timestamptz BETWEEN started_at + interval '5 minutes'
                                          AND COALESCE(ended_at, now()) - interval '5 minutes'
                    THEN 'high' ELSE 'overlap' END AS conf,
               (started_at - make_interval(mins => %s)) <= %s::timestamptz AS ok
        FROM shifts
        WHERE vehicle_id=%s
          AND %s::timestamptz BETWEEN started_at - make_interval(mins => %s)
                              AND COALESCE(ended_at, now()) + make_interval(mins => %s)
        ORDER BY abs(extract(epoch FROM (started_at - %s::timestamptz)))
        LIMIT 1""", (when, GRACE_MIN, when, vehicle_id, when, GRACE_MIN, GRACE_MIN, when)).fetchone()
    if sh and sh["ok"]:
        return sh["driver_id"], sh["id"], sh["conf"], False, None
    return None, None, "no_shift", False, None


def main() -> int:
    raw = sys.stdin.read() if not sys.argv[1:] else open(sys.argv[1], encoding="utf-8").read()
    try:
        data = json.loads(raw)
    except Exception:
        print("Không đọc được JSON từ csgt_lookup.py", file=sys.stderr)
        return 2

    status = data.get("status")
    qrem = data.get("quota_remaining")
    qtxt = f" (còn {qrem}/3 lượt hôm nay)" if isinstance(qrem, int) else ""
    if status == "quota":
        print(f"Hết lượt tra cứu trong ngày — bỏ qua lần này{qtxt}")
        return 0
    if status == "need_login":
        send("⚠️ <b>Tra phạt nguội</b>: phiên VNeTraffic mức 2 đã hết hạn.\n"
             "Thầy nhắn em <i>“đăng nhập lại VNeTraffic”</i> là em vào lại bằng vault ạ.\n"
             "<i>Hệ thống không tự tra được cho tới khi đăng nhập lại.</i>")
        return 0
    if status == "browser_error":
        send("⚠️ <b>Tra phạt nguội</b>: không mở được trình duyệt tra cứu (lỗi hạ tầng).\n"
             f"<code>{(data.get('text') or '')[:200]}</code>")
        return 1
    if status in ("error", "parse_error"):
        send("⚠️ <b>Tra phạt nguội lỗi</b> — chưa đọc được kết quả từ trang CSGT.\n"
             f"<code>{(data.get('text') or '')[:200]}</code>")
        return 1
    if status == "no_violation":
        print(f"Không có vi phạm mới{qtxt}")
        return 0

    rows = data.get("rows") or []
    new_items = []
    with db() as conn:
        veh = conn.execute("SELECT id FROM vehicles WHERE plate=%s LIMIT 1", (VEHICLE_PLATE,)).fetchone()
        if not veh:
            veh = conn.execute("SELECT id FROM vehicles ORDER BY id LIMIT 1").fetchone()
        vid = veh["id"]

        # Mốc bắt đầu theo dõi phạt nguội (settings) — vi phạm trước mốc thì treo lại, không tính vào 2 tài xế hiện tại
        try:
            _tr = conn.execute("SELECT value FROM settings WHERE key='fines_tracking_from'").fetchone()
        except Exception:
            _tr = None
        TRACK_FROM = ((_tr["value"] if _tr else "") or os.environ.get("FINES_TRACKING_FROM", "") or "").strip() or None
        if TRACK_FROM:
            print(f"[mốc theo dõi] chỉ tính vi phạm từ {TRACK_FROM}", file=sys.stderr)

        for r in rows:
            m = r.get("map") or {}
            joined = r.get("joined") or " | ".join(r.get("cells") or [])
            t_raw = next((v for k, v in m.items() if re.search(r"thời gian|ngày|time", k, re.I)), joined)
            when = parse_time(t_raw) or parse_time(joined)
            if not when:
                print(f"[bỏ qua] không đọc được giờ vi phạm: {joined[:80]}", file=sys.stderr)
                continue
            def pick(*pats, exclude=None):
                """Lấy giá trị cột khớp mẫu, bỏ qua cột bị loại trừ."""
                for k, v in m.items():
                    if exclude and re.search(exclude, k, re.I):
                        continue
                    for pat in pats:
                        if re.search(pat, k, re.I) and (v or "").strip():
                            return v.strip()
                return None

            location = pick(r"địa điểm", r"nơi vi phạm", r"vị trí", r"đoạn đường")
            violation = pick(r"hành vi", r"nội dung", r"lỗi vi phạm", r"^lỗi$",
                             exclude=r"thời gian|ngày|biển|địa điểm|đơn vị|trạng thái")
            if not violation or violation == location or parse_time(violation):
                cells = [c for c in (r.get("cells") or []) if c and not parse_time(c) and c != location]
                violation = max(cells, key=len) if cells else joined
            amount = parse_amount(joined)

            if TRACK_FROM and str(when)[:10] < TRACK_FROM:
                print(f"[treo] vi phạm {str(when)[:10]} trước mốc {TRACK_FROM} — bỏ qua (tài xế trước)", file=sys.stderr)
                continue

            dup = conn.execute("""
                SELECT id FROM fines
                WHERE vehicle_id=%s AND violated_at=%s::timestamptz
                  AND COALESCE(location,'')=COALESCE(%s,'')""",
                (vid, when, location)).fetchone()
            if dup:
                continue

            did, sid, conf, in_rental, note = assign(conn, vid, when)
            row = conn.execute("""
                INSERT INTO fines(vehicle_id, violated_at, location, violation, amount, plate,
                                  source, assigned_driver, assigned_shift, confidence, in_rental,
                                  rental_note, raw)
                VALUES(%s,%s,%s,%s,%s,%s,'csgt',%s,%s,%s,%s,%s,%s::jsonb)
                RETURNING id""",
                (vid, when, location, (violation or "")[:500], amount, VEHICLE_PLATE,
                 did, sid, conf, in_rental, note, json.dumps(r, ensure_ascii=False))).fetchone()
            dname = None
            if did:
                dname = conn.execute("SELECT full_name FROM drivers WHERE id=%s", (did,)).fetchone()["full_name"]
            new_items.append({"id": row["id"], "when": when, "location": location,
                              "violation": (violation or "")[:160], "amount": amount,
                              "driver": dname, "confidence": conf})

    if not new_items:
        print("Không có vi phạm mới")
        return 0

    lines = [f"🚨 <b>PHẠT NGUỘI MỚI</b> · {len(new_items)} vi phạm · xe {VEHICLE_PLATE}", ""]
    for it in new_items:
        d = it["driver"] or "chưa gán được tài xế"
        conf = {"high": "chắc chắn", "overlap": "sát giờ giao ca", "rental": "giờ khách thuê",
                "no_shift": "ngoài ca"}.get(it["confidence"], it["confidence"])
        lines.append(f"🕒 <b>{it['when'][:16].replace('-', '/')}</b> · {it['location'] or 'không rõ địa điểm'}")
        lines.append(f"   ▸ {(it['violation'] or '')[:150]}")
        if it["amount"]:
            lines.append(f"   ▸ Tiền: <b>{vnd(it['amount'])}</b>")
        lines.append(f"   ▸ Người chịu: <b>{d}</b> ({conf})")
        lines.append("")
    lines.append("Vào web → Nhập liệu để bổ sung số tiền / xác nhận ạ.")
    send("\n".join(lines))
    print(f"Đã thêm {len(new_items)} vi phạm và báo Telegram")
    return 0


if __name__ == "__main__":
    sys.exit(main())
