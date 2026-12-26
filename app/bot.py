#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bot Telegram quản lý xe 30A-12345 — CÓ PHÂN QUYỀN.

Vai trò:
  owner : xem mọi báo cáo + quản lý quyền người dùng bot
  entry : CHỈ nhập liệu (ghi tiền tài xế trả, ghi phạt nguội) — không xem thống kê

Lệnh owner  : /homnay /thang /ca /phat /nhaptien /ghiphat /capquyen /thuquyen /dsnguoidung /id /help
Lệnh entry  : /nhaptien /ghiphat /id /help
"""
import os
import re
import time
import json
import threading
import urllib.request
import urllib.parse
from datetime import date, datetime, timedelta

import psycopg
from psycopg.rows import dict_row

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
DB_DSN = os.environ.get("DATABASE_URL", "postgresql://rental:rental@db:5432/rental")
OWNER_IDS = {int(x) for x in os.environ.get("OWNER_CHAT_IDS", "").replace(" ", "").split(",") if x.strip().isdigit()}
WEB_URL = os.environ.get("WEB_URL", "https://xe.example.com")
API = f"https://api.telegram.org/bot{TOKEN}"

fmt = lambda n: f"{int(n or 0):,}".replace(",", ".")
STATE = {}


def db():
    return psycopg.connect(DB_DSN, row_factory=dict_row, autocommit=True)


def tg(method: str, **params):
    url = f"{API}/{method}"
    data = urllib.parse.urlencode(params).encode() if params else None
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=35) as r:
            return json.loads(r.read())
    except Exception as e:
        print(f"[tg] {method} lỗi: {e}", flush=True)
        return {"ok": False}


def send(chat_id, text: str, kb=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": "true"}
    if kb:
        p["reply_markup"] = json.dumps(kb)
    return tg("sendMessage", **p)


def owner_only_ids():
    """ID được phép nhận thông báo của chủ xe: có trong OWNER_CHAT_IDS **và**
    không thuộc về tài xế trong bot_users (role khác 'owner' hoặc có driver_id)."""
    try:
        with db() as conn:
            rows = conn.execute("SELECT chat_id, role, driver_id FROM bot_users").fetchall()
    except Exception:
        rows = []
    drivers = set()
    for r in rows:
        try:
            if r["driver_id"] or (r["role"] or "") != "owner":
                drivers.add(int(r["chat_id"]))
        except Exception:
            continue
    return [oid for oid in OWNER_IDS if oid not in drivers]


def broadcast(text: str):
    with db() as conn:
        rows = conn.execute("SELECT chat_id FROM bot_users WHERE role='owner' AND active").fetchall()
    for cid in {r["chat_id"] for r in rows} | OWNER_IDS:
        send(cid, text)


# ─────────────────────────── phân quyền ───────────────────────────
def init_bot_users():
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS bot_users (
            chat_id BIGINT PRIMARY KEY, name TEXT, role TEXT NOT NULL DEFAULT 'entry',
            active BOOLEAN NOT NULL DEFAULT TRUE, added_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        conn.execute("ALTER TABLE bot_users ADD COLUMN IF NOT EXISTS driver_id INT REFERENCES drivers(id)")
        for cid in OWNER_IDS:
            conn.execute("""INSERT INTO bot_users(chat_id, name, role, active) VALUES(%s,'Chủ xe','owner',TRUE)
                            ON CONFLICT (chat_id) DO UPDATE SET role='owner', active=TRUE""", (cid,))


def whoami(chat_id: int):
    with db() as conn:
        return conn.execute("SELECT chat_id, name, role, driver_id FROM bot_users WHERE chat_id=%s AND active",
                            (chat_id,)).fetchone()


def role_of(chat_id: int):
    r = whoami(chat_id)
    if r:
        return r["role"]
    return "owner" if chat_id in OWNER_IDS else None


def drivers_list():
    with db() as conn:
        return conn.execute("SELECT id, full_name FROM drivers WHERE status='active' ORDER BY id").fetchall()


def parse_money(text: str):
    t = text.lower().replace(" ", "").replace("đ", "").replace("vnd", "").replace(".", "").replace(",", "")
    m = re.search(r"(\d+(?:\.\d+)?)(tr|triệu|k|nghìn|nghin)?", t)
    if not m:
        return None
    val, unit = float(m.group(1)), (m.group(2) or "")
    if unit.startswith("tr"):
        val *= 1_000_000
    elif unit.startswith("k") or unit.startswith("ngh"):
        val *= 1_000
    return int(val) if val > 0 else None


def parse_dt(text: str):
    now = datetime.now()
    for f in ("%d/%m/%Y %H:%M", "%d/%m %H:%M", "%d/%m/%Y", "%d/%m", "%H:%M"):
        try:
            dt = datetime.strptime(text.strip(), f)
            if f == "%H:%M":
                return now.replace(hour=dt.hour, minute=dt.minute, second=0, microsecond=0)
            if f == "%d/%m":
                return dt.replace(year=now.year)
            return dt
        except ValueError:
            continue
    return None


# ─────────────────────────── báo cáo (chỉ owner) ───────────────────────────
def money_today() -> str:
    with db() as conn:
        rows = conn.execute("""
            SELECT d.full_name, s.id AS shift_id, s.started_at, s.ended_at, s.km_run,
                   COALESCE(rd.net_part,0) net, COALESCE(rd.bonus_part,0) bonus,
                   COALESCE(r.app_weekly_support,0) support, COALESCE(rd.outside_amount,0) outside,
                   COALESCE(r.mismatch_flag,FALSE) mismatch, r.app_ocr_net,
                   COALESCE(p.day_type,'share50') day_type, COALESCE(p.flat_fee,0) flat_fee,
                   ((s.started_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date <> rd.day) AS from_yesterday
            FROM revenue_days rd
            JOIN shifts s ON s.id = rd.shift_id
            JOIN drivers d ON d.id = s.driver_id
            LEFT JOIN revenues r ON r.shift_id = s.id
            LEFT JOIN day_plans p ON p.vehicle_id=s.vehicle_id AND p.day=rd.day
            WHERE rd.day = CURRENT_DATE ORDER BY s.started_at""").fetchall()
    if not rows:
        return "📭 <b>Hôm nay chưa có ca nào.</b>"
    out = ["📊 <b>DOANH THU HÔM NAY</b> " + datetime.now().strftime("%d/%m/%Y"), ""]
    tot_owner = tot_gross = 0
    for r in rows:
        gross = r["net"] + r["bonus"] + r["support"] + r["outside"]
        owner = 0 if r["day_type"] == "flat" else gross // 2
        tot_gross += gross
        tot_owner += owner
        gio = r["started_at"].strftime("%H:%M")
        gio += "–" + r["ended_at"].strftime("%H:%M") if r["ended_at"] else " → <i>chưa kết thúc</i>"
        out.append(f"<b>{r['full_name']}</b> · {gio} · {r['km_run'] or 0} km"
                   + (" · <i>tiếp từ hôm qua</i>" if r["from_yesterday"] else ""))
        out.append(f"   ròng {fmt(r['net'])} + thưởng {fmt(r['bonus'])} + ngoài {fmt(r['outside'])} = <b>{fmt(gross)}đ</b>")
        out.append(f"   → chủ xe: <b>{fmt(owner)}đ</b>"
                   + (" (ngày khoán)" if r["day_type"] == "flat" else " (chia 50/50)"))
        if r["mismatch"]:
            out.append(f"   ⚠️ lệch với ảnh (ảnh đọc: {fmt(r['app_ocr_net'])}đ)")
        out.append("")
    out.append(f"💰 Tổng doanh thu: <b>{fmt(tot_gross)}đ</b>")
    out.append(f"👤 Phần của thầy: <b>{fmt(tot_owner)}đ</b>")
    return "\n".join(out)


def month_report(month: str = None) -> str:
    month = month or date.today().strftime("%Y-%m")
    with db() as conn:
        drivers = conn.execute("SELECT id, full_name FROM drivers ORDER BY id").fetchall()
        out = [f"📅 <b>TỔNG KẾT THÁNG {month[5:7]}/{month[0:4]}</b>", ""]
        grand = 0
        for d in drivers:
            row = conn.execute("""
                SELECT COUNT(*) AS n, COALESCE(SUM(s.km_run),0) AS km,
                       COALESCE(SUM(CASE WHEN COALESCE(p.day_type,'share50')='share50'
                          THEN COALESCE(r.app_net_income,0)+COALESCE(r.app_bonus,0)
                               +COALESCE(r.app_weekly_support,0)+COALESCE(r.outside_amount,0) ELSE 0 END),0) AS shared
                FROM shifts s LEFT JOIN revenues r ON r.shift_id=s.id
                LEFT JOIN day_plans p ON p.vehicle_id=s.vehicle_id AND p.day=date(s.started_at)
                WHERE s.driver_id=%s AND s.status='closed' AND to_char(s.started_at,'YYYY-MM')=%s""",
                (d["id"], month)).fetchone()
            flat_unpaid = conn.execute("""SELECT COALESCE(SUM(p.flat_fee),0) AS s FROM shifts s
                JOIN day_plans p ON p.vehicle_id=s.vehicle_id AND p.day=date(s.started_at)
                WHERE s.driver_id=%s AND p.day_type='flat' AND p.flat_paid=FALSE
                  AND to_char(s.started_at,'YYYY-MM')=%s""", (d["id"], month)).fetchone()["s"]
            fines = conn.execute("SELECT COALESCE(SUM(amount),0) AS s FROM fines WHERE assigned_driver=%s AND status='open'",
                                 (d["id"],)).fetchone()["s"]
            paid = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM payments
                                   WHERE driver_id=%s AND to_char(paid_on,'YYYY-MM')=%s""",
                                (d["id"], month)).fetchone()["s"]
            oshare = int(row["shared"]) // 2
            grand += oshare
            out.append(f"<b>{d['full_name']}</b> · {row['n']} ca · {fmt(row['km'])} km")
            out.append(f"   chia 50/50 → thầy <b>{fmt(oshare)}đ</b>")
            if flat_unpaid:
                out.append(f"   khoán chưa thu: {fmt(flat_unpaid)}đ")
            if fines:
                out.append(f"   phạt nguội: {fmt(fines)}đ")
            bonus = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM monthly_bonuses
                                    WHERE driver_id=%s AND month=%s AND status='confirmed'""",
                                 (d["id"], month)).fetchone()["s"]
            bonus_pending = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM monthly_bonuses
                                            WHERE driver_id=%s AND month=%s AND status='pending'""",
                                         (d["id"], month)).fetchone()["s"]
            if bonus:
                grand += int(bonus) // 2      # thưởng tháng cũng chia 50/50
                out.append(f"   thưởng tháng: {fmt(bonus)}đ → thầy {fmt(int(bonus) // 2)}đ")
            if bonus_pending:
                out.append(f"   🎁 chờ duyệt: {fmt(bonus_pending)}đ")
            if paid:
                out.append(f"   đã trả: {fmt(paid)}đ")
            out.append(f"   ➜ còn phải trả: <b>{fmt(oshare + int(flat_unpaid) + int(fines) + int(bonus) // 2 - int(paid))}đ</b>")
            out.append("")
        flat_in = conn.execute("""SELECT COALESCE(SUM(flat_fee),0) AS s FROM day_plans
                                  WHERE day_type='flat' AND flat_paid AND to_char(day,'YYYY-MM')=%s""",
                               (month,)).fetchone()["s"]
        out.append(f"💵 Khoán thu ngay: <b>{fmt(flat_in)}đ</b>")
        out.append(f"💰 <b>TỔNG THU NHẬP: {fmt(grand + int(flat_in))}đ</b>")
        return "\n".join(out)


def open_shifts() -> str:
    with db() as conn:
        rows = conn.execute("""SELECT d.id AS did, d.full_name, s.started_at, s.odo_start FROM shifts s
            JOIN drivers d ON d.id=s.driver_id WHERE s.status='open' ORDER BY s.started_at""").fetchall()
    if not rows:
        return "✅ Không có ca nào đang mở."
    out = ["⏱️ <b>CA ĐANG MỞ</b>", ""]
    for r in rows:
        mins = int((datetime.now(r["started_at"].tzinfo) - r["started_at"]).total_seconds() // 60)
        out.append(f"• <b>{r['full_name']}</b> (ID {r['did']}) · từ {r['started_at'].strftime('%H:%M %d/%m')} "
                   f"({mins // 60}h{mins % 60:02d}') · km đầu {r['odo_start']}")
    return "\n".join(out)


def fines_report() -> str:
    with db() as conn:
        rows = conn.execute("""SELECT f.*, d.full_name FROM fines f LEFT JOIN drivers d ON d.id=f.assigned_driver
            WHERE f.status='open' ORDER BY f.violated_at DESC LIMIT 10""").fetchall()
    if not rows:
        return "✅ Không có phạt nguội nào chưa xử lý."
    out = ["🚨 <b>PHẠT NGUỘI CHƯA XỬ LÝ</b>", ""]
    for r in rows:
        out.append(f"• {r['violated_at'].strftime('%H:%M %d/%m')} · <b>{fmt(r['amount'])}đ</b>"
                   + (f" · {r['violation']}" if r["violation"] else ""))
        out.append(f"   tài xế: {r['full_name'] or '<i>chưa gán</i>'} ({r['confidence']})")
    return "\n".join(out)


def my_income(did: int) -> str:
    """Thu nhập của chính tài xế: hôm nay + tháng + mỗi giờ + mỗi km."""
    m = date.today().strftime("%Y-%m")
    with db() as conn:
        d = conn.execute("SELECT * FROM drivers WHERE id=%s", (did,)).fetchone()
        rows = conn.execute("""
            SELECT s.started_at, s.ended_at, COALESCE(s.km_run,0) AS km,
                   COALESCE(r.app_net_income,0) AS net, COALESCE(r.app_bonus,0) AS bonus,
                   COALESCE(r.app_weekly_support,0) AS support, COALESCE(r.outside_amount,0) AS outside,
                   r.online_hours, COALESCE(p.day_type,'share50') AS day_type
            FROM shifts s LEFT JOIN revenues r ON r.shift_id=s.id
            LEFT JOIN day_plans p ON p.vehicle_id=s.vehicle_id AND p.day=date(s.started_at)
            WHERE s.driver_id=%s AND s.status='closed' AND to_char(s.started_at,'YYYY-MM')=%s
            ORDER BY s.started_at""", (did, m)).fetchall()
        fines = conn.execute("SELECT COALESCE(SUM(amount),0) AS s FROM fines WHERE assigned_driver=%s AND status='open'",
                             (did,)).fetchone()["s"]
        bonus = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM monthly_bonuses
                                WHERE driver_id=%s AND month=%s AND status='confirmed'""", (did, m)).fetchone()["s"]
        paid = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM payments
                               WHERE driver_id=%s AND to_char(paid_on,'YYYY-MM')=%s""", (did, m)).fetchone()["s"]

    gross_of = lambda r: int(r["net"]) + int(r["bonus"]) + int(r["support"]) + int(r["outside"])
    # ngày khoán: tài xế chỉ giữ tiền chạy ngoài (app thuộc chủ xe)
    mine_of = lambda r: int(r["outside"]) if r["day_type"] == "flat" else gross_of(r) // 2
    gross = sum(gross_of(r) for r in rows)
    mine = sum(mine_of(r) for r in rows)
    km = sum(int(r["km"] or 0) for r in rows)
    hours = sum(float(r["online_hours"] or 0) for r in rows)
    if not hours:
        hours = sum(((r["ended_at"] - r["started_at"]).total_seconds() / 3600
                     for r in rows if r["ended_at"]), 0.0)
    today_rows = [r for r in rows if r["started_at"].date() == date.today()]
    t_gross = sum(gross_of(r) for r in today_rows)
    t_mine = sum(mine_of(r) for r in today_rows)
    share = int(d["share_percent"]) / 100
    owner_part = sum(gross_of(r) - mine_of(r) for r in rows)
    owe = owner_part + (int(bonus) - int(int(bonus) * share)) + int(fines) - int(paid)
    # nợ các THÁNG TRƯỚC (chưa trả) — cộng vào công nợ phải thanh toán
    prev_owe = 0
    with db() as _c:
        for pr in _c.execute("""
                SELECT to_char(rd.day,'YYYY-MM') AS m,
                       COALESCE(SUM((rd.net_part + rd.bonus_part + rd.outside_amount) / 2), 0) AS half
                  FROM revenue_days rd
                 WHERE rd.driver_id=%s AND to_char(rd.day,'YYYY-MM') < %s
                 GROUP BY 1 ORDER BY 1""", (did, m)).fetchall():
            b_prev = _c.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM monthly_bonuses
                                    WHERE driver_id=%s AND month=%s AND status='confirmed'""",
                                (did, pr["m"])).fetchone()["s"]
            p_prev = _c.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM payments
                                    WHERE driver_id=%s AND to_char(paid_on,'YYYY-MM')=%s""",
                                (did, pr["m"])).fetchone()["s"]
            prev_owe += int(pr["half"]) + int(b_prev) // 2 - int(p_prev)
    owe_total = owe + prev_owe
    out = [f"📊 <b>THU NHẬP CỦA TÔI · {d['full_name']}</b>", "",
           f"<b>Hôm nay</b>: {fmt(t_mine)}đ"
           + (f" · doanh thu {fmt(t_gross)}đ · {len(today_rows)} ca" if today_rows else " · chưa có ca"),
           "",
           f"<b>Tháng {m[5:7]}/{m[0:4]}</b> · {len(rows)} ca · {fmt(km)} km · {str(round(hours,1)).replace('.', ',')} giờ",
           f"• Doanh thu phát sinh: {fmt(gross)}đ",
           f"• Tôi hưởng: <b>{fmt(mine)}đ</b>"]
    if hours:
        out.append(f"• Tôi kiếm mỗi giờ: {fmt(int(mine / hours))}đ")
    if km:
        out.append(f"• Tôi kiếm mỗi km: {fmt(int(mine / km))}đ")
    if bonus:
        out.append(f"• Thưởng tháng: {fmt(bonus)}đ → tôi hưởng {fmt(int(int(bonus) * share))}đ")
    if fines:
        out.append(f"• Phạt nguội (tự chịu, tính riêng): {fmt(fines)}đ")
    out += ["", f"Đã trả chủ xe: {fmt(paid)}đ",
            f"➜ <b>Còn phải trả chủ xe: {fmt(owe_total)}đ</b>"]
    if prev_owe:
        out.append(f"   (trong đó nợ tháng trước: {fmt(prev_owe)}đ)")
    return "\n".join(out)


def my_month(did: int) -> str:
    return my_income(did)


# ─────────────────────────── nhập liệu ───────────────────────────
SKIP = {"0", "-", "khong", "không", "bo qua", "bỏ qua", "ko", "skip"}


def shift_revenue_summary(st: dict, day_type: str, flat_fee: int) -> str:
    gross = int(st["net"]) + int(st.get("bonus") or 0) + int(st.get("outside") or 0)
    if day_type == "flat":
        owner_line = f"ngày khoán {fmt(flat_fee)}đ (thu riêng)"
        owner = flat_fee
    else:
        owner = gross // 2
        owner_line = "chia 50/50"
    return (f"ròng <b>{fmt(st['net'])}đ</b> + thưởng <b>{fmt(st.get('bonus') or 0)}đ</b>"
            f" + ngoài <b>{fmt(st.get('outside') or 0)}đ</b> = <b>{fmt(gross)}đ</b>\n"
            f"→ chủ xe: <b>{fmt(owner)}đ</b> ({owner_line})")


def save_revenue(chat_id: int, st: dict):
    with db() as conn:
        d = conn.execute("SELECT id, full_name FROM drivers WHERE id=%s", (st["driver_id"],)).fetchone()
        shift = conn.execute("""SELECT * FROM shifts WHERE driver_id=%s AND status='open'
                                ORDER BY id DESC LIMIT 1""", (d["id"],)).fetchone()
        odo_end = None
        if st.get("km"):
            base = shift["odo_start"] if shift else 0
            odo_end = (base or 0) + int(st["km"])
        _prev, _prevb = 0, 0
        if shift:
            # ca qua 00:00 → phải đóng trên web để tách số theo từng ngày
            _cross = conn.execute("""SELECT GREATEST(0, ((NOW() AT TIME ZONE 'Asia/Ho_Chi_Minh')::date
                                        - (started_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date)) AS d
                                     FROM shifts WHERE id=%s""", (shift["id"],)).fetchone()["d"]
            if int(_cross or 0) > 0:
                STATE.pop(chat_id, None)
                send(chat_id, "⚠️ <b>Ca này chạy qua 00:00 (sang ngày mới)</b> nên phải nhập số của "
                              "TỪNG NGÀY — mở web để kết thúc ca ạ:\n" + (WEB_URL or "") + "/taixe")
                return
            _p = conn.execute("""SELECT COALESCE(SUM(net_part),0) AS n, COALESCE(SUM(bonus_part),0) AS b
                                 FROM revenue_days WHERE driver_id=%s AND day=CURRENT_DATE
                                   AND shift_id <> %s""", (d["id"], shift["id"])).fetchone()
            _prev, _prevb = int(_p["n"]), int(_p["b"])
            if int(st["net"]) < _prev or int(st.get("bonus") or 0) < _prevb:
                STATE.pop(chat_id, None)
                send(chat_id, f"⚠️ Hôm nay đã khai <b>{fmt(_prev)}đ</b> ròng"
                              f" + thưởng <b>{fmt(_prevb)}đ</b> ở ca trước.\n"
                              f"Số bạn nhập nhỏ hơn phần đã khai → nhập <b>số LŨY KẾ trên app</b>, "
                              f"hoặc kết thúc ca trên web:\n" + (WEB_URL or "") + "/taixe")
                return
            conn.execute("""UPDATE shifts SET ended_at=NOW(), odo_end=COALESCE(%s,odo_end),
                            note=COALESCE(note,'nhập qua bot'), status='closed' WHERE id=%s""",
                         (odo_end, shift["id"]))
            sid = shift["id"]
        else:
            vid = conn.execute("SELECT id FROM vehicles WHERE status='active' ORDER BY id LIMIT 1").fetchone()["id"]
            sid = conn.execute("""INSERT INTO shifts(vehicle_id,driver_id,started_at,ended_at,odo_start,odo_end,note,status)
                VALUES(%s,%s,%s,NOW(),0,%s,'nhập qua bot','closed') RETURNING id""",
                (vid, d["id"], st.get("start") or datetime.now(), odo_end)).fetchone()["id"]
        _net_part = max(0, int(st["net"]) - _prev)
        _bonus_part = max(0, int(st.get("bonus") or 0) - _prevb)
        conn.execute("""INSERT INTO revenues(shift_id, app_net_income, app_bonus, app_weekly_support,
                        outside_amount, declared_by) VALUES(%s,%s,%s,0,%s,%s)
                        ON CONFLICT (shift_id) DO UPDATE SET app_net_income=EXCLUDED.app_net_income,
                        app_bonus=EXCLUDED.app_bonus, outside_amount=EXCLUDED.outside_amount""",
                     (sid, _net_part, _bonus_part,
                      int(st.get("outside") or 0), d["id"]))
        conn.execute("""INSERT INTO revenue_days(shift_id, driver_id, day, net_cum, bonus_cum,
                            outside_amount, net_part, bonus_part)
                        VALUES(%s,%s,CURRENT_DATE,%s,%s,%s,%s,%s)
                        ON CONFLICT (shift_id, day) DO UPDATE
                        SET net_cum=EXCLUDED.net_cum, bonus_cum=EXCLUDED.bonus_cum,
                            outside_amount=EXCLUDED.outside_amount,
                            net_part=EXCLUDED.net_part, bonus_part=EXCLUDED.bonus_part""",
                     (sid, d["id"], int(st["net"]), int(st.get("bonus") or 0),
                      int(st.get("outside") or 0), _net_part, _bonus_part))
        plan = conn.execute("""SELECT * FROM day_plans WHERE vehicle_id=(SELECT vehicle_id FROM shifts WHERE id=%s)
                               AND day=(SELECT date(started_at) FROM shifts WHERE id=%s)""", (sid, sid)).fetchone()
    day_type = (plan or {}).get("day_type", "share50")
    flat_fee = int((plan or {}).get("flat_fee") or 0)
    STATE.pop(chat_id, None)
    send(chat_id, f"✅ <b>Đã ghi doanh thu ca</b> · {d['full_name']}\n"
                  + shift_revenue_summary(st, day_type, flat_fee),
         {"inline_keyboard": [[{"text": "« Menu", "callback_data": "nav:menu"}]]})


COMMANDS = {
    # thứ tự = mức dùng thường xuyên: xem → nhập → quản lý
    "owner": [
        ("homnay", "1️⃣ Xem doanh thu hôm nay"),
        ("thang", "2️⃣ Chốt tháng"),
        ("nhap", "3️⃣ Nhập doanh thu ca"),
        ("thuong", "4️⃣ Thưởng tháng"),
        ("vao", "▶️ Khai báo vào ca"),
        ("tien", "5️⃣ Tài xế trả tiền"),
        ("phat", "6️⃣ Phạt nguội"),
        ("menu", "☰ Tất cả chức năng"),
        ("help", "❓ Hướng dẫn"),
    ],
    "entry": [
        ("vao", "▶️ Khai báo vào ca"),
        ("nhap", "Nhập doanh thu ca"),
        ("thuong", "Thưởng tháng"),
        ("tien", "Tài xế trả tiền"),
        ("phat", "Phạt nguội"),
        ("menu", "☰ Tất cả chức năng"),
        ("help", "❓ Hướng dẫn"),
    ],
    "driver": [
        ("vao", "▶️ Vào ca (khai báo bắt đầu)"),
        ("ra", "⏹ Hết ca (khai báo kết thúc)"),
        ("cuatoi", "Thu nhập của tôi"),
        ("menu", "☰ Menu"),
        ("help", "❓ Hướng dẫn"),
    ],
}

# lệnh viết tắt -> lệnh chuẩn
ALIAS = {
    "/nhap": "/nhapdoanhthu", "/doanhthu": "/nhapdoanhthu", "/nhapca": "/nhapdoanhthu",
    "/tien": "/nhaptien", "/tra": "/nhaptien",
    "/thuongthang": "/thuong",
    "/batdau": "/start",
    "/vaoca": "/vao", "/vaolam": "/vao", "/checkin": "/vao",
    "/hethan": "/ra", "/ketthuc": "/ra", "/checkout": "/ra",
}

# nhãn bàn phím dưới khung chat -> lệnh
LABELS = {
    "📊 Hôm nay": "/homnay",
    "📅 Chốt tháng": "/thang",
    "📝 Nhập doanh thu": "/nhapdoanhthu",
    "🎁 Thưởng tháng": "/thuong",
    "💰 Tài xế trả tiền": "/nhaptien",
    "🚨 Phạt nguội": "/phat",
    "⏱️ Ca đang mở": "/ca",
    "☰ Menu": "/menu",
    "❓ Trợ giúp": "/help",
    "📊 Thu nhập của tôi": "/cuatoi",
    "📊 Của tôi": "/cuatoi",
    "▶️ Vào ca": "/vao",
    "⏹ Hết ca": "/ra",
}


def send_close_form(chat_id: int, driver_id: int):
    """Tài xế bấm 'Hết ca' → mở FORM web (bắt buộc ảnh + số từng ngày).

    Không cho bot đóng ca bằng vài con số: ca qua 00:00 và ảnh từng ngày
    chỉ xử lý đúng trên form web.
    """
    try:
        with db() as conn:
            d = conn.execute("SELECT login_token FROM drivers WHERE id=%s", (driver_id,)).fetchone()
            op = conn.execute("""SELECT id,
                                        to_char(started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','HH24:MI dd/mm') AS vao,
                                        ((started_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date
                                          < (now() AT TIME ZONE 'Asia/Ho_Chi_Minh')::date) AS cross
                                 FROM shifts WHERE driver_id=%s AND status='open'
                                 ORDER BY id DESC LIMIT 1""", (driver_id,)).fetchone()
    except Exception as e:
        send(chat_id, f"Lỗi đọc dữ liệu: {type(e).__name__}")
        return
    if not op:
        send(chat_id, "⏹ Bạn không có ca nào đang mở ạ. Bấm <b>▶️ Vào ca</b> khi bắt đầu chạy.")
        return
    url = f"{WEB_URL}/c/{d['login_token']}"
    txt = (f"⏹ <b>Kết thúc ca #{op['id']}</b> (vào lúc {op['vao']})\n\n"
           "Cần gửi <b>ảnh màn hình thu nhập + ảnh thưởng</b> của từng ngày kèm số tiền, "
           "nên phải làm trên form:\n"
           + ("⚠️ <b>Ca này chạy qua ngày mới</b> — form sẽ yêu cầu nhập đủ từng ngày.\n" if op["cross"] else "")
           + "\nBấm nút bên dưới để mở form ạ.")
    send(chat_id, txt, {"inline_keyboard": [[{"text": "⏹ Mở form kết thúc ca", "url": url}]]})


def reply_kb(role: str):
    """Bàn phím nút cố định dưới khung chat — 2 cột, việc hay làm ở trên."""
    if role == "owner":
        rows = [["📊 Hôm nay", "📅 Chốt tháng"],
                ["📝 Nhập doanh thu", "🎁 Thưởng tháng"],
                ["💰 Tài xế trả tiền", "🚨 Phạt nguội"],
                ["⏱️ Ca đang mở", "☰ Menu"]]
    elif role == "driver":
        rows = [["▶️ Vào ca", "⏹ Hết ca"],
                ["📊 Thu nhập của tôi", "❓ Trợ giúp"],
                ["☰ Menu"]]
    else:
        rows = [["▶️ Vào ca", "📝 Nhập doanh thu"],
                ["🎁 Thưởng tháng", "💰 Tài xế trả tiền"],
                ["🚨 Phạt nguội", "☰ Menu"],
                ["❓ Trợ giúp"]]
    return {"keyboard": [[{"text": t} for t in row] for row in rows],
            "resize_keyboard": True, "is_persistent": True}


def set_commands(role: str, chat_id: int = None):
    """Khai báo menu lệnh (nút '/' trong Telegram) cho 1 người hoặc mặc định."""
    cmds = [{"command": c, "description": d} for c, d in COMMANDS.get(role, COMMANDS["entry"])]
    p = {"commands": json.dumps(cmds, ensure_ascii=False)}
    p["scope"] = json.dumps({"type": "chat", "chat_id": chat_id} if chat_id else {"type": "default"})
    return tg("setMyCommands", **p)


# ── menu 2 tầng: menu chính gọn, bấm vào nhóm mới hiện chi tiết ──
BACK = {"inline_keyboard": [[{"text": "« Về menu", "callback_data": "nav:menu"}]]}


def menu_kb(role: str):
    if role == "driver":
        return {"inline_keyboard": [
            [{"text": "▶️ Vào ca", "callback_data": "act:mystart"},
             {"text": "⏹ Hết ca", "callback_data": "act:myrev"}],
            [{"text": "📊 Thu nhập của tôi", "callback_data": "my:month"}],
            [{"text": "❓ Hướng dẫn", "callback_data": "nav:help"}],
        ]}
    if role == "owner":
        return {"inline_keyboard": [
            [{"text": "📊 Báo cáo & thống kê", "callback_data": "nav:rep"}],
            [{"text": "📝 Nhập liệu", "callback_data": "nav:entry"}],
            [{"text": "🔧 Quản lý", "callback_data": "nav:adm"}],
            [{"text": "🌐 Trang quản trị", "url": f"{WEB_URL}/admin"},
             {"text": "❓ Hướng dẫn", "callback_data": "nav:help"}],
        ]}
    return {"inline_keyboard": [
        [{"text": "📝 Nhập doanh thu ca", "callback_data": "act:rev"}],
        [{"text": "🎁 Thưởng tháng", "callback_data": "act:bonus"}],
        [{"text": "💰 Ghi tiền tài xế trả", "callback_data": "act:pay"},
         {"text": "🚨 Ghi phạt nguội", "callback_data": "act:fine"}],
        [{"text": "❓ Hướng dẫn", "callback_data": "nav:help"}],
    ]}


def sub_report():
    return {"inline_keyboard": [
        [{"text": "📊 Doanh thu hôm nay", "callback_data": "rep:today"},
         {"text": "📅 Chốt tháng", "callback_data": "rep:month"}],
        [{"text": "⏱️ Ca đang mở", "callback_data": "rep:open"},
         {"text": "🚨 Phạt nguội", "callback_data": "rep:fines"}],
        [{"text": "« Về menu", "callback_data": "nav:menu"}],
    ]}


def sub_entry():
    return {"inline_keyboard": [
        [{"text": "▶️ Khai báo vào ca", "callback_data": "act:start"}],
        [{"text": "📝 Doanh thu ca (kết thúc ca)", "callback_data": "act:rev"}],
        [{"text": "🎁 Thưởng tháng", "callback_data": "act:bonus"}],
        [{"text": "💰 Tài xế trả tiền", "callback_data": "act:pay"},
         {"text": "🚨 Ghi phạt nguội", "callback_data": "act:fine"}],
        [{"text": "« Về menu", "callback_data": "nav:menu"}],
    ]}


def sub_admin():
    return {"inline_keyboard": [
        [{"text": "✅ Duyệt thưởng tháng", "callback_data": "adm:bonus"}],
        [{"text": "🔔 Chờ cấp quyền", "callback_data": "adm:pending"}],
        [{"text": "👥 Người dùng bot", "callback_data": "adm:users"}],
        [{"text": "« Về menu", "callback_data": "nav:menu"}],
    ]}


def step_kb(skip_label: str = "0 – không có"):
    """Nút phụ khi nhập số: bỏ qua hoặc huỷ."""
    return {"inline_keyboard": [[
        {"text": skip_label, "callback_data": "skip:0"},
        {"text": "✖️ Huỷ", "callback_data": "cancel:0"},
    ]], }


def norm_phone(text: str) -> str:
    """Chuẩn hoá SĐT: bỏ khoảng trắng/chấm/gạch, +84 -> 0, 84... -> 0..."""
    d = "".join(ch for ch in str(text) if ch.isdigit())
    if d.startswith("84") and len(d) >= 11:
        d = "0" + d[2:]
    return d


def ask_phone(chat_id: int, why: str = "Để vào ca, lần đầu bạn cần xác định danh tính."):
    STATE[chat_id] = {"action": "verify_phone"}
    send(chat_id, f"🔐 <b>Xác định danh tính tài xế</b>\n{why}\n\n"
                  "Nhập <b>số điện thoại</b> bạn đã đăng ký với chủ xe:\n"
                  "<i>VD: 0900000001</i>",
         {"inline_keyboard": [[{"text": "✖️ Huỷ", "callback_data": "cancel:0"}]]})


def bind_by_phone(chat_id: int, text: str) -> bool:
    """Xác thực bằng SĐT lần đầu, sau đó Telegram ID chính là danh tính."""
    phone = norm_phone(text)
    if len(phone) < 9:
        send(chat_id, "Số điện thoại chưa đúng. Nhập lại ạ (VD: 0900000001):")
        return False
    with db() as conn:
        d = conn.execute("""SELECT id, full_name, phone FROM drivers
                            WHERE regexp_replace(COALESCE(phone,''), '\\D', '', 'g') = %s""",
                         (phone,)).fetchone()
        if not d:
            owner_note = ""
            send(chat_id, "❌ Số này không khớp với tài xế nào trong hệ thống.\n"
                          "Nhập lại, hoặc liên hệ chủ xe để được thêm ạ:")
            STATE[chat_id] = {"action": "verify_phone"}
            return False
        taken = conn.execute("""SELECT chat_id FROM bot_users WHERE driver_id=%s AND chat_id<>%s
                                AND active AND role='driver'""", (d["id"], chat_id)).fetchone()
        if taken:
            send(chat_id, f"❌ Tài xế <b>{d['full_name']}</b> đã được liên kết với một tài khoản "
                          "Telegram khác.\nNhờ chủ xe thu hồi quyền cũ trước ạ.")
            for oid in OWNER_IDS:
                send(oid, f"⚠️ Có người nhập SĐT của <b>{d['full_name']}</b> nhưng tài xế này "
                          f"đã liên kết Telegram khác.\nChat id đang thử: <code>{chat_id}</code>")
            STATE.pop(chat_id, None)
            return False
        conn.execute("""INSERT INTO bot_users(chat_id, name, role, driver_id, active)
                        VALUES(%s,%s,'driver',%s,TRUE)
                        ON CONFLICT (chat_id) DO UPDATE SET role='driver', driver_id=EXCLUDED.driver_id,
                        name=EXCLUDED.name, active=TRUE""", (chat_id, d["full_name"], d["id"]))
    STATE.pop(chat_id, None)
    set_commands("driver", chat_id)
    send(chat_id, f"✅ <b>Đã xác định danh tính</b>\n👤 <b>{d['full_name']}</b> (ID {d['id']})\n"
                  "Từ giờ tài khoản Telegram này là danh tính của bạn — vào ca / hết ca không cần nhập lại SĐT ạ.",
         reply_kb("driver"))
    for oid in OWNER_IDS:
        send(oid, f"🔔 <b>{d['full_name']}</b> vừa tự xác thực bằng SĐT và liên kết Telegram "
                  f"(chat <code>{chat_id}</code>).")
    return True


def start_shift_prompt(chat_id: int, role: str, me) -> bool:
    """Nếu người bấm đã gắn với 1 tài xế -> vào ca luôn cho chính họ (không cần chọn).
    Trả True nếu đã xử lý."""
    did = (me or {}).get("driver_id")
    if not did:
        return False
    with db() as conn:
        d = conn.execute("SELECT id, full_name, phone FROM drivers WHERE id=%s", (did,)).fetchone()
        opened = conn.execute("""SELECT * FROM shifts WHERE driver_id=%s AND status='open'
                                 ORDER BY id DESC LIMIT 1""", (did,)).fetchone()
    if opened:
        send(chat_id, f"⏱️ <b>{d['full_name']}</b> đang có ca mở rồi ạ\n"
                      f"Vào ca: {opened['started_at'].strftime('%H:%M %d/%m')} · km đầu {fmt(opened['odo_start'])}",
             {"inline_keyboard": [[{"text": "⏹ Hết ca", "callback_data": "act:myrev" if role == "driver" else "act:rev"},
                                   {"text": "« Menu", "callback_data": "nav:menu"}]]})
        return True
    STATE[chat_id] = {"action": "start_mode", "driver_id": did}
    show_mode_prompt(chat_id, d)
    return True


def show_mode_prompt(chat_id: int, d: dict):
    send(chat_id, f"▶️ <b>Vào ca</b> · <b>{d['full_name']}</b> (ID {d['id']}"
                  + (f" · {d['phone']}" if d.get("phone") else "") + ")\n\n"
                  "Hôm nay chạy hình thức nào?",
         {"inline_keyboard": [
             [{"text": "🚕 Chạy app (chia 50/50)", "callback_data": f"sm:app:{d['id']}"}],
             [{"text": "💵 Thuê khoán ngày", "callback_data": f"sm:flat:{d['id']}"}],
             [{"text": "✖️ Huỷ", "callback_data": "cancel:0"}],
         ]})


def show_fee_prompt(chat_id: int, did: int, name: str = ""):
    send(chat_id, "💵 <b>Thuê khoán ngày</b>\nChọn hoặc nhập <b>số tiền thuê</b> (trả chủ xe ngay):",
         {"inline_keyboard": [
             [{"text": "500.000", "callback_data": f"fee:500000:{did}"},
              {"text": "600.000", "callback_data": f"fee:600000:{did}"}],
             [{"text": "700.000", "callback_data": f"fee:700000:{did}"},
              {"text": "✖️ Huỷ", "callback_data": "cancel:0"}],
         ]})


def kb_drivers(prefix: str):
    btns = [[{"text": d["full_name"], "callback_data": f"{prefix}:{d['id']}"}] for d in drivers_list()]
    btns.append([{"text": "✖️ Huỷ", "callback_data": "cancel:0"}])
    return {"inline_keyboard": btns}


def handle_text(chat_id: int, text: str, role: str):
    st = STATE.get(chat_id) or {}
    action = st.get("action")

    if action in ("myrev_net", "myrev_bonus"):
        # tài xế KHÔNG đóng ca bằng vài con số nữa — phải gửi ảnh + số từng ngày trên form
        did = st.get("driver_id")
        STATE.pop(chat_id, None)
        if did:
            send_close_form(chat_id, int(did))
        else:
            send(chat_id, "Mở form kết thúc ca trên web giúp em ạ.")
        return

    if action in ("rev_net", "rev_bonus", "rev_outside", "rev_km", "rev_start"):
        # bước nhập doanh thu ca
        def prompt_next(st2):
            if "net" not in st2:
                STATE[chat_id] = {**st2, "action": "rev_net"}
                send(chat_id, "Nhập <b>THU NHẬP RÒNG</b> (đ) — VD <code>434130</code>:")
            elif "bonus" not in st2:
                STATE[chat_id] = {**st2, "action": "rev_bonus"}
                send(chat_id, "Nhập <b>THƯỞNG DỰ KIẾN</b> (đ):", step_kb("0 – không có thưởng"))
            elif "outside" not in st2:
                STATE[chat_id] = {**st2, "action": "rev_outside"}
                send(chat_id, "Nhập <b>DOANH THU CHẠY NGOÀI</b> (đ):", step_kb("0 – không chạy ngoài"))
            elif "km" not in st2:
                STATE[chat_id] = {**st2, "action": "rev_km"}
                send(chat_id, "Nhập <b>số km ca này chạy</b>:", step_kb("0 – không rõ km"))
            else:
                save_revenue(chat_id, st2)

        if action == "rev_start":
            dt = parse_dt(text)
            if not dt:
                send(chat_id, "Không hiểu giờ bắt đầu. Nhập dạng <code>06:00</code> hoặc <code>28/11 06:00</code>:")
                return
            prompt_next({**st, "action": "rev_net", "start": dt.isoformat()})
            return

        field = {"rev_net": "net", "rev_bonus": "bonus", "rev_outside": "outside", "rev_km": "km"}[action]
        if text.strip().lower() in SKIP and field != "net":
            val = 0
        else:
            val = parse_money(text)
            if val is None:
                send(chat_id, "Không đọc được số. Nhập lại (VD: <code>434130</code> hoặc <code>1tr</code>):")
                return
        prompt_next({**st, field: val})
        return

    if action == "verify_phone":
        if bind_by_phone(chat_id, text):
            start_shift_prompt(chat_id, "driver", whoami(chat_id))
        return

    if action == "start_fee":
        fee = parse_money(text)
        if not fee:
            send(chat_id, "Không đọc được số tiền. Chọn nút bên trên hoặc nhập VD <code>600000</code>:")
            return
        STATE[chat_id] = {"action": "start_km", "driver_id": st["driver_id"], "mode": "flat", "flat_fee": fee}
        send(chat_id, f"💵 <b>Thuê khoán {fmt(fee)}đ</b>\nNhập <b>số km đầu ca</b> (đồng hồ):",
             {"inline_keyboard": [[{"text": "✖️ Huỷ", "callback_data": "cancel:0"}]]})
        return

    if action == "start_km":
        km = parse_money(text)
        if km is None:
            send(chat_id, "Không đọc được số km. Nhập lại (VD: <code>24580</code>):")
            return
        with db() as conn:
            exist = conn.execute("SELECT id, started_at FROM shifts WHERE driver_id=%s AND status='open'",
                                 (st["driver_id"],)).fetchone()
            if exist:
                STATE.pop(chat_id, None)
                send(chat_id, f"⚠️ Tài xế này đang có ca mở từ "
                              f"{exist['started_at'].strftime('%H:%M %d/%m')} rồi ạ.",
                     {"inline_keyboard": [[{"text": "📝 Kết thúc ca đó", "callback_data": "act:rev"},
                                           {"text": "« Menu", "callback_data": "nav:menu"}]]})
                return
            vid = conn.execute("SELECT id FROM vehicles WHERE status='active' ORDER BY id LIMIT 1").fetchone()["id"]
            mode = st.get("mode") or "app"
            if mode == "flat":
                fee = int(st.get("flat_fee") or 0)
                conn.execute("""INSERT INTO day_plans(vehicle_id, day, day_type, flat_fee, flat_driver_id,
                                flat_paid, flat_paid_on, flat_paid_method, note)
                                VALUES(%s, CURRENT_DATE, 'flat', %s, %s, TRUE, CURRENT_DATE, 'cash',
                                       'Tài xế khai thuê khoán qua bot')
                                ON CONFLICT (vehicle_id, day) DO UPDATE
                                SET day_type='flat', flat_fee=EXCLUDED.flat_fee,
                                    flat_driver_id=EXCLUDED.flat_driver_id, flat_paid=TRUE,
                                    flat_paid_on=CURRENT_DATE, flat_paid_method='cash'""",
                             (vid, fee, st["driver_id"]))
                conn.execute("""UPDATE day_plans SET rental_start = day::timestamp + TIME '06:00',
                                rental_end = day::timestamp + TIME '22:00'
                                WHERE vehicle_id=%s AND day=CURRENT_DATE""", (vid,))
            conn.execute("""INSERT INTO shifts(vehicle_id,driver_id,started_at,odo_start,status,mode)
                            VALUES(%s,%s,NOW(),%s,'open',%s)""", (vid, st["driver_id"], km, mode))
            d = conn.execute("SELECT id, full_name, phone FROM drivers WHERE id=%s", (st["driver_id"],)).fetchone()
            now = datetime.now().strftime("%H:%M")
            _sid = conn.execute("""SELECT id FROM shifts WHERE driver_id=%s AND status='open'
                                   ORDER BY id DESC LIMIT 1""", (st["driver_id"],)).fetchone()["id"]
            STATE.pop(chat_id, None)
            # báo chủ xe (bỏ qua nếu chính chủ xe là người khai — tránh trùng tin)
            for _oid in owner_only_ids():
                if _oid == chat_id:
                    continue
                try:
                    send(_oid, "🚗 <b>TÀI XẾ VÀO CA</b>\n"
                               f"👤 <b>{d['full_name']}</b>" + (f" · {d['phone']}" if d["phone"] else "") + "\n"
                               f"🕒 <b>{now}</b> (giờ Hà Nội)\n"
                               f"🔢 ODO đầu: <b>{fmt(km)}</b> km\n"
                               f"📱 Khai qua: bot Telegram · ca #{_sid}")
                except Exception as _e:
                    print(f"[notify-owner] {_oid}: {type(_e).__name__}: {_e}", flush=True)
        mode_txt = (f"💵 Thuê khoán · đã trả chủ xe <b>{fmt(st.get('flat_fee') or 0)}đ</b> — "
                    "doanh thu app vẫn tính cho chủ xe, bạn giữ tiền chạy ngoài"
                    if st.get("mode") == "flat" else "🚕 Chạy app · chia 50/50")
        send(chat_id, f"✅ <b>Đã khai báo vào ca</b>\n"
                      f"👤 <b>{d['full_name']}</b> (ID {d['id']}" + (f" · {d['phone']}" if d["phone"] else "") + ")\n"
                      f"🕒 {now} · km đầu <b>{fmt(km)}</b>\n{mode_txt}\n\n"
                      "Khi hết ca bấm <b>⏹ Hết ca</b> (hoặc 📝 Nhập doanh thu) để chốt số ạ.",
             {"inline_keyboard": [[{"text": "⏹ Hết ca", "callback_data": "act:rev"},
                                   {"text": "« Menu", "callback_data": "nav:menu"}]]})
        return

    if action in ("bonus_amount", "bonus_program"):
        if action == "bonus_amount":
            amt = parse_money(text)
            if not amt:
                send(chat_id, "Không đọc được số tiền. Nhập lại (VD: 1500000 hoặc 1tr5):")
                return
            STATE[chat_id] = {**st, "action": "bonus_program", "amount": amt}
            send(chat_id, "Nhập <b>tên chương trình thưởng</b> (VD: Mùa đông xanh):\n"
                          "<i>Hoặc gõ</i> <code>bo qua</code> <i>nếu không rõ</i>",
                 {"inline_keyboard": [[{"text": "Bỏ qua", "callback_data": "skip:0"},
                                       {"text": "✖️ Huỷ", "callback_data": "cancel:0"}]]})
            return
        # bonus_program
        program = None if text.strip().lower() in SKIP | {"bo qua", "bỏ qua"} else text.strip()
        with db() as conn:
            conn.execute("""INSERT INTO monthly_bonuses(driver_id, month, amount, program, note,
                            status, declared_by) VALUES(%s,%s,%s,%s,'nhập qua bot','pending',%s)""",
                         (st["driver_id"], st.get("month") or date.today().strftime("%Y-%m"),
                          int(st["amount"]), program, f"bot:{chat_id}"))
            d = conn.execute("SELECT full_name FROM drivers WHERE id=%s", (st["driver_id"],)).fetchone()
        STATE.pop(chat_id, None)
        send(chat_id, f"✅ Đã ghi <b>thưởng tháng</b> · {d['full_name']}\n"
                      f"{fmt(st['amount'])}đ · tháng {(st.get('month') or date.today().strftime('%Y-%m'))[5:7]}/"
                      f"{(st.get('month') or date.today().strftime('%Y-%m'))[0:4]}"
                      f"{(' · ' + program) if program else ''}\n"
                      "<i>Trạng thái: chờ chủ xe duyệt — duyệt xong sẽ chia 50/50 và cộng vào chốt tháng.</i>",
             {"inline_keyboard": [[{"text": "« Menu", "callback_data": "nav:menu"}]]})
        return

    if action == "pay_amount":
        amount = parse_money(text)
        if not amount:
            send(chat_id, "Không đọc được số tiền. Nhập lại (VD: <code>1000000</code> hoặc <code>1tr</code>):")
            return
        method = "bank" if ("ck" in text.lower() or "chuyển" in text.lower()) else "cash"
        with db() as conn:
            conn.execute("""INSERT INTO payments(driver_id, paid_on, amount, method, note)
                            VALUES(%s, CURRENT_DATE, %s, %s, %s)""",
                         (st["driver_id"], amount, method, f"nhập qua bot bởi {chat_id}"))
        STATE.pop(chat_id, None)
        send(chat_id, f"✅ Đã ghi <b>{fmt(amount)}đ</b> · tài xế <b>{st['driver']}</b> trả"
                      f" ({'chuyển khoản' if method == 'bank' else 'tiền mặt'}) · hôm nay.",
             {"inline_keyboard": [[{"text": "« Menu", "callback_data": "nav:menu"}]]})
        return

    if action == "fine_amount":
        amount = parse_money(text)
        if not amount:
            send(chat_id, "Không đọc được số tiền. Nhập lại (VD: <code>800000</code>):")
            return
        STATE[chat_id] = {"action": "fine_time", "amount": amount}
        send(chat_id, "Nhập <b>thời điểm vi phạm</b>:\nVD <code>28/11 14:30</code> hoặc gõ <code>nay</code> để lấy giờ hiện tại:")
        return

    if action == "fine_time":
        dt = datetime.now() if text.lower().strip() in ("nay", "now") else parse_dt(text)
        if not dt:
            send(chat_id, "Không hiểu thời điểm. Nhập lại dạng <code>28/11 14:30</code>:")
            return
        STATE[chat_id].update({"action": "fine_desc", "when": dt.isoformat()})
        send(chat_id, "Nhập <b>lỗi vi phạm, địa điểm</b> (cách nhau dấu phẩy):\nVD <code>vượt đèn đỏ, ngã tư Hàng Xanh</code>")
        return

    if action == "fine_desc":
        parts = [p.strip() for p in text.split(",")]
        violation, location = (parts[0] if parts else ""), (parts[1] if len(parts) > 1 else None)
        amt, ts = st["amount"], datetime.fromisoformat(st["when"])
        with db() as conn:
            v = conn.execute("SELECT id FROM vehicles WHERE status='active' ORDER BY id LIMIT 1").fetchone()
            vid = v["id"]
            rental = conn.execute("""SELECT * FROM day_plans WHERE vehicle_id=%s AND day_type='flat'
                AND rental_start IS NOT NULL AND %s BETWEEN rental_start AND rental_end
                ORDER BY rental_start DESC LIMIT 1""", (vid, ts)).fetchone()
            if rental:
                conf, did = "rental", rental["flat_driver_id"]
                note = ("Trong giờ khách thuê"
                        + (f" ({rental['rental_customer']})" if rental.get("rental_customer") else "")
                        + " — trừ tài xế giao xe")
            else:
                sh = conn.execute("""SELECT *, (started_at <= %s AND (ended_at IS NULL OR ended_at >= %s)) AS inside
                    FROM shifts WHERE vehicle_id=%s AND started_at - INTERVAL '3 minutes' <= %s
                      AND (ended_at IS NULL OR ended_at + INTERVAL '3 minutes' >= %s)
                    ORDER BY inside DESC, started_at DESC LIMIT 1""", (ts, ts, vid, ts, ts)).fetchone()
                conf = "no_shift" if not sh else ("high" if sh["inside"] else "overlap")
                did = sh["driver_id"] if sh else None
                note = None
            conn.execute("""INSERT INTO fines(vehicle_id, violated_at, amount, violation, location,
                            assigned_driver, confidence, source, in_rental, rental_note)
                            VALUES(%s,%s,%s,%s,%s,%s,%s,'telegram',%s,%s)""",
                         (vid, ts, amt, violation, location, did, conf, conf == "rental", note))
            dn = conn.execute("SELECT full_name FROM drivers WHERE id=%s", (did,)).fetchone() if did else None
        STATE.pop(chat_id, None)
        send(chat_id, f"✅ Đã ghi phạt <b>{fmt(amt)}đ</b>\n{ts.strftime('%H:%M %d/%m/%Y')} · {violation}"
                      f"\nTài xế: <b>{dn['full_name'] if dn else 'chưa gán'}</b> ({conf})",
             {"inline_keyboard": [[{"text": "« Menu", "callback_data": "nav:menu"}]]})
        return

    if text.strip() in LABELS:
        text = LABELS[text.strip()]
    cmd = text.split()[0].lower().split("@")[0] if text else ""
    cmd = ALIAS.get(cmd, cmd)
    args = text.split()[1:]

    if cmd in ("/start", "/menu"):
        me = whoami(chat_id)
        if me and me["role"] == "driver" and not me["driver_id"]:
            ask_phone(chat_id, "Tài khoản của bạn chưa gắn với tài xế nào.")
            return
        send(chat_id, ("👋 Chào thầy! Chọn thao tác bên dưới:" if role == "owner"
                       else "👋 Chọn thao tác bên dưới:"), menu_kb(role))
        send(chat_id, "⌨️ Bàn phím nhanh ở dưới khung chat ạ:", reply_kb(role))
    elif cmd == "/help":
        send(chat_id, help_text(role), menu_kb(role))
        send(chat_id, "⌨️ Bàn phím nhanh ở dưới khung chat ạ:", reply_kb(role))
    elif cmd == "/id":
        send(chat_id, f"Chat id của bạn: <code>{chat_id}</code>")
    elif cmd == "/nhaptien":
        STATE[chat_id] = {"action": "pay_choose"}
        send(chat_id, "💰 <b>Ghi tiền tài xế trả</b>\nChọn tài xế:", kb_drivers("pay"))
    elif cmd == "/ghiphat":
        STATE[chat_id] = {"action": "fine_amount"}
        send(chat_id, "🚨 <b>Ghi phạt nguội</b>\nNhập <b>số tiền</b> (VD: 800000 hoặc 800k):",
             {"inline_keyboard": [[{"text": "✖️ Huỷ", "callback_data": "cancel:0"}]]})
    elif cmd in ("/thuong", "/thuongthang"):
        STATE[chat_id] = {"action": "bonus_pick"}
        send(chat_id, "🎁 <b>Thưởng theo tháng</b>\nChọn tài xế:", kb_drivers("bon"))
    elif cmd == "/vao":
        me = whoami(chat_id)
        if start_shift_prompt(chat_id, role, me):
            return
        if role in ("owner", "entry"):
            STATE[chat_id] = {"action": "start_pick"}
            send(chat_id, "▶️ <b>Khai báo vào ca</b>\nChọn tài xế (khai báo hộ):", kb_drivers("st"))
    elif cmd == "/ra":
        if role == "driver":
            me = whoami(chat_id)
            if not me or not me["driver_id"]:
                send(chat_id, "⛔ Tài khoản của bạn chưa gắn với tài xế nào.")
                return
            send_close_form(chat_id, me["driver_id"])
        else:
            STATE[chat_id] = {"action": "rev_pick"}
            send(chat_id, "⏹ <b>Kết thúc ca</b>\nChọn tài xế:", kb_drivers("rev"))
    elif cmd in ("/nhapdoanhthu", "/nhapca", "/doanhthu") and role == "driver":
        me = whoami(chat_id)
        if not me or not me["driver_id"]:
            send(chat_id, "⛔ Tài khoản của bạn chưa gắn với tài xế nào.")
            return
        send_close_form(chat_id, me["driver_id"])
    elif cmd in ("/nhapdoanhthu", "/nhapca", "/doanhthu"):
        STATE[chat_id] = {"action": "rev_pick"}
        send(chat_id, "📊 <b>Ghi doanh thu ca</b>\nChọn tài xế:", kb_drivers("rev"))
    elif role == "driver":
        send(chat_id, "⛔ Tài khoản tài xế chỉ xem được số liệu của mình: /cuatoi, /menu, /help.", menu_kb("driver"))
    elif role != "owner":
        send(chat_id, "⛔ Tài khoản <b>nhập liệu</b> chỉ dùng: /nhapdoanhthu, /nhaptien, /ghiphat, /id, /help.\n"
                      "Báo cáo doanh thu chỉ chủ xe xem được.")
    elif cmd == "/homnay":
        send(chat_id, money_today())
    elif cmd == "/thang":
        send(chat_id, month_report())
    elif cmd == "/ca":
        send(chat_id, open_shifts())
    elif cmd == "/cuatoi":
        me = whoami(chat_id)
        if not me or not me["driver_id"]:
            send(chat_id, "⛔ Tài khoản của bạn chưa gắn với tài xế nào.")
            return
        send(chat_id, my_month(me["driver_id"]))
    elif cmd == "/phat":
        send(chat_id, fines_report())
    elif cmd == "/capquyen":
        if len(args) < 2 or not args[0].lstrip("-").isdigit():
            send(chat_id, "Dùng: <code>/capquyen &lt;chat_id&gt; &lt;owner|entry&gt; [tên]</code>")
            return
        cid, r = int(args[0]), args[1].lower()
        if r not in ("owner", "entry", "driver"):
            send(chat_id, "Quyền phải là <code>owner</code>, <code>entry</code> hoặc <code>driver</code>.\n"
                          "Với tài xế: <code>/capquyen &lt;chat_id&gt; driver &lt;id_tài_xế&gt;</code>")
            return
        did, name = None, None
        if r == "driver":
            if len(args) < 3 or not args[2].isdigit():
                dl = ", ".join(f"{d['id']}={d['full_name']}" for d in drivers_list())
                send(chat_id, f"Thiếu id tài xế. Có: {dl}\nVD: <code>/capquyen {cid} driver {args[2] if len(args)>2 else '1'}</code>")
                return
            did = int(args[2])
            with db() as conn:
                d = conn.execute("SELECT full_name FROM drivers WHERE id=%s", (did,)).fetchone()
            if not d:
                send(chat_id, "Id tài xế không tồn tại.")
                return
            name = d["full_name"]
        else:
            name = " ".join(args[2:]) or None
        with db() as conn:
            conn.execute("""INSERT INTO bot_users(chat_id, name, role, driver_id, active) VALUES(%s,%s,%s,%s,TRUE)
                            ON CONFLICT (chat_id) DO UPDATE SET role=EXCLUDED.role, active=TRUE,
                            driver_id=EXCLUDED.driver_id, name=COALESCE(EXCLUDED.name, bot_users.name)""",
                         (cid, name, r, did))
        send(chat_id, f"✅ Đã cấp quyền <b>{r}</b> cho <code>{cid}</code>" + (f" ({name})" if name else "") + ".")
        send(cid, f"✅ Bạn đã được cấp quyền dùng bot quản lý xe ({r}). Gõ /help để xem lệnh.")
    elif cmd == "/thuquyen":
        if not args or not args[0].lstrip("-").isdigit():
            send(chat_id, "Dùng: <code>/thuquyen &lt;chat_id&gt;</code>")
            return
        with db() as conn:
            conn.execute("UPDATE bot_users SET active=FALSE WHERE chat_id=%s", (int(args[0]),))
        send(chat_id, "✅ Đã thu hồi quyền.")
    elif cmd == "/dsnguoidung":
        with db() as conn:
            rows = conn.execute("SELECT * FROM bot_users ORDER BY added_at").fetchall()
        out = ["👥 <b>NGƯỜI DÙNG BOT</b>", ""]
        for r in rows:
            role_txt = "chờ duyệt" if r["role"] == "pending" else r["role"]
            out.append(f"• <code>{r['chat_id']}</code> · <b>{role_txt}</b> · {r['name'] or '—'}"
                       + ("" if r["active"] else " · <i>đã khoá</i>"))
        out.append("\nCấp quyền: <code>/capquyen 123456789 entry</code>")
        send(chat_id, "\n".join(out))
    else:
        send(chat_id, "Em không hiểu lệnh này. Gõ /help ạ.")


def help_text(role: str) -> str:
    if role == "owner":
        return f"""🤖 <b>Bot quản lý xe 30A-12345</b>

<b>Cách dùng nhanh nhất:</b> bấm nút ở dưới khung chat, hoặc bấm <b>☰ Menu</b>.

<b>1️⃣ Xem số liệu</b> → nút <b>📊 Hôm nay</b>, <b>📅 Chốt tháng</b>
<b>2️⃣ Nhập liệu</b> → nút <b>📝 Nhập doanh thu</b>, <b>🎁 Thưởng tháng</b>, <b>💰 Tài xế trả tiền</b>, <b>🚨 Phạt nguội</b>
<b>3️⃣ Quản lý</b> → trong <b>☰ Menu</b>: duyệt thưởng, cấp quyền, người dùng bot

<b>Tự động:</b> 07:00 báo cáo sáng · 22:00 nhắc ca chưa kết thúc · báo ngay khi có phạt mới · nhắc thưởng tháng cuối tháng.

🌐 {WEB_URL}"""
    if role == "driver":
        return f"""🤖 <b>Bot quản lý xe 30A-12345 — Tài xế</b>

Bạn chỉ xem và nhập được <b>số liệu của chính mình</b>:

▶️ <b>Vào ca</b> — khai báo khi bắt đầu chạy (nhập km đầu)
⏹ <b>Hết ca</b> — nhập km cuối + thu nhập ròng + thưởng + chạy ngoài
📊 Tháng này của tôi — doanh thu, phạt, còn phải trả
/cuatoi — như trên
/id — chat id của bạn

Không xem được số liệu của tài xế khác hay tổng doanh thu của chủ xe.

🌐 {WEB_URL}/taixe"""
    return """🤖 <b>Bot quản lý xe 30A-12345 — Nhập liệu</b>

Bạn được phép <b>ghi dữ liệu</b> (không xem được doanh thu):

/nhapdoanhthu — ghi doanh thu ca (ròng + thưởng + ngoài)
/thuong — ghi thưởng theo tháng
/nhaptien — ghi tiền tài xế trả
/ghiphat — ghi phạt nguội
/id — chat id của bạn
/help — hướng dẫn

Cần số liệu doanh thu, liên hệ chủ xe."""


# ─────────────────────────── polling ───────────────────────────
def handle_update(u: dict):
    if "callback_query" in u:
        cq = u["callback_query"]
        chat_id = cq["message"]["chat"]["id"]
        data = cq.get("data", "")
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        if not role_of(chat_id):
            # chưa định danh: xin SĐT để xác thực (trừ nút Huỷ / Trợ giúp)
            if data in ("cancel:0",):
                send(chat_id, "Đã huỷ.")
                return
            if data == "nav:help":
                send(chat_id, "Gõ số điện thoại đã đăng ký với chủ xe để bắt đầu ạ.")
                return
            ask_phone(chat_id, "Bạn chưa được xác định danh tính.")
            return
        if data.startswith("unbind:"):
            if role_of(chat_id) != "owner":
                send(chat_id, "⛔ Chỉ chủ xe.")
                return
            target = int(data.split(":")[1])
            with db() as conn:
                r = conn.execute("SELECT name FROM bot_users WHERE chat_id=%s", (target,)).fetchone()
                conn.execute("""UPDATE bot_users SET role='pending', driver_id=NULL, active=FALSE
                                WHERE chat_id=%s""", (target,))
            send(chat_id, f"🔓 Đã bỏ liên kết <b>{(r or {}).get('name') or target}</b>.\n"
                          "Tài xế có thể xác thực lại bằng SĐT trên Telegram mới.",
                 {"inline_keyboard": [[{"text": "« Menu", "callback_data": "nav:menu"}]]})
            return
        if data.startswith("grant:"):
            if role_of(chat_id) != "owner":
                send(chat_id, "⛔ Chỉ chủ xe cấp quyền được.")
                return
            _, who, target = data.split(":")
            target = int(target)
            with db() as conn:
                row = conn.execute("SELECT name FROM bot_users WHERE chat_id=%s", (target,)).fetchone()
            person = (row or {}).get("name") or str(target)
            if who == "no":
                with db() as conn:
                    conn.execute("UPDATE bot_users SET role='pending', active=FALSE WHERE chat_id=%s", (target,))
                send(chat_id, f"❌ Đã từ chối <b>{person}</b>.")
                return
            if who == "entry":
                with db() as conn:
                    conn.execute("""UPDATE bot_users SET role='entry', driver_id=NULL, active=TRUE
                                    WHERE chat_id=%s""", (target,))
                send(chat_id, f"✅ Đã cấp quyền <b>Nhập liệu</b> cho <b>{person}</b>.")
                set_commands("entry", target)
                send(target, "✅ Bạn đã được cấp quyền <b>Nhập liệu</b>. Gõ /menu để bắt đầu.")
                send(target, "⌨️ Bàn phím nhanh:", reply_kb("entry"))
                return
            did = int(who)
            with db() as conn:
                d = conn.execute("SELECT full_name FROM drivers WHERE id=%s", (did,)).fetchone()
                conn.execute("""UPDATE bot_users SET role='driver', driver_id=%s, name=%s, active=TRUE
                                WHERE chat_id=%s""", (did, d["full_name"], target))
            send(chat_id, f"✅ Đã cấp quyền <b>Tài xế</b> ({d['full_name']}) cho <b>{person}</b>.")
            set_commands("driver", target)
            send(target, f"✅ Bạn đã được cấp quyền <b>Tài xế · {d['full_name']}</b>.\n"
                         "Bạn xem và nhập được số liệu của chính mình. Gõ /menu để bắt đầu.",
                 {"inline_keyboard": [[{"text": "📊 Thu nhập của tôi", "callback_data": "my:month"},
                                       {"text": "📝 Nhập doanh thu ca", "callback_data": "act:myrev"}]]})
            send(target, "⌨️ Bàn phím nhanh:", reply_kb("driver"))
            return
        if data == "skip:0":
            handle_text(chat_id, "0", role_of(chat_id) or "entry")
            return
        if data == "nav:menu":
            send(chat_id, "Chọn thao tác:", menu_kb(role_of(chat_id) or "entry"))
            return
        if data == "nav:rep":
            if role_of(chat_id) != "owner":
                send(chat_id, "⛔ Báo cáo chỉ chủ xe xem được.")
                return
            send(chat_id, "📊 <b>Báo cáo & thống kê</b>\nChọn mục ạ:", sub_report())
            return
        if data == "nav:entry":
            send(chat_id, "📝 <b>Nhập liệu</b>\nChọn mục ạ:", sub_entry())
            return
        if data == "nav:adm":
            if role_of(chat_id) != "owner":
                send(chat_id, "⛔ Chỉ chủ xe.")
                return
            send(chat_id, "🔧 <b>Quản lý</b>\nChọn mục ạ:", sub_admin())
            return
        if data == "nav:help":
            send(chat_id, help_text(role_of(chat_id) or "entry"), menu_kb(role_of(chat_id) or "entry"))
            return
        if data.startswith("rep:"):
            if role_of(chat_id) != "owner":
                send(chat_id, "⛔ Báo cáo chỉ chủ xe xem được.")
                return
            kind = data.split(":")[1]
            fn = {"today": money_today, "month": month_report,
                  "open": open_shifts, "fines": fines_report}.get(kind)
            if fn:
                send(chat_id, fn(), {"inline_keyboard": [[{"text": "« Báo cáo", "callback_data": "nav:rep"},
                                                          {"text": "« Menu", "callback_data": "nav:menu"}]]})
            return
        if data == "act:mystart":
            me = whoami(chat_id)
            if not me or not me["driver_id"]:
                send(chat_id, "⛔ Tài khoản của bạn chưa gắn với tài xế nào.")
                return
            start_shift_prompt(chat_id, "driver", me)
            return
        if data == "act:start":
            me = whoami(chat_id)
            if start_shift_prompt(chat_id, role_of(chat_id), me):
                return
            if role_of(chat_id) == "driver":
                return
            if role_of(chat_id) == "owner" or role_of(chat_id) == "entry":
                STATE[chat_id] = {"action": "start_pick"}
                send(chat_id, "▶️ <b>Khai báo vào ca</b>\nChọn tài xế (khai báo hộ):", kb_drivers("st"))
            return
        if data == "act:myrev":
            me = whoami(chat_id)
            if not me or me["role"] != "driver" or not me["driver_id"]:
                send(chat_id, "⛔ Chỉ tài khoản tài xế dùng được mục này.")
                return
            send_close_form(chat_id, me["driver_id"])
        if data == "my:month":
            me = whoami(chat_id)
            if not me or not me["driver_id"]:
                send(chat_id, "⛔ Chưa gắn với tài xế nào.")
                return
            send(chat_id, my_month(me["driver_id"]),
                 {"inline_keyboard": [[{"text": "« Menu", "callback_data": "nav:menu"}]]})
            return
        if data == "act:rev":
            STATE[chat_id] = {"action": "rev_pick"}
            send(chat_id, "📊 <b>Ghi doanh thu ca</b>\nChọn tài xế:", kb_drivers("rev"))
            return
        if data == "act:bonus":
            STATE[chat_id] = {"action": "bonus_pick"}
            send(chat_id, "🎁 <b>Thưởng theo tháng</b>\nChọn tài xế:", kb_drivers("bon"))
            return
        if data == "adm:bonus":
            if role_of(chat_id) != "owner":
                send(chat_id, "⛔ Chỉ chủ xe.")
                return
            with db() as conn:
                rows = conn.execute("""SELECT b.*, d.full_name FROM monthly_bonuses b
                    LEFT JOIN drivers d ON d.id=b.driver_id WHERE b.status='pending'
                    ORDER BY b.id DESC LIMIT 10""").fetchall()
            if not rows:
                send(chat_id, "✅ Không có thưởng tháng nào chờ duyệt.", BACK)
                return
            for r in rows:
                send(chat_id, f"🎁 <b>{r['full_name']}</b> · tháng {r['month'][5:7]}/{r['month'][0:4]}\n"
                              f"<b>{fmt(r['amount'])}đ</b>{(' · ' + r['program']) if r['program'] else ''}",
                     {"inline_keyboard": [[
                         {"text": "✅ Duyệt", "callback_data": f"bdec:ok:{r['id']}"},
                         {"text": "❌ Từ chối", "callback_data": f"bdec:no:{r['id']}"}]]})
            return
        if data == "act:pay":
            STATE[chat_id] = {"action": "pay_choose"}
            send(chat_id, "💰 <b>Ghi tiền tài xế trả</b>\nChọn tài xế:", kb_drivers("pay"))
            return
        if data == "act:fine":
            STATE[chat_id] = {"action": "fine_amount"}
            send(chat_id, "🚨 <b>Ghi phạt nguội</b>\nNhập <b>số tiền</b> (VD: 800000 hoặc 800k):",
                 {"inline_keyboard": [[{"text": "✖️ Huỷ", "callback_data": "cancel:0"}]]})
            return
        if data == "adm:pending":
            if role_of(chat_id) != "owner":
                send(chat_id, "⛔ Chỉ chủ xe.")
                return
            with db() as conn:
                rows = conn.execute("""SELECT * FROM bot_users WHERE role='pending' AND active
                                       ORDER BY added_at DESC LIMIT 10""").fetchall()
            if not rows:
                send(chat_id, "✅ Không có ai chờ cấp quyền.",
                     {"inline_keyboard": [[{"text": "« Menu", "callback_data": "nav:menu"}]]})
                return
            for r in rows:
                kb = {"inline_keyboard": [
                    [{"text": "🚗 Tài xế A", "callback_data": f"grant:1:{r['chat_id']}"},
                     {"text": "🚗 Tài xế B", "callback_data": f"grant:2:{r['chat_id']}"}],
                    [{"text": "📝 Nhập liệu", "callback_data": f"grant:entry:{r['chat_id']}"},
                     {"text": "❌ Từ chối", "callback_data": f"grant:no:{r['chat_id']}"}]]}
                send(chat_id, f"🔔 <b>{r['name'] or 'Người mới'}</b>\nChat id: <code>{r['chat_id']}</code>", kb)
            return
        if data == "adm:users":
            if role_of(chat_id) != "owner":
                send(chat_id, "⛔ Chỉ chủ xe.")
                return
            with db() as conn:
                rows = conn.execute("SELECT * FROM bot_users ORDER BY added_at").fetchall()
            out = ["👥 <b>NGƯỜI DÙNG BOT</b>", ""]
            for r in rows:
                out.append(f"• <code>{r['chat_id']}</code> · <b>{r['role']}</b> · {r['name'] or '—'}"
                           + ("" if r["active"] else " · <i>đã khoá</i>"))
            out.append("\nThu hồi: <code>/thuquyen &lt;chat_id&gt;</code> — dùng khi tài xế đổi máy/Telegram")
            kb_rows = []
            with db() as conn2:
                for r in conn2.execute("""SELECT chat_id, name FROM bot_users
                                          WHERE role='driver' AND active ORDER BY added_at""").fetchall():
                    kb_rows.append([{"text": f"🔓 Bỏ liên kết: {r['name'] or r['chat_id']}",
                                     "callback_data": f"unbind:{r['chat_id']}"}])
            kb_rows.append([{"text": "« Menu", "callback_data": "nav:menu"}])
            send(chat_id, "\n".join(out), {"inline_keyboard": kb_rows})
            return
        if data == "cancel:0":
            STATE.pop(chat_id, None)
            send(chat_id, "Đã huỷ.")
        elif data.startswith("rev:"):
            did = int(data.split(":")[1])
            with db() as conn:
                d = conn.execute("SELECT full_name FROM drivers WHERE id=%s", (did,)).fetchone()
                opened = conn.execute("""SELECT id FROM shifts WHERE driver_id=%s AND status='open'
                                         ORDER BY id DESC LIMIT 1""", (did,)).fetchone()
            st = {"driver_id": did, "driver": d["full_name"], "action": "rev_net"}
            STATE[chat_id] = st
            if opened:
                send(chat_id, f"Tài xế <b>{d['full_name']}</b> đang có <b>ca mở</b> — sẽ ghi vào ca này và kết thúc ca.\n\n"
                              "Nhập <b>THU NHẬP RÒNG</b> (đ) — VD <code>434130</code>:")
            else:
                send(chat_id, f"Tài xế <b>{d['full_name']}</b> không có ca mở.\n"
                              "Nhập <b>giờ bắt đầu ca</b> (VD <code>06:00</code>) rồi Enter:\n"
                              "<i>Hoặc gõ</i> <code>nay</code> <i>nếu ca vừa chạy xong</i>")
                STATE[chat_id] = {**st, "action": "rev_start"}
            return
        elif data.startswith("sm:"):
            _, m, did = data.split(":")
            did = int(did)
            with db() as conn:
                d = conn.execute("SELECT id, full_name, phone FROM drivers WHERE id=%s", (did,)).fetchone()
            if m == "flat":
                STATE[chat_id] = {"action": "start_fee", "driver_id": did, "mode": "flat"}
                show_fee_prompt(chat_id, did, d["full_name"])
            else:
                STATE[chat_id] = {"action": "start_km", "driver_id": did, "mode": "app"}
                send(chat_id, f"🚕 <b>Chạy app</b> · {d['full_name']}\nNhập <b>số km đầu ca</b> (đồng hồ):",
                     {"inline_keyboard": [[{"text": "✖️ Huỷ", "callback_data": "cancel:0"}]]})
            return
        elif data.startswith("fee:"):
            _, amt, did = data.split(":")
            did = int(did)
            with db() as conn:
                d = conn.execute("SELECT id, full_name FROM drivers WHERE id=%s", (did,)).fetchone()
            STATE[chat_id] = {"action": "start_km", "driver_id": did, "mode": "flat", "flat_fee": int(amt)}
            send(chat_id, f"💵 <b>Thuê khoán {fmt(int(amt))}đ</b> · {d['full_name']}\n"
                          "Nhập <b>số km đầu ca</b> (đồng hồ):",
                 {"inline_keyboard": [[{"text": "✖️ Huỷ", "callback_data": "cancel:0"}]]})
            return
        elif data.startswith("st:"):
            did = int(data.split(":")[1])
            with db() as conn:
                d = conn.execute("SELECT full_name FROM drivers WHERE id=%s", (did,)).fetchone()
            STATE[chat_id] = {"action": "start_mode", "driver_id": did}
            show_mode_prompt(chat_id, d)
            return
        elif data.startswith("bon:"):
            did = int(data.split(":")[1])
            with db() as conn:
                d = conn.execute("SELECT full_name FROM drivers WHERE id=%s", (did,)).fetchone()
            STATE[chat_id] = {"action": "bonus_amount", "driver_id": did, "driver": d["full_name"]}
            send(chat_id, f"Tài xế <b>{d['full_name']}</b> — nhập <b>số tiền thưởng tháng</b> (đ):\n"
                          "<i>VD: 1500000 hoặc 1tr5</i>",
                 {"inline_keyboard": [[{"text": "✖️ Huỷ", "callback_data": "cancel:0"}]]})
            return
        elif data.startswith("bdec:"):
            if role_of(chat_id) != "owner":
                send(chat_id, "⛔ Chỉ chủ xe duyệt được.")
                return
            _, act, bid = data.split(":")
            with db() as conn:
                conn.execute("UPDATE monthly_bonuses SET status=%s, confirmed_at=NOW() WHERE id=%s",
                             ("confirmed" if act == "ok" else "rejected", int(bid)))
                b = conn.execute("""SELECT b.*, d.full_name FROM monthly_bonuses b
                                    LEFT JOIN drivers d ON d.id=b.driver_id WHERE b.id=%s""", (int(bid),)).fetchone()
            verdict = "✅ Đã duyệt" if act == "ok" else "❌ Đã từ chối"
            extra = (f"\n→ chia 50/50: thầy <b>{fmt(int(b['amount']) // 2)}đ</b> · "
                     f"tài xế {fmt(int(b['amount']) - int(b['amount']) // 2)}đ") if act == "ok" else ""
            send(chat_id, f"{verdict} thưởng tháng {fmt(b['amount'])}đ của <b>{b['full_name']}</b> "
                          f"(tháng {b['month'][5:7]}/{b['month'][0:4]}){extra}",
                 {"inline_keyboard": [[{"text": "« Menu", "callback_data": "nav:menu"}]]})
            return
        elif data.startswith("pay:"):
            did = int(data.split(":")[1])
            with db() as conn:
                d = conn.execute("SELECT full_name FROM drivers WHERE id=%s", (did,)).fetchone()
            STATE[chat_id] = {"action": "pay_amount", "driver_id": did, "driver": d["full_name"]}
            send(chat_id, f"Nhập <b>số tiền</b> tài xế <b>{d['full_name']}</b> trả (VD: 1000000 hoặc 1tr):")
        return

    msg = u.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id:
        return
    role = role_of(chat_id)
    if not role or role == "pending":
        # chưa định danh: yêu cầu SĐT để xác thực (Telegram ID sẽ là danh tính sau đó)
        name = ((msg.get("from") or {}).get("first_name") or "Người mới")
        uname = (msg.get("from") or {}).get("username")
        with db() as conn:
            conn.execute("""INSERT INTO bot_users(chat_id, name, role, active) VALUES(%s,%s,'pending',TRUE)
                            ON CONFLICT (chat_id) DO UPDATE SET name=EXCLUDED.name""",
                         (chat_id, f"{name} (@{uname})" if uname else name))
        ask_phone(chat_id, "Bạn chưa được xác định danh tính.")
        return

    if False:
        # (giữ chỗ) người mới: ghi nhận "chờ duyệt" và báo chủ xe kèm nút bấm
        name = ((msg.get("from") or {}).get("first_name") or "Người mới")
        uname = (msg.get("from") or {}).get("username")
        with db() as conn:
            conn.execute("""INSERT INTO bot_users(chat_id, name, role, active) VALUES(%s,%s,'pending',TRUE)
                            ON CONFLICT (chat_id) DO UPDATE SET name=EXCLUDED.name""",
                         (chat_id, f"{name} (@{uname})" if uname else name))
            dups = conn.execute("SELECT id, full_name FROM drivers ORDER BY id").fetchall()
        send(chat_id, "⏳ <b>Đã gửi yêu cầu cấp quyền tới chủ xe.</b>\n"
                      "Chờ chủ xe duyệt xong là dùng được ngay ạ.")
        kb = {"inline_keyboard": [
            [{"text": f"🚗 {d['full_name']}", "callback_data": f"grant:{d['id']}:{chat_id}"}
             for d in dups[:2]],
            [{"text": "📝 Nhập liệu", "callback_data": f"grant:entry:{chat_id}"},
             {"text": "❌ Từ chối", "callback_data": f"grant:no:{chat_id}"}],
        ]}
        for oid in OWNER_IDS:
            send(oid, f"🔔 <b>YÊU CẦU CẤP QUYỀN BOT</b>\n"
                      f"Người mới: <b>{name}</b>" + (f" (@{uname})" if uname else "") +
                      f"\nChat id: <code>{chat_id}</code>\n\nCấp quyền cho người này:", kb)
        return
    print(f"[msg] {chat_id} ({role}): {text[:50]}", flush=True)
    handle_text(chat_id, text, role)


def scheduler():
    while True:
        try:
            now = datetime.now()
            with db() as conn:
                def st(k):
                    r = conn.execute("SELECT value FROM bot_state WHERE key=%s", (k,)).fetchone()
                    return r["value"] if r else None

                def st_set(k, v):
                    conn.execute("""INSERT INTO bot_state(key,value) VALUES(%s,%s)
                                    ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value""", (k, str(v)))

                top_fine = conn.execute("SELECT COALESCE(MAX(id),0) AS m FROM fines").fetchone()["m"]
                if st("last_fine") is None:
                    st_set("last_fine", top_fine)
                elif int(st("last_fine")) < top_fine:
                    for r in conn.execute("""SELECT f.*, d.full_name FROM fines f
                            LEFT JOIN drivers d ON d.id=f.assigned_driver WHERE f.id > %s""",
                            (int(st("last_fine")),)).fetchall():
                        broadcast(f"🚨 <b>PHẠT NGUỘI MỚI</b>\n{fmt(r['amount'])}đ · "
                                  f"{r['violated_at'].strftime('%H:%M %d/%m')}\n"
                                  f"lỗi: {r['violation'] or '—'}\n"
                                  f"tài xế: {r['full_name'] or 'chưa gán'} ({r['confidence']})")
                    st_set("last_fine", top_fine)

                top_mis = conn.execute("SELECT COALESCE(MAX(id),0) AS m FROM revenues WHERE mismatch_flag").fetchone()["m"]
                if st("last_mismatch") is None:
                    st_set("last_mismatch", top_mis)
                elif int(st("last_mismatch")) < top_mis:
                    for r in conn.execute("""SELECT r.*, d.full_name, s.started_at FROM revenues r
                            JOIN shifts s ON s.id=r.shift_id JOIN drivers d ON d.id=s.driver_id
                            WHERE r.id > %s AND r.mismatch_flag""", (int(st("last_mismatch")),)).fetchall():
                        broadcast(f"⚠️ <b>SỐ LIỆU LỆCH</b>\n{r['full_name']} · ca {r['started_at'].strftime('%H:%M %d/%m')}\n"
                                  f"khai: {fmt(r['app_net_income'])}đ · ảnh đọc: {fmt(r['app_ocr_net'])}đ")
                    st_set("last_mismatch", top_mis)

                if now.hour == 7 and now.minute < 5 and st("r7") != str(now.date()):
                    y = (now.date() - timedelta(days=1)).strftime("%Y-%m-%d")
                    rows = conn.execute("""SELECT d.full_name, COALESCE(r.app_net_income,0)+COALESCE(r.app_bonus,0)
                            +COALESCE(r.outside_amount,0) AS gross FROM shifts s JOIN drivers d ON d.id=s.driver_id
                            LEFT JOIN revenues r ON r.shift_id=s.id WHERE date(s.started_at)=%s AND s.status='closed'""",
                            (y,)).fetchall()
                    total = sum(int(r["gross"]) for r in rows)
                    body = "\n".join(f"• {r['full_name']}: {fmt(r['gross'])}đ" for r in rows) or "• Không có ca"
                    broadcast(f"☀️ <b>BÁO CÁO SÁNG</b> {y[8:10]}/{y[5:7]}\n{body}\n"
                              f"💰 Tổng: <b>{fmt(total)}đ</b> · thầy được <b>{fmt(total // 2)}đ</b>\n\n" + month_report())
                    st_set("r7", str(now.date()))

                # nhắc nhập thưởng tháng: ngày 28–31 (9h) và ngày 1–3 (9h)
                key_bonus = f"rb_{now.date()}"
                if now.hour == 9 and now.minute < 5 and st(key_bonus) != "1" and (now.day >= 28 or now.day <= 3):
                    pend = conn.execute("SELECT COUNT(*) AS c FROM monthly_bonuses WHERE status='pending'").fetchone()["c"]
                    broadcast("🎁 <b>NHẮC THƯỞNG THÁNG</b>\n"
                              "Cuối tháng Xanh SM thường có thưởng bổ sung. Tài xế báo số thưởng thì thầy ghi vào hệ thống:\n"
                              "• Bấm nút <b>🎁 Thưởng tháng</b> trong menu, hoặc gõ /thuong\n"
                              f"• Đang có <b>{pend}</b> khoản chờ duyệt" + ("\n→ Bấm <b>✅ Duyệt thưởng tháng</b> để duyệt" if pend else ""),
                             {"inline_keyboard": [[{"text": "🎁 Nhập thưởng tháng", "callback_data": "act:bonus"},
                                                   {"text": "✅ Duyệt", "callback_data": "adm:bonus"}]]})
                    st_set(key_bonus, "1")

                if now.hour == 22 and now.minute < 5 and st("r22") != str(now.date()):
                    c = conn.execute("SELECT COUNT(*) AS c FROM shifts WHERE status='open'").fetchone()["c"]
                    if c:
                        broadcast("⚠️ <b>NHẮC KẾT THÚC CA</b>\n\n" + open_shifts())
                    st_set("r22", str(now.date()))
        except Exception as e:
            print(f"[scheduler] lỗi: {e}", flush=True)
        time.sleep(300)


def main():
    if not TOKEN:
        print("Thiếu TELEGRAM_TOKEN", flush=True)
        return
    init_bot_users()
    set_commands("entry")                      # mặc định cho người chưa cấp quyền
    for oid in OWNER_IDS:
        set_commands("owner", oid)
    with db() as conn:
        rows = conn.execute("SELECT chat_id, role FROM bot_users WHERE active AND role IN ('owner','entry','driver')").fetchall()
    for r in rows:
        set_commands(r["role"], r["chat_id"])
    tg("setChatMenuButton", menu_button=json.dumps({"type": "commands"}))
    print(f"Bot khởi động · owner ids: {OWNER_IDS}", flush=True)
    threading.Thread(target=scheduler, daemon=True).start()
    offset = None
    while True:
        try:
            params = {"timeout": 30}
            if offset:
                params["offset"] = offset
            r = tg("getUpdates", **params)
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                try:
                    handle_update(u)
                except Exception as e:
                    print(f"[handle] lỗi: {e}", flush=True)
        except Exception as e:
            print(f"[poll] lỗi: {e}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
