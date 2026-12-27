#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Hệ thống điểm danh ca + thống kê doanh thu cho thuê xe (1 xe, 2 tài xế).
Chia tiền: 50/50 trên (thu nhập ròng + thưởng + hỗ trợ tuần + chạy ngoài).
Ngày khoán (flat): tài xế trả giá khoán, giữ 100% doanh thu ngày đó (vẫn ghi nhận thống kê).
"""
import base64
import hashlib
import hmac
import json as jsonlib
import os
import re
import secrets
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import psycopg
from psycopg.rows import dict_row
from fastapi import FastAPI, Form, Request, UploadFile, File, HTTPException, Depends, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles

from ocr import read_income, read_bonus, read_money_candidates

# ── Báo chủ xe qua Telegram mỗi khi tài xế vào ca ───────────────────────────
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
OWNER_CHAT_IDS = [x.strip() for x in os.environ.get("OWNER_CHAT_IDS", "").replace(" ", "").split(",")
                  if x.strip().lstrip("-").isdigit()]


def notify_owner(text: str) -> None:
    """Gửi tin cho chủ xe. Chạy nền, lỗi mạng không được làm hỏng thao tác của tài xế."""
    if not TG_TOKEN or not OWNER_CHAT_IDS:
        print("[notify] thiếu TELEGRAM_TOKEN/OWNER_CHAT_IDS — bỏ qua", flush=True)
        return

    def _go():
        import urllib.request as _u
        # chỉ admin: loại bỏ mọi chat_id đang là tài xế (nếu có trong danh sách)
        targets = list(OWNER_CHAT_IDS)
        try:
            with db() as _c:
                _rows = _c.execute("SELECT chat_id, role, driver_id FROM bot_users").fetchall()
            _drv = {str(r["chat_id"]) for r in _rows
                    if r.get("driver_id") or (r.get("role") or "") != "owner"}
            targets = [c for c in targets if str(c) not in _drv]
        except Exception:
            pass
        for cid in targets:
            try:
                data = urllib.parse.urlencode({"chat_id": cid, "text": text, "parse_mode": "HTML",
                                               "disable_web_page_preview": "true"}).encode()
                req = _u.Request(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data=data)
                _u.urlopen(req, timeout=8).read()
            except Exception as e:
                print(f"[notify] gửi {cid} lỗi: {type(e).__name__}: {e}", flush=True)

    import threading as _threading
    _threading.Thread(target=_go, daemon=True).start()


DB_DSN = os.environ.get("DATABASE_URL", "postgresql://rental:rental@db:5432/rental")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "").encode()
SESSION_DAYS = 30
MAX_FAILS = 5            # số lần sai tối đa
LOCK_MINUTES = 15        # khoá bao lâu
UPLOAD_DIR = Path(os.environ.get("UPLOAD_DIR", "/data/uploads"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# giờ Việt Nam dùng khi hiển thị (KHÔNG dùng giờ container)
try:
    from zoneinfo import ZoneInfo
    tz_vn = ZoneInfo("Asia/Ho_Chi_Minh")
except Exception:                                    # pragma: no cover
    tz_vn = timezone(timedelta(hours=7))

app = FastAPI(title="Rental Ops")


@app.exception_handler(RequestValidationError)
async def _validation_friendly(request: Request, exc: RequestValidationError):
    """Thiếu ô bắt buộc / sai định dạng → quay lại trang tài xế với câu dễ hiểu."""
    pth = str(request.url.path)
    if pth.startswith(("/c/", "/taixe")):
        try:
            missing = []
            for e in exc.errors():
                loc = ".".join(str(x) for x in e.get("loc", []) if x != "body")
                missing.append(loc or "dữ liệu")
            detail = "Thiếu/sai thông tin: " + ", ".join(sorted(set(missing)))[:200]
        except Exception:
            detail = "Thông tin gửi lên chưa đúng định dạng"
        print(f"[http-422] {request.method} {pth} → {detail}", flush=True)
        back = request.headers.get("referer") or pth
        for suf in ("/close", "/start", "/ocr"):
            if pth.endswith(suf):
                back = pth[: -len(suf)]
        sep = "&" if "?" in back else "?"
        return RedirectResponse(back + sep + "err=" + urllib.parse.quote(detail), status_code=303)
    return JSONResponse({"detail": exc.errors()}, status_code=422)


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception):
    """Không để tài xế thấy màn hình 'Internal server error' trống rỗng."""
    print(f"[LOI-500] {request.method} {request.url.path} → {type(exc).__name__}: {exc}", flush=True)
    pth = request.url.path
    back = request.headers.get("referer") or pth
    if pth.endswith("/close"):
        back = pth[: -len("/close")]
    sep = "&" if "?" in back else "?"
    return RedirectResponse(
        back + sep + "err=" + urllib.parse.quote(
            "Hệ thống gặp lỗi khi lưu số liệu (đã ghi nhận sự cố). "
            "Anh/chị bấm lại KẾT THÚC CA giúp em; nếu vẫn lỗi thì báo chủ xe ngay ạ."),
        status_code=303)
templates = Jinja2Templates(directory="templates")
ALLOWED_IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
MAX_UPLOAD_BYTES = 25 * 1024 * 1024   # ảnh điện thoại thường 3-12MB; browser tự nén trước khi gửi


@app.get("/uploads/{name}")
def serve_upload(name: str):
    """Chỉ trả ảnh đúng đuôi; ép tải về + sandbox để chặn HTML/JS chạy trên origin."""
    from fastapi.responses import FileResponse
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(404, "Not found")
    p = UPLOAD_DIR / name
    if not p.is_file() or p.suffix.lower() not in ALLOWED_IMG_EXT:
        raise HTTPException(404, "Not found")
    return FileResponse(p, headers={
        "Content-Disposition": f'attachment; filename="{name}"',
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "X-Content-Type-Options": "nosniff",
    })

fmt_vnd = lambda n: f"{int(n or 0):,}".replace(",", ".") if n is not None else "0"
templates.env.filters["vnd"] = fmt_vnd


def db():
    return psycopg.connect(DB_DSN, row_factory=dict_row, autocommit=True)


# ─────────────────────────── bảo mật / xác thực ───────────────────────────
def hash_password(pw: str) -> str:
    """scrypt: chuẩn mạnh, có sẵn trong Python (không cần thư viện ngoài)."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${dk.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        algo, n, r, pp, salt_hex, hash_hex = stored.split("$")
        dk = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt_hex),
                            n=int(n), r=int(r), p=int(pp), dklen=len(bytes.fromhex(hash_hex)))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def make_session(uid: int) -> str:
    payload = base64.urlsafe_b64encode(
        jsonlib.dumps({"uid": uid, "exp": int(time.time()) + SESSION_DAYS * 86400}).encode()
    ).decode()
    sig = hmac.new(SESSION_SECRET, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def read_session(value: Optional[str]):
    if not value or "." not in value:
        return None
    payload, sig = value.rsplit(".", 1)
    expect = hmac.new(SESSION_SECRET, payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expect):
        return None
    try:
        data = jsonlib.loads(base64.urlsafe_b64decode(payload.encode()))
    except Exception:
        return None
    if data.get("exp", 0) < time.time():
        return None
    return data


def client_ip(request: Request) -> str:
    return (request.headers.get("cf-connecting-ip")
            or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            or (request.client.host if request.client else "?"))


def lock_minutes_left(conn, ip: str) -> int:
    row = conn.execute("""SELECT COUNT(*) AS c, MAX(at) AS last FROM login_attempts
                          WHERE ip=%s AND NOT success AND at > now() - INTERVAL '15 minutes'""",
                       (ip,)).fetchone()
    if row["c"] < MAX_FAILS:
        return 0
    from datetime import datetime, timedelta, timezone
    unlock = row["last"] + timedelta(minutes=LOCK_MINUTES)
    left = int((unlock - datetime.now(timezone.utc)).total_seconds() // 60) + 1
    return max(left, 1)


# ─────────────────────────── tiện ích tính tiền ────────────────────────────
def day_type_of(conn, vehicle_id: int, d: date) -> dict:
    row = conn.execute(
        "SELECT * FROM day_plans WHERE vehicle_id=%s AND day=%s", (vehicle_id, d)
    ).fetchone()
    return row or {"day_type": "share50", "flat_fee": 0, "flat_driver_id": None}


def shift_money(shift: dict, rev: Optional[dict], plan: dict) -> dict:
    """Tính phần chia cho 1 ca. Trả về dict tiền."""
    net = int((rev or {}).get("app_net_income") or 0)
    bonus = int((rev or {}).get("app_bonus") or 0)
    support = int((rev or {}).get("app_weekly_support") or 0)
    outside = int((rev or {}).get("outside_amount") or 0)
    gross_app = net + bonus + support + outside      # phần được chia

    if plan.get("day_type") == "flat":
        # Ngày KHOÁN: doanh thu (app + thưởng + chạy ngoài) VẪN CHIA 50/50 như ngày thường,
        # tiền khoán là khoản cố định cộng thêm vào phần chủ xe.
        flat = int(plan.get("flat_fee") or 0)
        owner = gross_app // 2
        return {
            "mode": "flat", "gross_shared": gross_app,
            "owner_share": owner,
            "driver_share": gross_app - owner, "flat_fee": flat,
            "driver_kept": 0,
            "owner_total": owner + flat,
            "flat_paid": bool(plan.get("flat_paid", True)),
        }
    if plan.get("day_type") == "off":
        return {"mode": "off", "gross_shared": 0, "owner_share": 0, "driver_share": 0,
                "flat_fee": 0, "driver_kept": 0, "owner_total": 0}

    owner = gross_app // 2
    return {
        "mode": "share50", "gross_shared": gross_app, "owner_share": owner,
        "driver_share": gross_app - owner, "flat_fee": 0,
        "driver_kept": 0, "owner_total": owner,
    }


def get_driver_by_token(conn, token: str) -> dict:
    """Token phải đúng, tài xế còn hoạt động và link chưa hết hạn."""
    d = conn.execute("""SELECT * FROM drivers
                        WHERE login_token=%s AND status='active'
                          AND (login_token_expires_at IS NULL OR login_token_expires_at > now())""",
                     (token,)).fetchone()
    if not d:
        raise HTTPException(404, "Link không hợp lệ hoặc đã hết hạn")
    return d


# ─────────────────────────────── TÀI XẾ ───────────────────────────────────
def _no_shift_message(conn, driver_id) -> str:
    """Thông báo thân thiện khi không còn ca mở (thay cho lỗi JSON 400).

    Trường hợp hay gặp: tài xế bấm "Kết thúc ca" 2 lần (hoặc Messenger tải lại
    trang sau khi POST) → ca đã đóng rồi nên lần 2 không còn ca mở.
    """
    try:
        row = conn.execute("""SELECT to_char(ended_at AT TIME ZONE 'Asia/Ho_Chi_Minh','HH24:MI') AS hm,
                                     EXTRACT(EPOCH FROM (now() - ended_at))/60 AS mins
                              FROM shifts
                              WHERE driver_id=%s AND status='closed' AND ended_at IS NOT NULL
                              ORDER BY ended_at DESC LIMIT 1""", (driver_id,)).fetchone()
    except Exception:
        row = None
    if row and row["mins"] is not None and float(row["mins"]) < 720:      # trong 12 giờ
        return f"Ca này vừa kết thúc lúc {row['hm']} rồi ạ — không cần kết thúc lại."
    return "Hiện không có ca nào đang mở."


@app.get("/c/{token}", response_class=HTMLResponse)
def driver_home(request: Request, token: str, ok: str = None, err: str = None):
    with db() as conn:
        driver = get_driver_by_token(conn, token)
        vehicle = conn.execute("SELECT * FROM vehicles WHERE status='active' ORDER BY id LIMIT 1").fetchone()
        open_shift = conn.execute(
            "SELECT * FROM shifts WHERE driver_id=%s AND status='open' ORDER BY id DESC LIMIT 1",
            (driver["id"],)).fetchone()
        last_shifts = conn.execute("""
            SELECT s.*, r.app_net_income, r.app_bonus, r.outside_amount
            FROM shifts s LEFT JOIN revenues r ON r.shift_id = s.id
            WHERE s.driver_id=%s AND s.status='closed'
            ORDER BY s.started_at DESC LIMIT 5""", (driver["id"],)).fetchall()
        ocr_read = conn.execute("""SELECT * FROM ocr_reads WHERE shift_id=%s
                                   ORDER BY id DESC LIMIT 1""",
                                (open_shift["id"],)).fetchone() if open_shift else None
        # ảnh thu nhập đã thực sự lưu cho ca đang mở chưa (khác với "đã bấm đọc số từ ảnh")
        has_photo = False
        has_bonus = False
        bonus_required = False
        if open_shift:
            _r = conn.execute("SELECT app_photo, bonus_photo FROM revenues WHERE shift_id=%s",
                              (open_shift["id"],)).fetchone()
            has_photo = bool(_r and _r["app_photo"])
            has_bonus = bool(_r and _r["bonus_photo"])
            # ảnh thưởng bắt buộc với ca BẮT ĐẦU từ 02/12/2026 (giờ VN) trở đi
            bonus_required = conn.execute(
                "SELECT (started_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date >= DATE '2026-12-02' AS r"
                " FROM shifts WHERE id=%s", (open_shift["id"],)).fetchone()["r"]
        active_rental = conn.execute("""
            SELECT * FROM day_plans WHERE vehicle_id=%s AND day_type='flat'
              AND rental_start IS NOT NULL AND now() BETWEEN rental_start AND rental_end
            ORDER BY rental_start DESC LIMIT 1""", (vehicle["id"],)).fetchone() if vehicle else None
        month_total = conn.execute("""
            SELECT COALESCE(SUM(COALESCE(r.app_net_income,0)+COALESCE(r.app_bonus,0)
                   +COALESCE(r.app_weekly_support,0)+COALESCE(r.outside_amount,0)),0) AS gross
            FROM shifts s LEFT JOIN revenues r ON r.shift_id=s.id
            WHERE s.driver_id=%s AND s.status='closed'
              AND to_char(s.started_at,'YYYY-MM')=%s""",
            (driver["id"], date.today().strftime("%Y-%m"))).fetchone()
        bal = _month_balance(conn, driver["id"])
        inc = _driver_income(conn, driver["id"])
        active_rental = conn.execute("""SELECT * FROM day_plans WHERE vehicle_id=%s AND day=CURRENT_DATE
                AND day_type='flat' AND rental_start IS NOT NULL
                AND now() BETWEEN rental_start AND rental_end
                ORDER BY rental_start DESC LIMIT 1""",
                (vehicle["id"],)).fetchone() if vehicle else None
        open_shift = conn.execute("""SELECT * FROM shifts WHERE driver_id=%s AND status='open'
                                     ORDER BY id DESC LIMIT 1""", (driver["id"],)).fetchone()
        bonus_required = False
        if open_shift:
            bonus_required = conn.execute(
                "SELECT (started_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date >= DATE '2026-12-02' AS r"
                " FROM shifts WHERE id=%s", (open_shift["id"],)).fetchone()["r"]
        _day_blocks = shift_day_blocks(conn, open_shift) if open_shift else []
        return templates.TemplateResponse("driver.html", {
            "request": request, "driver": driver, "vehicle": vehicle,
            "open_shift": open_shift, "last_shifts": last_shifts,
            "month_gross": month_total["gross"], "bal": bal, "inc": inc,
            "day_blocks": _day_blocks, "bonus_required": bonus_required,
            "active_rental": active_rental, "ok": ok, "err": err,
            "today": date.today().isoformat()})


@app.post("/c/{token}/start")
async def driver_start(token: str, odo_start: str = Form(...), mode: str = Form("app"),
                       lat: Optional[str] = Form(None), lng: Optional[str] = Form(None),
                       photo: Optional[UploadFile] = File(None)):
    with db() as conn:
        driver = get_driver_by_token(conn, token)
        vehicle = conn.execute("SELECT * FROM vehicles WHERE status='active' ORDER BY id LIMIT 1").fetchone()
        exist = conn.execute(
            "SELECT id FROM shifts WHERE driver_id=%s AND status='open'", (driver["id"],)).fetchone()
        if exist:
            hm0 = conn.execute("""SELECT to_char(started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','HH24:MI') AS hm
                                  FROM shifts WHERE id=%s""", (exist["id"],)).fetchone()["hm"]
            return RedirectResponse(f"/c/{token}?ok=" + urllib.parse.quote(
                f"Bạn đang có ca mở từ {hm0} rồi ạ — không cần bắt đầu lại."), status_code=303)
        photo_path = await save_upload(photo, f"start-{driver['id']}")
        mode = mode if mode in ("app", "flat") else "app"
        odo_val = _num(odo_start)
        row = conn.execute("""INSERT INTO shifts(vehicle_id,driver_id,started_at,odo_start,start_photo,
                                                  start_lat,start_lng,status,mode)
                        VALUES(%s,%s,NOW(),%s,%s,%s,%s,'open',%s)
                        RETURNING id, to_char(started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','HH24:MI') AS hm""",
                     (vehicle["id"], driver["id"], odo_val, photo_path,
                      lat or None, lng or None, mode)).fetchone()
        _dname = driver["full_name"] + (f" · {driver['phone']}" if driver.get("phone") else "")
        _plate = vehicle.get("plate") or ""
        notify_owner(
            "🚗 <b>TÀI XẾ VÀO CA</b>\n"
            f"👤 <b>{_dname}</b>\n"
            f"🕒 <b>{row['hm']}</b> (giờ Hà Nội)\n"
            f"🔢 ODO đầu: <b>{odo_val:,}</b> km\n"
            f"🚙 Xe {_plate} · ca #{row['id']} · {'Chạy khoán' if mode == 'flat' else 'Chạy app'}\n"
            "📷 Ảnh vào ca: " + ("đã gửi" if photo_path else "<i>chưa có</i>"))
        return RedirectResponse(f"/c/{token}?ok=" + urllib.parse.quote(
        f"Đã bắt đầu ca lúc {row['hm']} (giờ Hà Nội) — tính từ lúc bấm nút"), status_code=303)


@app.post("/c/{token}/ocr")
async def driver_ocr(token: str, photo_income: UploadFile = File(...),
                     photo_bonus: Optional[UploadFile] = File(None)):
    with db() as conn:
        driver = get_driver_by_token(conn, token)
        shift = conn.execute("""SELECT * FROM shifts WHERE driver_id=%s AND status='open'
                                ORDER BY id DESC LIMIT 1""", (driver["id"],)).fetchone()
        if not shift:
            raise HTTPException(400, "Chưa bắt đầu ca")
        p1 = await save_upload(photo_income, f"income-{shift['id']}")
        p2 = await save_upload(photo_bonus, f"bonus-{shift['id']}") if photo_bonus and photo_bonus.filename else None
        sid, did = shift["id"], driver["id"]

    inc = read_income((UPLOAD_DIR / Path(p1).name).read_bytes()) if p1 else {}
    bon = read_bonus((UPLOAD_DIR / Path(p2).name).read_bytes()) if p2 else {}

    with db() as conn:
        conn.execute("""INSERT INTO ocr_reads(shift_id,driver_id,net,bonus,gross,online_hours,
                        accept_rate,raw_income,raw_bonus) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                     (sid, did, inc.get("net"), bon.get("bonus"), inc.get("gross"),
                      inc.get("online_hours"), inc.get("accept_rate"),
                      inc.get("raw"), bon.get("raw")))
        if p1:
            conn.execute("UPDATE shifts SET end_photo=COALESCE(end_photo,%s) WHERE id=%s", (p1, sid))
        if p2:
            conn.execute("UPDATE shifts SET end_photo2=%s WHERE id=%s", (p2, sid))
    return RedirectResponse(f"/c/{token}?ocr=1", status_code=303)


def _ocr_peek_json(data: bytes, kind: str):
    """Đọc số từ ảnh để GỢI Ý — không lưu gì, không kết luận đúng/sai."""
    try:
        if kind == "bonus":
            val = read_bonus(data).get("bonus")
        else:
            val = read_income(data).get("net")
    except Exception:
        return JSONResponse({"ok": False, "value": None,
                             "message": "Máy không đọc được ảnh này — bạn tự nhập số giúp em"})
    if not val:
        return JSONResponse({"ok": True, "value": None,
                             "message": "Máy không đọc chắc số trong ảnh — bạn tự nhập số giúp em"})
    return JSONResponse({"ok": True, "value": int(val), "message": ""})


@app.post("/c/{token}/ocr-peek")
async def driver_ocr_peek(token: str, kind: str = Form("income"), photo: UploadFile = File(...)):
    with db() as conn:
        get_driver_by_token(conn, token)
    data = await photo.read()
    return _ocr_peek_json(data, kind if kind in ("income", "bonus") else "income")


def _report_close(conn, shift, driver, plate, row, warn=False, why="") -> str:
    """Soạn tin báo cáo kết thúc ca gửi chủ xe: doanh thu + thưởng của CA đó."""
    def fmt(v):
        return f"{int(v or 0):,}".replace(",", ".")

    sid = shift["id"]
    rows = conn.execute("""SELECT day, net_part, bonus_part, outside_amount, app_photo, bonus_photo
                             FROM revenue_days WHERE shift_id=%s ORDER BY day""", (sid,)).fetchall()
    net = sum(int(r["net_part"] or 0) for r in rows)
    bon = sum(int(r["bonus_part"] or 0) for r in rows)
    out = sum(int(r["outside_amount"] or 0) for r in rows)
    total = net + bon + out
    km = max(0, int(shift["odo_end"] or 0) - int(shift["odo_start"] or 0))
    mode = shift.get("mode") or "app"

    head = (f"🏁 <b>KẾT THÚC CA #{sid}</b>\n"
            f"👤 <b>{driver['full_name']}</b>"
            + (f" · {driver['phone']}" if driver.get("phone") else "") + "\n"
            f"🚙 Xe {plate} · {'Thuê khoán' if mode == 'flat' else 'Chạy app'}\n"
            f"🕒 <b>{row['s']} → {row['e']}</b> ({row['mins']} phút) · <b>{km:,} km</b>".replace(",", "."))

    if mode == "flat":
        fees, unpaid = [], 0
        for d in [r["day"] for r in rows] or []:
            pl = day_type_of(conn, shift["vehicle_id"], d) or {}
            fee = int(pl.get("flat_fee") or 0)
            if fee:
                fees.append(fee)
                if not pl.get("flat_paid", True):
                    unpaid += fee
        fee_all = sum(fees)
        body = ("\n━━━━━━━━━━━━━━\n"
                "🏷️ <b>CA THUÊ KHOÁN</b> — không chia doanh thu\n"
                f"💵 Tiền khoán: <b>{fmt(fee_all)}đ</b>"
                + ("" if fee_all else " <i>(chưa đặt lịch khoán cho ngày này)</i>")
                + (f"\n⏳ <b>Chưa thu</b> — đã ghi vào công nợ tài xế" if unpaid else
                   ("\n✅ Đã thu" if fee_all else "")))
        if warn and why:
            body += f"\n⚠️ Ảnh: {why} — thầy kiểm tra lại"
        return head + body

    owner_share = total // 2
    driver_share = total - owner_share
    lines = ["\n━━━━━━━━━━━━━━", "💰 <b>DOANH THU CA NÀY</b>",
             f"• Thu nhập ròng: <b>{fmt(net)}đ</b>",
             f"• Thưởng: <b>{fmt(bon)}đ</b>",
             f"• Chạy ngoài app: <b>{fmt(out)}đ</b>",
             f"➡️ <b>Tổng: {fmt(total)}đ</b>"]
    # tổng CẢ NGÀY của chính tài xế này (mọi ca trong ngày) — không gộp tài xế khác
    did = int(shift.get("driver_id") or driver["id"])

    def _day_total(d):
        ds = conn.execute("""SELECT COALESCE(SUM(net_part),0) net, COALESCE(SUM(bonus_part),0) bonus,
                                    COALESCE(SUM(outside_amount),0) out_amount
                             FROM revenue_days WHERE day=%s AND driver_id=%s""",
                          (d, did)).fetchone()
        return int(ds["net"]) + int(ds["bonus"]) + int(ds["out_amount"])

    if len(rows) > 1:
        lines.append("<i>Theo từng ngày (phần ca này · cả ngày của tài xế):</i>")
        for r in rows:
            _dt = _day_total(r["day"])
            lines.append(f"   – {r['day'].strftime('%d/%m')}: ròng {fmt(r['net_part'])} + "
                         f"thưởng {fmt(r['bonus_part'])}" +
                         (f" + ngoài {fmt(r['outside_amount'])}" if int(r["outside_amount"] or 0) else "") +
                         f" · cả ngày <b>{fmt(_dt)}đ</b> (thầy {fmt(_dt // 2)}đ)")
    lines += [f"✂️ Chia 50/50: thầy <b>{fmt(owner_share)}đ</b> · tài xế <b>{fmt(driver_share)}đ</b>"]
    if len(rows) == 1:
        _d1 = rows[0]["day"]
        _dt = _day_total(_d1)
        lines.append(f"📅 Cả ngày {_d1.strftime('%d/%m')}: <b>{fmt(_dt)}đ</b> (thầy {fmt(_dt // 2)}đ)")
    n_app = sum(1 for r in rows if r["app_photo"])
    n_bon = sum(1 for r in rows if r["bonus_photo"])
    lines.append(f"📷 Ảnh: thu nhập {n_app}/{len(rows) or 1} · thưởng {n_bon}/{len(rows) or 1}")
    if warn and why:
        lines.append(f"⚠️ <b>Lệch ảnh</b>: {why} — thầy kiểm tra lại")
    return head + "\n".join(lines)


@app.get("/c/{token}/close")
def driver_close_get(token: str):
    """Mở link kết thúc ca bằng GET → quay về trang ca, không trả 405."""
    return RedirectResponse(f"/c/{token}", status_code=303)


@app.get("/c/{token}/start")
def driver_start_get(token: str):
    return RedirectResponse(f"/c/{token}", status_code=303)


@app.post("/c/{token}/close")
async def driver_close(request: Request, token: str, odo_end: str = Form(...),
                       app_net_income: int = Form(0), app_bonus: int = Form(0),
                       app_weekly_support: int = Form(0), app_gross_sales: int = Form(0),
                       outside_amount: int = Form(0),
                       online_hours: Optional[str] = Form(None), operating_hours: Optional[str] = Form(None),
                       accept_rate: Optional[str] = Form(None), complete_rate: Optional[str] = Form(None),
                       cancel_rate: Optional[str] = Form(None), operating_km: Optional[str] = Form(None),
                       bonus_program: Optional[str] = Form(None), note: Optional[str] = Form(None),
                       photo_income: Optional[UploadFile] = File(None),
                       photo_bonus: Optional[UploadFile] = File(None)):
    odo_end = _num(odo_end)
    with db() as conn:
        driver = get_driver_by_token(conn, token)
        shift = conn.execute(
            "SELECT * FROM shifts WHERE driver_id=%s AND status='open' ORDER BY id DESC LIMIT 1",
            (driver["id"],)).fetchone()
        if not shift:
            return RedirectResponse(
                f"/c/{token}?err=" + urllib.parse.quote(_no_shift_message(conn, driver["id"])),
                status_code=303)
        _ph0 = conn.execute("SELECT app_photo FROM revenues WHERE shift_id=%s",
                            (shift["id"],)).fetchone()
        # số km cuối ca phải lớn hơn km đầu ca
        if shift["odo_start"] and odo_end <= shift["odo_start"]:
            return RedirectResponse(f"/c/{token}?err=" + urllib.parse.quote(
                f"Số km cuối ca phải LỚN HƠN số km đầu ca ({shift['odo_start']:,} km) ạ. "
                f"Xem lại đồng hồ lúc kết thúc ca rồi nhập lại giúp em."), status_code=303)
        _pb0 = conn.execute("SELECT bonus_photo FROM revenues WHERE shift_id=%s",
                            (shift["id"],)).fetchone()
        _is_flat = (shift.get("mode") == "flat")
        _days = vn_days_of_shift(conn, shift["started_at"], None)
        _day_photos, _day_bonus = {}, {}
        if _is_flat:
            # CA THUÊ KHOÁN: khách đã trả tiền khoán → KHÔNG chụp ảnh, KHÔNG nhập doanh thu.
            # Chỉ ghi km cuối ca; gắn tài xế thuê vào lịch ngày đó để theo dõi phạt nguội.
            _net_ca = _bonus_ca = _out_ca = 0
            for _d in _days:
                conn.execute("""UPDATE day_plans SET flat_driver_id = COALESCE(flat_driver_id, %s)
                                 WHERE vehicle_id=%s AND day=%s""",
                             (driver["id"], shift["vehicle_id"], _d))
        else:
            # ── tiền + ảnh theo NGÀY (ca qua đêm: mỗi ngày 1 ảnh thu nhập) ──
            _form = await request.form()
            _days = vn_days_of_shift(conn, shift["started_at"], None)
            _day_photos = {}
            for _d in _days:
                _f = _form.get(f"photo_income_{_d}")
                if _f is not None and getattr(_f, "filename", ""):
                    _p = await save_upload(_f, f"income-{shift['id']}-{_d}")
                    if _p:
                        _day_photos[_d] = _p
            if photo_income and photo_income.filename and not _day_photos:
                _p = await save_upload(photo_income, f"income-{shift['id']}")
                if _p:
                    _day_photos[_days[-1]] = _p
            # ảnh THƯỞNG theo từng ngày (thưởng mỗi ngày mỗi khác)
            _day_bonus = {}
            for _d in _days:
                _f = _form.get(f"photo_bonus_{_d}")
                if _f is not None and getattr(_f, "filename", ""):
                    _p = await save_upload(_f, f"bonus-{shift['id']}-{_d}")
                    if _p:
                        _day_bonus[_d] = _p
            if photo_bonus and photo_bonus.filename and not _day_bonus:
                _p = await save_upload(photo_bonus, f"bonus-{shift['id']}")
                if _p:
                    _day_bonus[_days[-1]] = _p
            _net_ca, _bonus_ca, _out_ca, _day_err = handle_day_parts(
                conn, shift, _form, driver["id"], _day_photos, _day_bonus)
            if _day_err:
                return RedirectResponse(f"/c/{token}?err=" + urllib.parse.quote(_day_err), status_code=303)
        p1 = next(iter(_day_photos.values()), None) or (_ph0 or {}).get("app_photo")
        p2 = next(iter(_day_bonus.values()), None) or (_pb0 or {}).get("bonus_photo")
        row = conn.execute("""UPDATE shifts SET ended_at=NOW(), odo_end=%s, end_photo=COALESCE(%s,end_photo),
                        note=COALESCE(%s,note), status='closed' WHERE id=%s
                        RETURNING to_char(started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','HH24:MI') AS s,
                                  to_char(ended_at   AT TIME ZONE 'Asia/Ho_Chi_Minh','HH24:MI') AS e,
                                  GREATEST(1, round(EXTRACT(EPOCH FROM (ended_at-started_at))/60))::int AS mins""",
                     (odo_end, p1, note, shift["id"])).fetchone()
        conn.execute("""INSERT INTO revenues(shift_id,app_net_income,app_bonus,app_weekly_support,app_gross_sales,
                        bonus_program,outside_amount,online_hours,operating_hours,accept_rate,complete_rate,
                        cancel_rate,operating_km,app_photo,bonus_photo,declared_by)
                        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (shift_id) DO UPDATE SET
                          app_net_income=EXCLUDED.app_net_income, app_bonus=EXCLUDED.app_bonus,
                          app_weekly_support=EXCLUDED.app_weekly_support, app_gross_sales=EXCLUDED.app_gross_sales,
                          outside_amount=EXCLUDED.outside_amount, online_hours=EXCLUDED.online_hours,
                          operating_hours=EXCLUDED.operating_hours, accept_rate=EXCLUDED.accept_rate,
                          complete_rate=EXCLUDED.complete_rate, cancel_rate=EXCLUDED.cancel_rate,
                          operating_km=EXCLUDED.operating_km, app_photo=COALESCE(EXCLUDED.app_photo, revenues.app_photo),
                          bonus_photo=COALESCE(EXCLUDED.bonus_photo, revenues.bonus_photo)""",
                     (shift["id"], _net_ca, _bonus_ca, app_weekly_support, app_gross_sales,
                      bonus_program or None, _out_ca,
                      to_num(online_hours), to_num(operating_hours), to_num(accept_rate),
                      to_num(complete_rate), to_num(cancel_rate), to_num(operating_km), p1, p2, driver["id"]))
        # đối chiếu với OCR (nếu có): lệch >5% thì gắn cờ để chủ xe kiểm tra
        ocr = conn.execute("""SELECT * FROM ocr_reads WHERE shift_id=%s ORDER BY id DESC LIMIT 1""",
                           (shift["id"],)).fetchone()
        if ocr:
            mismatch = False
            if ocr["net"]:
                _lastc = conn.execute("""SELECT net_cum FROM revenue_days WHERE shift_id=%s
                                     ORDER BY day DESC LIMIT 1""", (shift["id"],)).fetchone()
            _cmp_net = int((_lastc or {}).get("net_cum") or _net_ca)
            mismatch = abs(_cmp_net - int(ocr["net"])) > max(int(ocr["net"]) * 0.05, 5000)
            conn.execute("""UPDATE revenues SET app_ocr_net=%s, app_ocr_bonus=%s,
                            mismatch_flag=COALESCE(mismatch_flag,FALSE) OR %s WHERE shift_id=%s""",
                         (ocr["net"], ocr["bonus"], mismatch, shift["id"]))
        # OCR TỪNG ẢNH theo ngày, đối chiếu với lũy kế của ngày đó
        warn, ocr_net2, why = verify_day_photos(conn, shift["id"])
        conn.execute("""UPDATE revenues SET mismatch_flag=COALESCE(mismatch_flag,FALSE) OR %s,
                        app_ocr_net=COALESCE(%s, app_ocr_net) WHERE shift_id=%s""",
                     (warn, ocr_net2, shift["id"]))
    tail = f" ⚠️ Ảnh thu nhập: {why} — chủ xe sẽ kiểm tra lại." if warn and why else ""
    # báo cáo kết thúc ca cho chủ xe (chạy nền, không làm hỏng thao tác tài xế)
    try:
        with db() as _c:          # mở kết nối riêng: kết nối của ca đã đóng ở trên
            _plate = _c.execute("SELECT plate FROM vehicles WHERE id=%s",
                                (shift["vehicle_id"],)).fetchone()
            _sh2 = _c.execute("SELECT * FROM shifts WHERE id=%s", (shift["id"],)).fetchone()
            _msg = _report_close(_c, _sh2, driver, (_plate or {}).get("plate") or "", row, warn, why)
        notify_owner(_msg)
    except Exception as _e:
        print(f"[notify-close] ca {shift['id']} lỗi: {type(_e).__name__}: {_e}", flush=True)
    return RedirectResponse(f"/c/{token}?ok=" + urllib.parse.quote(
        f"Đã kết thúc ca {row['s']}–{row['e']} ({row['mins']} phút) · giờ Hà Nội. Số liệu đã được ghi nhận." + tail),
        status_code=303)


async def save_upload(f: Optional[UploadFile], prefix: str) -> Optional[str]:
    """Chỉ nhận ảnh JPG/PNG/WEBP/HEIC, tối đa 8MB. Luôn lưu bằng đuôi an toàn."""
    if not f or not f.filename:
        return None
    ext = Path(f.filename).suffix.lower()
    if ext not in ALLOWED_IMG_EXT:
        raise HTTPException(400, "Chỉ nhận ảnh JPG/PNG/WEBP/HEIC")
    data = await f.read()
    if not data:
        raise HTTPException(400, "Ảnh tải lên bị rỗng (0KB) — chọn hoặc chụp lại ảnh khác ạ.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(400, f"Ảnh quá lớn ({len(data) // 1024 // 1024}MB). "
                                 f"Tối đa {MAX_UPLOAD_BYTES // 1024 // 1024}MB — chụp lại hoặc chọn ảnh nhỏ hơn ạ.")
    # xác nhận đúng là ảnh bằng magic bytes, không tin đuôi file
    head = data[:12]
    ok = (head[:3] == b"\xff\xd8\xff" or head[:8] == b"\x89PNG\r\n\x1a\n"
          or head[:4] == b"RIFF" and data[8:12] == b"WEBP"
          or data[4:8] == b"ftyp")
    if not ok:
        raise HTTPException(400, "File không phải ảnh hợp lệ")
    name = f"{prefix}-{secrets.token_hex(4)}{ext}"
    (UPLOAD_DIR / name).write_bytes(data)
    print(f"[upload] {prefix}: {f.filename} → {name} ({len(data) // 1024}KB)", flush=True)
    return f"/uploads/{name}"


def _num(v, default: int = 0) -> int:
    """Đọc số người dùng nhập: bỏ mọi dấu (. , khoảng trắng, chữ) — tránh ValueError 500."""
    if v is None:
        return default
    digits = "".join(ch for ch in str(v) if ch.isdigit())
    return int(digits) if digits else default


def to_num(v):
    if v is None or str(v).strip() == "":
        return None
    try:
        return float(str(v).replace(",", "."))
    except ValueError:
        return None


# ── TIỀN THEO NGÀY: ca chạy qua 00:00 phải tách phần theo từng ngày ──────────
def vn_days_of_shift(conn, started_at, ended_at=None) -> list:
    """Các ngày (giờ Hà Nội) mà ca chạy qua. Ca mở → tính tới hiện tại."""
    rows = conn.execute("""
        SELECT to_char(d,'YYYY-MM-DD') AS day
        FROM generate_series((%s AT TIME ZONE 'Asia/Ho_Chi_Minh')::date,
                             (COALESCE(%s, NOW()) AT TIME ZONE 'Asia/Ho_Chi_Minh')::date,
                             interval '1 day') AS d""", (started_at, ended_at)).fetchall()
    return [r["day"] for r in rows]


def day_declared(conn, driver_id: int, day: str, exclude_shift: int = 0) -> dict:
    """Phần tiền tài xế đã khai trong ngày `day` (không tính ca đang xét)."""
    rows = conn.execute("""
        SELECT rd.shift_id, rd.net_part, rd.bonus_part, rd.outside_amount,
               to_char(s.started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','HH24:MI') AS hm
        FROM revenue_days rd JOIN shifts s ON s.id = rd.shift_id
        WHERE rd.driver_id=%s AND rd.day=%s AND rd.shift_id <> %s
        ORDER BY rd.shift_id""", (driver_id, day, int(exclude_shift or 0))).fetchall()
    return {"net": sum(int(r["net_part"] or 0) for r in rows),
            "bonus": sum(int(r["bonus_part"] or 0) for r in rows),
            "outside": sum(int(r["outside_amount"] or 0) for r in rows),
            "rows": rows}


def shift_day_blocks(conn, shift) -> list:
    """Khối nhập liệu theo ngày cho form kết thúc ca (1 ngày, hoặc 2 ngày nếu qua đêm)."""
    days = vn_days_of_shift(conn, shift["started_at"], None)
    out = []
    for i, day in enumerate(days):
        d = day_declared(conn, shift["driver_id"], day, shift["id"])
        _ph = conn.execute("""SELECT app_photo, bonus_photo FROM revenue_days
                              WHERE shift_id=%s AND day=%s""", (shift["id"], day)).fetchone()
        _d = day if hasattr(day, "strftime") else date.fromisoformat(str(day))
        _plan = day_type_of(conn, shift["vehicle_id"], _d) if shift.get("vehicle_id") else {}
        out.append({"day": day, "label": f"{str(day)[8:10]}/{str(day)[5:7]}",
                    "day_type": _plan.get("day_type", "share50"),
                    "flat_fee": int(_plan.get("flat_fee") or 0),
                    "is_first": i == 0, "is_last": i == len(days) - 1,
                    "cross": len(days) > 1, "declared": d,
                    "photo": (_ph or {}).get("app_photo"),
                    "bonus_photo": (_ph or {}).get("bonus_photo")})
    return out


def handle_day_parts(conn, shift, form, driver_id: int, day_photos: dict = None,
                     day_bonus_photos: dict = None):
    """Đọc các ô lũy kế theo từng ngày → trả (net_ca, bonus_ca, outside_ca, lỗi).
    Mỗi ngày: tài xế nhập SỐ LŨY KẾ trên app; phần của ca = lũy kế − phần đã khai
    của các ca khác trong cùng ngày ⇒ không thể cộng trùng tiền."""
    days = vn_days_of_shift(conn, shift["started_at"], None)
    net_tot = bonus_tot = out_tot = 0
    has_day_fields = any(f"cum_net_{d}" in form for d in days)

    if not has_day_fields:
        # KHÔNG cho ghi khống số 0 khi trang là bản cũ (từng làm mất dữ liệu ca thật)
        return 0, 0, 0, ("Trang đang là bản cũ nên chưa gửi được số liệu. "
                         "Anh/chị kéo xuống để TẢI LẠI TRANG (hoặc mở lại link) rồi nhập lại giúp em ạ.")

    errs = []
    for i, day in enumerate(days):
        lb = f"{day[8:10]}/{day[5:7]}"
        prev = day_declared(conn, driver_id, day, shift["id"])
        raw_n = str(form.get(f"cum_net_{day}") or "").strip()
        cum_n = _num(raw_n)
        cum_b = _num(form.get(f"cum_bonus_{day}"))
        out_a = _num(form.get(f"outside_{day}"))
        _photo = (day_photos or {}).get(day)
        _bonus_photo = (day_bonus_photos or {}).get(day)
        _old = conn.execute("""SELECT app_photo, bonus_photo FROM revenue_days
                               WHERE shift_id=%s AND day=%s""", (shift["id"], day)).fetchone()
        _old = _old or {}
        # 1) số lũy kế
        if not raw_n:
            errs.append(f"ngày {lb}: chưa nhập LŨY KẾ thu nhập ròng"
                        + (f" (phải ≥ {prev['net']:,} đ đã khai trong ngày)" if prev["net"] else ""))
        elif cum_n < prev["net"]:
            errs.append(f"ngày {lb}: lũy kế {cum_n:,} đ nhỏ hơn phần đã khai trong ngày ({prev['net']:,} đ)")
        if cum_b < prev["bonus"]:
            errs.append(f"ngày {lb}: lũy kế thưởng {cum_b:,} đ nhỏ hơn phần đã khai ({prev['bonus']:,} đ)")
        # 2) ảnh thu nhập
        if not _photo and not _old.get("app_photo"):
            errs.append(f"ngày {lb}: thiếu ẢNH màn hình THU NHẬP")
        # 3) ảnh thưởng (bắt buộc từ 02/12/2026)
        if day >= "2026-12-02" and not _bonus_photo and not _old.get("bonus_photo"):
            errs.append(f"ngày {lb}: thiếu ẢNH màn hình THƯỞNG")
        if not errs:
            part_n = cum_n - prev["net"]
            part_b = cum_b - prev["bonus"]
            _save_day_row(conn, shift["id"], driver_id, day, cum_n, cum_b, out_a, part_n, part_b,
                          app_photo=_photo, bonus_photo=_bonus_photo)
            net_tot += part_n
            bonus_tot += part_b
            out_tot += out_a
    if errs:
        try:
            print(f"[close-chan] shift={shift['id']} lỗi: {'; '.join(errs)}", flush=True)
        except Exception:
            pass
        msg = ("Chưa kết thúc ca được vì:\n• " + "\n• ".join(errs))
        if len(days) > 1:
            msg += f"\n(Ca này chạy {len(days)} ngày nên mỗi ngày đều cần đủ số + 2 ảnh.)"
        return 0, 0, 0, msg.replace(",", ".")
    return net_tot, bonus_tot, out_tot, None


def _save_day_row(conn, shift_id: int, driver_id: int, day: str,
                  net_cum: int, bonus_cum: int, outside: int, net_part: int, bonus_part: int,
                  app_photo: str = None, bonus_photo: str = None):
    conn.execute("""INSERT INTO revenue_days(shift_id, driver_id, day, net_cum, bonus_cum,
                        outside_amount, net_part, bonus_part, app_photo, bonus_photo)
                    VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (shift_id, day) DO UPDATE
                    SET net_cum=EXCLUDED.net_cum, bonus_cum=EXCLUDED.bonus_cum,
                        outside_amount=EXCLUDED.outside_amount,
                        net_part=EXCLUDED.net_part, bonus_part=EXCLUDED.bonus_part,
                        app_photo=COALESCE(EXCLUDED.app_photo, revenue_days.app_photo),
                        bonus_photo=COALESCE(EXCLUDED.bonus_photo, revenue_days.bonus_photo)""",
                 (shift_id, driver_id, day, net_cum, bonus_cum, outside, net_part, bonus_part,
                  app_photo, bonus_photo))

    # ghi loại ngày (khoán / chia 50-50) cho TỪNG NGÀY để tính tiền về sau không nhầm
    try:
        conn.execute("""UPDATE revenue_days rd
                           SET billing_mode = CASE WHEN EXISTS (
                                 SELECT 1 FROM shifts s
                                 JOIN day_plans dp ON dp.vehicle_id = s.vehicle_id AND dp.day = rd.day
                                 WHERE s.id = rd.shift_id AND dp.day_type = 'flat')
                               THEN 'flat' ELSE 'app' END
                         WHERE rd.shift_id = %s""", (shift_id,))
    except Exception as e:
        print(f"[billing_mode] shift={shift_id} lỗi: {type(e).__name__}: {e}", flush=True)


def _ddm(d) -> str:
    """ngày dạng DD/MM — chấp nhận cả date và chuỗi ISO."""
    try:
        return d.strftime("%d/%m")
    except AttributeError:
        return f"{str(d)[8:10]}/{str(d)[5:7]}"


def verify_day_photos(conn, shift_id: int):
    """OCR ảnh thu nhập của TỪNG ngày, đối chiếu với số lũy kế của ngày đó.
    Trả (có_lệch, ocr_net_đầu_tiên, mô_tả_lệch)."""
    rows = conn.execute("""SELECT day, app_photo, bonus_photo, net_cum, bonus_cum
                           FROM revenue_days WHERE shift_id=%s ORDER BY day""",
                        (shift_id,)).fetchall()
    bad, first_ocr, why = False, None, ""
    for r in rows:
        p = r["app_photo"]
        if p:
            fp = UPLOAD_DIR / Path(p).name
            if fp.exists():
                warn, ocr_net, w = check_income_photo(p, int(r["net_cum"] or 0), 0)
                conn.execute("""UPDATE revenue_days SET ocr_net=%s, mismatch=%s
                                WHERE shift_id=%s AND day=%s""",
                             (ocr_net, bool(warn), shift_id, r["day"]))
                if warn and not bad:
                    why = f"ngày {_ddm(r['day'])} — {w}"
                bad = bad or bool(warn)
                if first_ocr is None:
                    first_ocr = ocr_net
        # ảnh thưởng của ngày: OCR riêng, so với lũy kế thưởng ngày đó
        bp = r["bonus_photo"]
        if bp:
            fbp = UPLOAD_DIR / Path(bp).name
            if fbp.exists():
                try:
                    bocr = read_bonus(fbp.read_bytes()).get("bonus")
                except Exception:
                    bocr = None
                conn.execute("UPDATE revenue_days SET ocr_bonus=%s WHERE shift_id=%s AND day=%s",
                             (bocr, shift_id, r["day"]))
                _cum_b = int(r["bonus_cum"] or 0)
                if bocr and _cum_b and abs(int(bocr) - _cum_b) > max(int(_cum_b) * 0.05, 5000):
                    conn.execute("""UPDATE revenue_days SET mismatch=TRUE
                                    WHERE shift_id=%s AND day=%s""", (shift_id, r["day"]))
                    if not bad:
                        why = (f"thưởng ngày {_ddm(r['day'])}: "
                               f"ảnh ghi {int(bocr):,} đ ≠ khai {_cum_b:,} đ").replace(",", ".")
                    bad = True
    return bad, first_ocr, why


# ─────────────────────────────── ADMIN ────────────────────────────────────
# URL sạch: thông báo "ok"/"err" (tiếng Việt → %C4%90%C3%A3…) không nằm trên
# thanh địa chỉ nữa. Chúng được gói vào cookie tạm (flash) rồi gắn lại vào
# query ở phía server, nên template vẫn đọc request.query_params như cũ mà
# URL người dùng thấy chỉ còn ?m=YYYY-MM.
_FLASH_COOKIE = "fl"


def _flash_split(pairs):
    msg, rest = {}, []
    for _k, _v in pairs:
        if _k in ("ok", "err") and _v:
            msg.setdefault(_k, _v)
        else:
            rest.append((_k, _v))
    return msg, rest


def _flash_cookie_value(msg: dict) -> str:
    # bỏ dấu "=" để Morsel không bọc cookie trong dấu ngoặc kép (nếu bọc, cả
    # header Cookie sẽ bị http.cookies bỏ → mất luôn cookie đăng nhập)
    return base64.urlsafe_b64encode(
        jsonlib.dumps(msg, ensure_ascii=False).encode("utf-8")).decode("ascii").rstrip("=")


@app.middleware("http")
async def flash_off_url(request: Request, call_next):
    if request.method == "GET":
        qs = request.scope.get("query_string", b"").decode("utf-8", "replace")
        msg, rest = _flash_split(urllib.parse.parse_qsl(qs, keep_blank_values=True))
        if msg:  # link cũ / F5 trên URL có ok=… → chuyển sang URL sạch
            url = urllib.parse.quote(request.url.path)
            if rest:
                url += "?" + urllib.parse.urlencode(rest, quote_via=urllib.parse.quote)
            resp = RedirectResponse(url, status_code=303)
            resp.set_cookie(_FLASH_COOKIE, _flash_cookie_value(msg), path="/",
                            httponly=True, samesite="lax",
                            secure=request.url.scheme == "https", max_age=120)
            return resp
        ck = request.cookies.get(_FLASH_COOKIE)
        if ck:
            try:
                _raw = ck.encode("ascii")
                flash = jsonlib.loads(base64.urlsafe_b64decode(
                    _raw + b"=" * (-len(_raw) % 4)).decode("utf-8"))
            except Exception:
                flash = {}
            add = [(_k, str(flash[_k])) for _k in ("ok", "err") if flash.get(_k)]
            if add:
                request.scope["query_string"] = urllib.parse.urlencode(
                    rest + add, quote_via=urllib.parse.quote).encode("utf-8")
                resp = await call_next(request)
                resp.delete_cookie(_FLASH_COOKIE, path="/")
                return resp
    resp = await call_next(request)
    loc = resp.headers.get("location")
    if loc and "?" in loc and ("ok=" in loc or "err=" in loc):
        parts = urllib.parse.urlsplit(loc)
        msg, rest = _flash_split(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
        if msg:
            resp.headers["location"] = urllib.parse.urlunsplit(
                (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(
                    rest, quote_via=urllib.parse.quote), parts.fragment))
            resp.set_cookie(_FLASH_COOKIE, _flash_cookie_value(msg), path="/",
                            httponly=True, samesite="lax",
                            secure=parts.scheme == "https", max_age=120)
    return resp


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'self'")
    _ct = (resp.headers.get("content-type") or "").lower()
    if _ct.startswith("application/json") and "charset" not in _ct:
        resp.headers["content-type"] = "application/json; charset=utf-8"
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


@app.exception_handler(StarletteHTTPException)
async def http_exc_handler(request: Request, exc: StarletteHTTPException):
    _p = str(request.url.path)
    if exc.status_code == 401 and _p.startswith(("/admin", "/nhap-lieu", "/api/")):
        return RedirectResponse("/login", status_code=303)
    # tài xế mở bằng trang cũ /taixe mà phiên đăng nhập đã hết hạn → về trang đăng nhập,
    # KHÔNG để họ thấy chuỗi JSON {"detail": ...} bị lỗi font
    if exc.status_code == 401 and _p.startswith(("/taixe", "/c/")):
        return RedirectResponse("/login?err=" + urllib.parse.quote(
            "Phiên đăng nhập đã hết hạn — anh/chị vui lòng đăng nhập lại để tiếp tục vào ca ạ."),
            status_code=303)
    if exc.status_code == 403:
        u = current_user(request)
        if u and u["role"] == "driver":
            return RedirectResponse("/taixe", status_code=303)
        return RedirectResponse("/nhap-lieu", status_code=303)
    # 400/413/415/422 khi tài xế thao tác bằng trình duyệt (ảnh sai, quá lớn, thiếu ô…)
    # → quay lại trang kèm banner dễ hiểu, KHÔNG trả JSON thô / Internal server error
    if exc.status_code in (400, 413, 415, 422):
        pth = str(request.url.path)
        accept = (request.headers.get("accept") or "").lower()
        if "text/html" in accept or pth.startswith(("/c/", "/taixe")):
            print(f"[http-{exc.status_code}] {request.method} {pth} → {exc.detail}", flush=True)
            back = request.headers.get("referer") or pth
            for suf in ("/close", "/start", "/ocr"):
                if pth.endswith(suf):
                    back = pth[: -len(suf)]
            sep = "&" if "?" in back else "?"
            return RedirectResponse(f"{back}{sep}err=" + urllib.parse.quote(str(exc.detail)),
                                    status_code=303)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


ROLE_LABEL = {"owner": "Chủ xe", "entry": "Nhập liệu", "driver": "Tài xế"}


def current_user(request: Request) -> Optional[dict]:
    data = read_session(request.cookies.get("sess"))
    if not data:
        return None
    with db() as conn:
        return conn.execute("SELECT id, username, role, active, driver_id FROM users WHERE id=%s",
                            (data["uid"],)).fetchone()


def require_role(*roles):
    """Dependency: chỉ cho phép các role được liệt kê."""
    def dep(request: Request):
        u = current_user(request)
        if not u or not u["active"]:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Cần đăng nhập")
        if u["role"] not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Không có quyền truy cập")
        return u
    return dep


require_admin = require_role("owner")   # toàn quyền: chỉ chủ xe
require_staff = require_role("owner", "entry")   # nhập liệu: cả 2 role
require_driver = require_role("driver")          # tài xế: chỉ dữ liệu của mình


# ──────────────────────── TÀI XẾ (đăng nhập riêng) ────────────────────────
def _driver_ctx(conn, did: int):
    vehicle = conn.execute("SELECT * FROM vehicles WHERE status='active' ORDER BY id LIMIT 1").fetchone()
    open_shift = conn.execute("""SELECT * FROM shifts WHERE driver_id=%s AND status='open'
                                 ORDER BY id DESC LIMIT 1""", (did,)).fetchone()
    last_shifts = conn.execute("""SELECT s.*, r.app_net_income, r.app_bonus, r.outside_amount
        FROM shifts s LEFT JOIN revenues r ON r.shift_id=s.id
        WHERE s.driver_id=%s AND s.status='closed' ORDER BY s.started_at DESC LIMIT 8""", (did,)).fetchall()
    return vehicle, open_shift, last_shifts


def _driver_income(conn, did: int):
    """Thu nhập của chính tài xế: hôm nay, cả tháng, từng ngày, mỗi giờ, mỗi km."""
    m = date.today().strftime("%Y-%m")
    rows = conn.execute("""
        SELECT s.id, s.started_at, s.ended_at, COALESCE(s.km_run,0) AS km,
               COALESCE(r.app_net_income,0) AS net, COALESCE(r.app_bonus,0) AS bonus,
               COALESCE(r.app_weekly_support,0) AS support, COALESCE(r.outside_amount,0) AS outside,
               r.online_hours, COALESCE(p.day_type,'share50') AS day_type, COALESCE(p.flat_fee,0) AS flat_fee
        FROM shifts s LEFT JOIN revenues r ON r.shift_id = s.id
        LEFT JOIN day_plans p ON p.vehicle_id=s.vehicle_id AND p.day=date(s.started_at)
        WHERE s.driver_id=%s AND s.status='closed' AND to_char(s.started_at,'YYYY-MM')=%s
        ORDER BY s.started_at""", (did, m)).fetchall()

    def gross_of(r):
        return int(r["net"]) + int(r["bonus"]) + int(r["support"]) + int(r["outside"])

    def mine_of(r):
        """Tài xế luôn được chia 50% doanh thu (kể cả ngày khoán)."""
        return gross_of(r) // 2

    month_gross = sum(gross_of(r) for r in rows)
    month_mine = sum(mine_of(r) for r in rows)
    km = sum(int(r["km"] or 0) for r in rows)
    hours = sum(float(r["online_hours"] or 0) for r in rows)
    if not hours:
        for r in rows:
            if r["ended_at"]:
                hours += (r["ended_at"] - r["started_at"]).total_seconds() / 3600
    # gộp theo NGÀY — dùng revenue_days để ca qua 00:00 được tách phần đúng ngày
    parts = conn.execute("""
        SELECT rd.day, rd.shift_id,
               COALESCE(rd.net_part,0) AS net_part, COALESCE(rd.bonus_part,0) AS bonus_part,
               COALESCE(rd.outside_amount,0) AS outside,
               COALESCE(p.day_type,'share50') AS day_type, COALESCE(s.km_run,0) AS km,
               COALESCE(r.app_weekly_support,0) AS support, r.online_hours,
               s.started_at, s.ended_at,
               ((s.started_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date = rd.day) AS is_start_day
        FROM revenue_days rd
        JOIN shifts s ON s.id = rd.shift_id
        LEFT JOIN revenues r ON r.shift_id = rd.shift_id
        LEFT JOIN day_plans p ON p.vehicle_id=s.vehicle_id AND p.day=rd.day
        WHERE rd.driver_id=%s AND to_char(rd.day,'YYYY-MM')=%s
        ORDER BY rd.day""", (did, m)).fetchall()

    days = {}
    for q in parts:
        d = q["day"]
        x = days.setdefault(d, {"day": d, "gross": 0, "km": 0, "hours": 0.0, "n": 0,
                                "mine": 0, "flat": False})
        support = int(q["support"] or 0) if q["is_start_day"] else 0
        gross = int(q["net_part"]) + int(q["bonus_part"]) + int(q["outside"]) + support
        x["gross"] += gross
        x["mine"] += gross // 2
        if q["day_type"] == "flat":
            x["flat"] = True
        if q["is_start_day"]:
            x["km"] += int(q["km"] or 0)
            x["n"] += 1
            if q["online_hours"]:
                x["hours"] += float(q["online_hours"])
            elif q["ended_at"]:
                # chưa nhập giờ online trên app → tính theo giờ bấm vào/ra ca
                x["hours"] += (q["ended_at"] - q["started_at"]).total_seconds() / 3600
    if not parts:   # dự phòng: chưa có revenue_days thì tính như cũ
        for r in rows:
            d = r["started_at"].date()
            x = days.setdefault(d, {"day": d, "gross": 0, "km": 0, "hours": 0.0, "n": 0,
                                    "mine": 0, "flat": False})
            x["mine"] += mine_of(r)
            if r["day_type"] == "flat":
                x["flat"] = True
            x["gross"] += gross_of(r)
            x["km"] += int(r["km"] or 0)
            x["n"] += 1
            if r["online_hours"]:
                x["hours"] += float(r["online_hours"])
            elif r["ended_at"]:
                x["hours"] += (r["ended_at"] - r["started_at"]).total_seconds() / 3600
    if parts:
        # tổng tháng phải lấy theo TỪNG NGÀY (ca qua 0h / ngày khoán xen ngày thường)
        month_gross = sum(x["gross"] for x in days.values())
        month_mine = sum(x["mine"] for x in days.values())
    day_list = sorted(days.values(), key=lambda x: x["day"], reverse=True)
    for x in day_list:
        x["mine"] = x["mine"]
        x["per_hour"] = int(x["mine"] / x["hours"]) if x["hours"] else 0
    t = days.get(date.today(), {"gross": 0, "km": 0, "hours": 0.0, "n": 0, "mine": 0, "flat": False})
    return {
        "month": m, "n": len(rows), "km": km, "hours": round(hours, 1),
        "month_gross": month_gross, "month_mine": month_mine,
        "per_hour": int(month_mine / hours) if hours else 0,
        "per_km": int(month_mine / km) if km else 0,
        "today_gross": t["gross"], "today_mine": t["mine"], "today_flat": t["flat"],
        "today_hours": round(t["hours"], 1), "today_n": t["n"],
        "days": day_list,
    }


def outstanding_prev_map(conn, before_month: str = None) -> dict:
    """Nợ của các THÁNG TRƯỚC tháng hiện tại, gộp theo tài xế.

    Tiền tài xế trả được ghi theo NGÀY TRẢ (payments.paid_on) nên khi trả dồn nhiều
    tháng trong 1 lần, tháng hiện tại sẽ âm và tự bù lại ở tổng — vì vậy hàm này
    chỉ cộng phần phát sinh (owner_share + khoán chưa thu + nửa thưởng tháng − đã trả).
    Phạt nguội KHÔNG tính ở đây (không theo tháng, đã tính 1 lần ở tháng hiện tại).
    """
    cur = before_month or date.today().strftime("%Y-%m")
    months = conn.execute("""
        SELECT DISTINCT to_char(rd.day,'YYYY-MM') AS m FROM revenue_days rd
         WHERE to_char(rd.day,'YYYY-MM') < %s
        UNION
        SELECT DISTINCT to_char(paid_on,'YYYY-MM') FROM payments
         WHERE to_char(paid_on,'YYYY-MM') < %s
        ORDER BY 1""", (cur, cur)).fetchall()
    res = {}
    for r in months:
        for x in compute_settlement(conn, r["m"]):
            due = (int(x["owner_share"]) + int(x["flat_total"])
                   + int(x["bonus_owner"]) - int(x["paid"]))
            if due:
                d = res.setdefault(int(x["id"]), {"total": 0, "months": []})
                d["total"] += due
                d["months"].append({"month": r["m"], "due": due})
    return res


def _month_balance(conn, did: int):
    m = date.today().strftime("%Y-%m")
    agg = conn.execute("""SELECT COUNT(*) AS n, COALESCE(SUM(s.km_run),0) AS km,
            COALESCE(SUM(COALESCE(r.app_net_income,0)+COALESCE(r.app_bonus,0)
                +COALESCE(r.app_weekly_support,0)+COALESCE(r.outside_amount,0)),0) AS gross
        FROM shifts s LEFT JOIN revenues r ON r.shift_id=s.id
        WHERE s.driver_id=%s AND s.status='closed' AND to_char(s.started_at,'YYYY-MM')=%s""",
        (did, m)).fetchone()
    fines = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM fines
                            WHERE assigned_driver=%s AND status='open'""", (did,)).fetchone()["s"]
    bonus = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM monthly_bonuses
                            WHERE driver_id=%s AND month=%s AND status='confirmed'""", (did, m)).fetchone()["s"]
    paid = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM payments
                           WHERE driver_id=%s AND to_char(paid_on,'YYYY-MM')=%s""", (did, m)).fetchone()["s"]
    # phần chủ xe phải thu từ tài xế: ngày thường chia đôi, ngày khoán phần app thuộc chủ xe
    # doanh thu: MỌI ngày (kể cả ngày khoán) đều chia 50/50
    owed = conn.execute("""
        SELECT COALESCE(SUM(
            (rd.net_part + rd.bonus_part + rd.outside_amount
             + CASE WHEN (s.started_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date = rd.day
                    THEN COALESCE(r.app_weekly_support,0) ELSE 0 END)/2
        ),0) AS s
        FROM revenue_days rd
        JOIN shifts s ON s.id = rd.shift_id
        LEFT JOIN revenues r ON r.shift_id = rd.shift_id
        WHERE rd.driver_id=%s AND to_char(rd.day,'YYYY-MM')=%s""",
        (did, m)).fetchone()["s"]
    # tiền khoán CHƯA thu của chính tài xế này → cộng vào công nợ
    owed = int(owed) + int(conn.execute("""
        SELECT COALESCE(SUM(flat_fee),0) AS s FROM day_plans
         WHERE day_type='flat' AND NOT flat_paid AND flat_driver_id=%s
           AND to_char(day,'YYYY-MM')=%s""", (did, m)).fetchone()["s"])
    gross = int(agg["gross"])
    share = int(owed)
    must_pay = share + int(bonus) - int(bonus) // 2 + int(fines)
    prev = outstanding_prev_map(conn).get(int(did), {"total": 0, "months": []})
    owe = must_pay - int(paid)
    return {"month": m, "n": agg["n"], "km": int(agg["km"]), "gross": gross,
            "share": share, "fines": int(fines), "bonus": int(bonus),
            "bonus_own": int(bonus) - int(bonus) // 2, "paid": int(paid),
            "owe": owe, "owe_prev": int(prev["total"]),
            "owe_total": owe + int(prev["total"]), "prev_months": prev["months"]}


@app.get("/taixe", response_class=HTMLResponse)
def taixe_home(request: Request, ok: str = None, err: str = None, user=Depends(require_driver)):
    if not user["driver_id"]:
        raise HTTPException(403, "Tài khoản chưa gắn với tài xế nào")
    with db() as conn:
        d = conn.execute("SELECT * FROM drivers WHERE id=%s", (user["driver_id"],)).fetchone()
        vehicle, open_shift, last_shifts = _driver_ctx(conn, d["id"])
        bal = _month_balance(conn, d["id"])
        inc = _driver_income(conn, d["id"])
        ocr = conn.execute("""SELECT * FROM ocr_reads WHERE shift_id=%s ORDER BY id DESC LIMIT 1""",
                           (open_shift["id"],)).fetchone() if open_shift else None
        today_plan = conn.execute("""SELECT * FROM day_plans WHERE vehicle_id=%s AND day=CURRENT_DATE""",
                                  (vehicle["id"],)).fetchone() if vehicle else None
        has_photo = False
        has_bonus = False
        bonus_required = False
        if open_shift:
            _pr = conn.execute("SELECT app_photo, bonus_photo FROM revenues WHERE shift_id=%s",
                               (open_shift["id"],)).fetchone()
            has_photo = bool(_pr and _pr["app_photo"])
            has_bonus = bool(_pr and _pr["bonus_photo"])
            # ảnh thưởng bắt buộc với ca BẮT ĐẦU từ 02/12/2026 (giờ VN) trở đi
            bonus_required = conn.execute(
                "SELECT (started_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date >= DATE '2026-12-02' AS r"
                " FROM shifts WHERE id=%s", (open_shift["id"],)).fetchone()["r"]
        # PHẢI tính trong `with db()` — connection bị đóng ngay khi ra khỏi block
        _day_blocks = shift_day_blocks(conn, open_shift) if open_shift else []
    # nhắc tài xế đăng nhập lại trước khi phiên hết hạn
    _sess = read_session(request.cookies.get("sess")) or {}
    _sec = _sess.get("exp", 0) - time.time()
    _left = int(-(-_sec // 86400)) if _sec > 0 else 0

    return templates.TemplateResponse("taixe.html", {
        "request": request, "user": user, "d": d, "vehicle": vehicle,
        "open_shift": open_shift, "last_shifts": last_shifts, "bal": bal, "inc": inc,
        "ocr": ocr, "ok": ok, "err": err, "today_plan": today_plan,
        "has_photo": has_photo, "has_bonus": has_bonus, "bonus_required": bonus_required,
        "day_blocks": _day_blocks, "sess_days_left": _left})


@app.post("/taixe/start")
def taixe_start(odo_start: int = Form(...), mode: str = Form("app"),
                flat_fee: int = Form(0), user=Depends(require_driver)):
    """mode=app → chạy app chia 50/50; mode=flat → thuê khoán ngày (chủ xe thu tiền khoán ngay)."""
    mode = "flat" if mode == "flat" else "app"
    with db() as conn:
        exist = conn.execute("SELECT id FROM shifts WHERE driver_id=%s AND status='open'",
                             (user["driver_id"],)).fetchone()
        if exist:
            return RedirectResponse("/taixe?ok=" + urllib.parse.quote("Bạn đang có ca mở rồi ạ"), status_code=303)
        vid = conn.execute("SELECT id FROM vehicles WHERE status='active' ORDER BY id LIMIT 1").fetchone()["id"]
        if mode == "flat":
            # Tiền khoán do CHỦ XE đặt sẵn trong tab Lịch xe. Tài xế/khách không phải nhập.
            _pl = conn.execute("""SELECT flat_fee, flat_paid FROM day_plans
                                   WHERE vehicle_id=%s AND day=CURRENT_DATE""", (vid,)).fetchone()
            if _pl:
                flat_fee = int(_pl.get("flat_fee") or 0)
                conn.execute("""UPDATE day_plans SET flat_driver_id=COALESCE(flat_driver_id,%s),
                                  day_type='flat' WHERE vehicle_id=%s AND day=CURRENT_DATE""",
                             (user["driver_id"], vid))
            elif flat_fee > 0:      # chưa có lịch mà có truyền tiền → tạo lịch như trước
                conn.execute("""INSERT INTO day_plans(vehicle_id, day, day_type, flat_fee, flat_driver_id,
                                flat_paid, flat_paid_on, flat_paid_method, note)
                                VALUES(%s, CURRENT_DATE, 'flat', %s, %s, TRUE, CURRENT_DATE, 'cash',
                                       'Khai qua web tài xế')
                                ON CONFLICT (vehicle_id, day) DO UPDATE
                                SET day_type='flat', flat_fee=EXCLUDED.flat_fee,
                                    flat_driver_id=EXCLUDED.flat_driver_id""",
                             (vid, flat_fee, user["driver_id"]))
        row = conn.execute("""INSERT INTO shifts(vehicle_id,driver_id,started_at,odo_start,status,mode)
                        VALUES(%s,%s,NOW(),%s,'open',%s)
                        RETURNING id, to_char(started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','HH24:MI') AS hm""",
                     (vid, user["driver_id"], odo_start, mode)).fetchone()
        _drv = conn.execute("SELECT full_name, phone FROM drivers WHERE id=%s",
                            (user["driver_id"],)).fetchone()
        _veh = conn.execute("SELECT plate FROM vehicles WHERE id=%s", (vid,)).fetchone()
        base = "Đã vào ca thuê khoán ngày" if mode == "flat" else "Đã bắt đầu ca — chạy app chia 50/50"
        if mode == "flat":
            _mode_txt = (f"💵 Thuê khoán · tiền khoán <b>{int(flat_fee or 0):,}</b> đ"
                         if flat_fee else "💵 Thuê khoán · <i>chưa đặt tiền khoán cho hôm nay</i>")
        else:
            _mode_txt = "🚕 Chạy app · chia 50/50"
        _dname2 = (_drv["full_name"] if _drv else "") + (f" · {_drv['phone']}" if _drv and _drv.get("phone") else "")
        _plate2 = (_veh or {}).get("plate") or ""
        notify_owner(
            "🚗 <b>TÀI XẾ VÀO CA</b>\n"
            f"👤 <b>{_dname2}</b>\n"
            f"🕒 <b>{row['hm']}</b> (giờ Hà Nội)\n"
            f"🔢 ODO đầu: <b>{int(odo_start):,}</b> km\n"
            f"🚙 Xe {_plate2} · ca #{row['id']}\n"
            f"{_mode_txt}\n"
            "📱 Khai qua: đăng nhập web tài xế")
        msg = f"{base} · vào ca lúc {row['hm']} (giờ Hà Nội)"
        return RedirectResponse("/taixe?ok=" + urllib.parse.quote(msg), status_code=303)


@app.get("/taixe/close")
def taixe_close_get(user=Depends(require_driver)):
    """Mở bằng đường GET (bookmark / bấm lại link / back) → đừng trả 405 vô nghĩa."""
    return RedirectResponse("/taixe?err=" + urllib.parse.quote(
        "Không kết thúc ca bằng cách mở link trực tiếp. Thầy cuộn xuống mục ⏹ Kết thúc ca, "
        "nhập đủ số + ảnh rồi bấm nút Kết thúc ca ạ."), status_code=303)


@app.get("/taixe/start")
def taixe_start_get(user=Depends(require_driver)):
    return RedirectResponse("/taixe", status_code=303)


@app.post("/taixe/close")
async def taixe_close(request: Request, odo_end: str = Form(...), app_net_income: str = Form("0"), app_bonus: str = Form("0"),
                      outside_amount: str = Form("0"), note: Optional[str] = Form(None),
                      photo_income: Optional[UploadFile] = File(None),
                      photo_bonus: Optional[UploadFile] = File(None),
                      user=Depends(require_driver)):
    odo_end = _num(odo_end)
    app_net_income, app_bonus, outside_amount = _num(app_net_income), _num(app_bonus), _num(outside_amount)
    with db() as conn:
        shift = conn.execute("""SELECT * FROM shifts WHERE driver_id=%s AND status='open'
                                ORDER BY id DESC LIMIT 1""", (user["driver_id"],)).fetchone()
        if not shift:
            return RedirectResponse(
                "/taixe?err=" + urllib.parse.quote(_no_shift_message(conn, user["driver_id"])),
                status_code=303)
        # ảnh THU NHẬP theo TỪNG NGÀY (ca qua đêm: mỗi ngày 1 ảnh)
        _form = await request.form()
        _days = vn_days_of_shift(conn, shift["started_at"], None)
        _is_flat = (shift.get("mode") == "flat")
        _day_photos, _day_bonus, p1, p2 = {}, {}, None, None
        if _is_flat:
            # CA THUÊ KHOÁN: khách đã trả tiền khoán → không ảnh, không doanh thu.
            # Chỉ ghi km cuối ca + gắn tài xế thuê vào lịch ngày để theo dõi phạt nguội.
            _net_ca = _bonus_ca = _out_ca = 0
            _day_err = None
            for _d in _days:
                conn.execute("""UPDATE day_plans SET flat_driver_id = COALESCE(flat_driver_id, %s)
                                 WHERE vehicle_id=%s AND day=%s""",
                             (user["driver_id"], shift["vehicle_id"], _d))
        else:
            _day_photos = {}
            for _d in _days:
                _f = _form.get(f"photo_income_{_d}")
                if _f is not None and getattr(_f, "filename", ""):
                    _p = await save_upload(_f, f"income-{shift['id']}-{_d}")
                    if _p:
                        _day_photos[_d] = _p
            if photo_income and photo_income.filename and not _day_photos:
                _p = await save_upload(photo_income, f"income-{shift['id']}")
                if _p:
                    _day_photos[_days[-1]] = _p
            _day_bonus = {}
            for _d in _days:
                _f = _form.get(f"photo_bonus_{_d}")
                if _f is not None and getattr(_f, "filename", ""):
                    _p = await save_upload(_f, f"bonus-{shift['id']}-{_d}")
                    if _p:
                        _day_bonus[_d] = _p
            if photo_bonus and photo_bonus.filename and not _day_bonus:
                _p = await save_upload(photo_bonus, f"bonus-{shift['id']}")
                if _p:
                    _day_bonus[_days[-1]] = _p
            _ph = conn.execute("SELECT app_photo, bonus_photo FROM revenues WHERE shift_id=%s",
                              (shift["id"],)).fetchone()
            p1 = next(iter(_day_photos.values()), None) or (_ph or {}).get("app_photo")
            p2 = next(iter(_day_bonus.values()), None) or (_ph or {}).get("bonus_photo")
            # số km cuối ca phải lớn hơn km đầu ca (chống tài xế bấm luôn số mặc định)
            if shift["odo_start"] and odo_end <= shift["odo_start"]:
                return RedirectResponse("/taixe?err=" + urllib.parse.quote(
                    f"Số km cuối ca phải LỚN HƠN số km đầu ca ({shift['odo_start']:,} km) ạ. "
                    f"Thầy xem lại đồng hồ lúc kết thúc ca rồi nhập lại giúp em."), status_code=303)

            # ── tiền theo NGÀY (ca qua đêm tách 2 ngày, chống trùng tiền) ──
            _net_ca, _bonus_ca, _out_ca, _day_err = handle_day_parts(
                conn, shift, _form, user["driver_id"], _day_photos, _day_bonus)
            if _day_err:
                return RedirectResponse("/taixe?err=" + urllib.parse.quote(_day_err), status_code=303)
        if p1 or p2:
            conn.execute("""INSERT INTO revenues(shift_id, app_photo, bonus_photo, declared_by)
                            VALUES(%s,%s,%s,%s)
                            ON CONFLICT (shift_id) DO UPDATE
                            SET app_photo=COALESCE(EXCLUDED.app_photo, revenues.app_photo),
                                bonus_photo=COALESCE(EXCLUDED.bonus_photo, revenues.bonus_photo)""",
                         (shift["id"], p1, p2, user["driver_id"]))
        row = conn.execute("""UPDATE shifts SET ended_at=NOW(), odo_end=%s, note=COALESCE(%s,note),
                        status='closed' WHERE id=%s
                        RETURNING to_char(started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','HH24:MI') AS s,
                                  to_char(ended_at   AT TIME ZONE 'Asia/Ho_Chi_Minh','HH24:MI') AS e,
                                  GREATEST(1, round(EXTRACT(EPOCH FROM (ended_at-started_at))/60))::int AS mins""",
                     (odo_end, note, shift["id"])).fetchone()
        conn.execute("""INSERT INTO revenues(shift_id,app_net_income,app_bonus,outside_amount,declared_by)
                        VALUES(%s,%s,%s,%s,%s)
                        ON CONFLICT (shift_id) DO UPDATE SET app_net_income=EXCLUDED.app_net_income,
                        app_bonus=EXCLUDED.app_bonus, outside_amount=EXCLUDED.outside_amount""",
                     (shift["id"], _net_ca, _bonus_ca, _out_ca, user["driver_id"]))
        ocr = conn.execute("""SELECT * FROM ocr_reads WHERE shift_id=%s ORDER BY id DESC LIMIT 1""",
                           (shift["id"],)).fetchone()
        if ocr and ocr["net"]:
            mismatch = abs(app_net_income - int(ocr["net"])) > max(int(ocr["net"]) * 0.05, 5000)
            conn.execute("""UPDATE revenues SET app_ocr_net=%s, app_ocr_bonus=%s,
                            mismatch_flag=COALESCE(mismatch_flag,FALSE) OR %s WHERE shift_id=%s""",
                         (ocr["net"], ocr["bonus"], mismatch, shift["id"]))
        # OCR TỪNG ẢNH theo ngày, đối chiếu lũy kế ngày đó
        warn2, ocr_net3, why2 = verify_day_photos(conn, shift["id"])
        conn.execute("""UPDATE revenues SET mismatch_flag=COALESCE(mismatch_flag,FALSE) OR %s,
                        app_ocr_net=COALESCE(%s, app_ocr_net) WHERE shift_id=%s""",
                     (warn2, ocr_net3, shift["id"]))
    tail2 = f" ⚠️ Ảnh thu nhập: {why2} — chủ xe sẽ kiểm tra lại." if warn2 and why2 else ""
    try:
        with db() as _c:
            _drv = _c.execute("SELECT * FROM drivers WHERE id=%s", (user["driver_id"],)).fetchone()
            _pl = _c.execute("SELECT plate FROM vehicles WHERE id=%s", (shift["vehicle_id"],)).fetchone()
            _sh3 = _c.execute("SELECT * FROM shifts WHERE id=%s", (shift["id"],)).fetchone()
            _m = _report_close(_c, _sh3, _drv, (_pl or {}).get("plate") or "", row, warn2, why2)
        notify_owner(_m)
    except Exception as _e:
        print(f"[notify-close-taixe] ca {shift['id']} lỗi: {type(_e).__name__}: {_e}", flush=True)
    return RedirectResponse("/taixe?ok=" + urllib.parse.quote(
        f"Đã kết thúc ca {row['s']}–{row['e']} ({row['mins']} phút) · giờ Hà Nội" + tail2), status_code=303)


@app.post("/taixe/ocr-peek")
async def taixe_ocr_peek(kind: str = Form("income"), photo: UploadFile = File(...),
                         user=Depends(require_driver)):
    data = await photo.read()
    return _ocr_peek_json(data, kind if kind in ("income", "bonus") else "income")


@app.post("/taixe/ocr")
async def taixe_ocr(photo_income: UploadFile = File(...), photo_bonus: Optional[UploadFile] = File(None),
                    user=Depends(require_driver)):
    with db() as conn:
        shift = conn.execute("""SELECT * FROM shifts WHERE driver_id=%s AND status='open'
                                ORDER BY id DESC LIMIT 1""", (user["driver_id"],)).fetchone()
        if not shift:
            raise HTTPException(400, "Chưa bắt đầu ca")
        p1 = await save_upload(photo_income, f"income-{shift['id']}")
        p2 = await save_upload(photo_bonus, f"bonus-{shift['id']}") if photo_bonus and photo_bonus.filename else None
        sid, did = shift["id"], user["driver_id"]
    inc = read_income((UPLOAD_DIR / Path(p1).name).read_bytes()) if p1 else {}
    bon = read_bonus((UPLOAD_DIR / Path(p2).name).read_bytes()) if p2 else {}
    with db() as conn:
        # gắn ảnh vào ca để bước "Kết thúc ca" kiểm tra được đã có ảnh bắt buộc
        conn.execute("""INSERT INTO revenues(shift_id, app_photo, bonus_photo, declared_by)
                        VALUES(%s,%s,%s,%s)
                        ON CONFLICT (shift_id) DO UPDATE
                        SET app_photo=COALESCE(EXCLUDED.app_photo, revenues.app_photo),
                            bonus_photo=COALESCE(EXCLUDED.bonus_photo, revenues.bonus_photo)""",
                     (sid, p1, p2, did))
        conn.execute("""INSERT INTO ocr_reads(shift_id,driver_id,net,bonus,gross,online_hours,
                        accept_rate,raw_income,raw_bonus) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                     (sid, did, inc.get("net"), bon.get("bonus"), inc.get("gross"),
                      inc.get("online_hours"), inc.get("accept_rate"), inc.get("raw"), bon.get("raw")))
    return RedirectResponse("/taixe?ok=" + urllib.parse.quote("Đã đọc số từ ảnh"), status_code=303)




@app.get("/login", response_class=HTMLResponse)
@app.get("/dang-nhap", response_class=HTMLResponse)
def login_page(request: Request):
    user = current_user(request)
    if user and user["active"]:
        dest = {"owner": "/admin", "entry": "/nhap-lieu", "driver": "/taixe"}.get(user["role"], "/nhap-lieu")
        return RedirectResponse(dest, status_code=303)
    _err = request.query_params.get("err") or None
    return templates.TemplateResponse("login.html", {"request": request, "error": _err,
                                                     "username": "", "lock": 0})


@app.get("/admin/login")
def legacy_login_get():
    return RedirectResponse("/login", status_code=301)


DEFAULT_DRIVER_PW = "Abc123!@#"


@app.post("/login")
@app.post("/admin/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    ip = client_ip(request)
    username = username.strip()
    if username and all(ch.isdigit() or ch in " .-" for ch in username):
        username = "".join(ch for ch in username if ch.isdigit())
    with db() as conn:
        left = lock_minutes_left(conn, ip)
        if left:
            return templates.TemplateResponse("login.html", {
                "request": request, "username": username, "lock": left,
                "error": f"Sai quá {MAX_FAILS} lần. Thử lại sau {left} phút."}, status_code=429)

        user = conn.execute("SELECT * FROM users WHERE lower(username)=lower(%s)", (username,)).fetchone()
        ok = bool(user) and user["active"] and verify_password(password, user["pass_hash"])

        conn.execute("INSERT INTO login_attempts(ip, username, success) VALUES(%s,%s,%s)",
                     (ip, username, ok))
        if not ok:
            fails = conn.execute("""SELECT COUNT(*) AS c FROM login_attempts
                                    WHERE ip=%s AND NOT success AND at > now() - INTERVAL '15 minutes'""",
                                 (ip,)).fetchone()["c"]
            remain = max(MAX_FAILS - fails, 0)
            msg = "Sai tên đăng nhập hoặc mật khẩu."
            if remain:
                msg += f" Còn {remain} lần thử."
            else:
                msg += f" Đã khoá {LOCK_MINUTES} phút."
            return templates.TemplateResponse("login.html", {
                "request": request, "username": username, "lock": 0, "error": msg}, status_code=401)

        conn.execute("UPDATE users SET last_login_at=NOW() WHERE id=%s", (user["id"],))
        conn.execute("DELETE FROM login_attempts WHERE ip=%s AND NOT success", (ip,))

    dest = {"owner": "/admin", "entry": "/nhap-lieu", "driver": "/taixe"}.get(user["role"], "/nhap-lieu")
    resp = RedirectResponse(dest, status_code=303)
    resp.set_cookie("sess", make_session(user["id"]), httponly=True, secure=True,
                    samesite="lax", max_age=SESSION_DAYS * 86400, path="/")
    return resp


def check_income_photo(photo_path: Optional[str], declared_net, declared_bonus) -> tuple:
    """OCR ảnh thu nhập tài xế gửi và so với số đã khai.

    Trả (mismatch_flag: bool, ocr_net: int|None, reason: str)
      · OCR không đọc được số tiền  → flag=True, lý do "ảnh không đọc được"
      · Lệch > 5% (tối thiểu 5.000đ) → flag=True, lý do lệch
    """
    if not photo_path:
        return False, None, ""
    p = UPLOAD_DIR / Path(photo_path).name
    if not p.is_file():
        return False, None, ""
    try:
        data = p.read_bytes()
        inc = read_income(data)
        cands = read_money_candidates(data)
    except Exception as e:
        return True, None, f"không đọc được ảnh ({type(e).__name__})"
    try:
        declared = int(declared_net or 0)
    except Exception:
        declared = 0
    # đối chiếu với MỌI con số OCR thấy (nhiều cấu hình + cắt dải) — nếu số tài xế khai
    # xuất hiện trong ảnh thì coi như khớp, tránh cờ oan do OCR đọc nhầm 5↔9
    _net = inc.get("net")
    uniq = sorted({int(c) for c in cands if c} | ({int(_net)} if _net else set()))
    if declared:
        tol = max(int(declared * 0.02), 1000)
        near = [v for v in uniq if abs(v - declared) <= tol]
        if near:
            return False, near[0], ""
    net = inc.get("net")
    if not uniq and not net:
        # máy không đọc chắc → KHÔNG kết luận tài xế khai sai (chủ xe tự xem ảnh)
        return False, None, ""
    if declared and not uniq:
        # không đọc được số nào → không kết luận lệch, chỉ ghi chú
        return False, net, ""
    if declared and uniq:
        best = min(uniq, key=lambda v: abs(v - declared))
        return True, best, f"ảnh ghi {best:,} đ ≠ khai {declared:,} đ".replace(",", ".")
    return False, net, ""


def monthly_stats(conn, n: int = 12) -> list:
    """Thống kê doanh thu theo TỪNG THÁNG (tái dùng owner_month + compute_settlement
    để số liệu khớp trang chủ admin và bot Telegram).

    Trả list, mới nhất trước. Mỗi phần tử:
      month, label, n_shifts, km, app_gross, outside, flat_collected,
      owner_share, bonus_total, bonus_owner, owner_revenue, driver_total,
      fines_passthrough, drivers[]
    """
    rows = conn.execute("""
        SELECT to_char(d,'YYYY-MM') AS m
        FROM generate_series(
               date_trunc('month', LEAST(COALESCE((SELECT min(started_at) FROM shifts), now()), now())),
               date_trunc('month', now()), INTERVAL '1 month') d
        ORDER BY d DESC
    """).fetchall()
    months = [r["m"] for r in rows]
    if n and n > 0:
        months = months[:n]

    out = []
    for m in months:
        agg = conn.execute("""
            SELECT COUNT(*) AS n,
                   COALESCE(SUM(COALESCE(s.km_run,0)),0) AS km,
                   COALESCE(SUM(COALESCE(r.app_net_income,0)+COALESCE(r.app_bonus,0)
                                +COALESCE(r.app_weekly_support,0)),0) AS app_gross,
                   COALESCE(SUM(COALESCE(r.outside_amount,0)),0) AS outside
            FROM shifts s LEFT JOIN revenues r ON r.shift_id=s.id
            WHERE s.status='closed' AND to_char(s.started_at,'YYYY-MM')=%s""", (m,)).fetchone()
        own = owner_month(conn, m)
        settle = compute_settlement(conn, m)
        drivers = [{"id": x["id"], "full_name": x["full_name"], "shifts": x["shifts"],
                    "km": x["km"], "gross_shared": x["gross_shared"],
                    "driver_kept": x["driver_kept"], "driver_share": x["driver_share"],
                    "owner_share": x["owner_share"], "fines": x["fines"],
                    "paid": x["paid"], "receivable": x["receivable"],
                    "bonus_total": x["bonus_total"]} for x in settle]
        app_gross = int(agg["app_gross"])
        outside = int(agg["outside"])
        owner_share = int(own["owner_share"])
        out.append({
            "month": m,
            "label": f"Tháng {int(m[5:7]):02d}/{m[0:4]}",
            "n_shifts": int(agg["n"]), "km": int(agg["km"]),
            "app_gross": app_gross, "outside": outside,
            "flat_collected": int(own["flat_collected"]),
            "owner_share": owner_share,
            "bonus_total": int(own["bonus_total"]), "bonus_owner": int(own["bonus_owner"]),
            "owner_revenue": int(own["owner_revenue"]),
            "driver_total": max(app_gross + outside - owner_share, 0),
            "fines_passthrough": int(own["fines_passthrough"]),
            "drivers": drivers,
        })
    return out


def daily_stats(conn, month: str) -> dict:
    """Chi tiết theo TỪNG NGÀY trong 1 tháng (mỗi dòng = 1 ngày × 1 tài xế).

    Lấy từ revenue_days để ca chạy qua 00:00 được TÁCH ĐÚNG NGÀY (không dồn cả ca
    vào ngày bắt đầu, không cộng trùng số lũy kế). Phạt nguội tách riêng
    (thu hộ CSGT — không tính vào thu nhập của thầy).
    """
    parts = conn.execute("""
        SELECT rd.day, rd.driver_id, rd.net_part, rd.bonus_part, rd.outside_amount,
               s.id AS shift_id, s.vehicle_id, s.started_at, s.ended_at, s.km_run,
               (rd.day = (s.started_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date) AS is_start
        FROM revenue_days rd JOIN shifts s ON s.id = rd.shift_id
        WHERE s.status='closed' AND to_char(rd.day,'YYYY-MM')=%s
        ORDER BY rd.day, s.started_at""", (month,)).fetchall()

    # ca đã đóng nhưng chưa có dòng ngày (dữ liệu rất cũ) → tính theo ngày bắt đầu ca
    legacy = conn.execute("""
        SELECT s.*, r.app_net_income, r.app_bonus, r.app_weekly_support, r.outside_amount
        FROM shifts s LEFT JOIN revenues r ON r.shift_id=s.id
        WHERE s.status='closed' AND to_char(s.started_at,'YYYY-MM')=%s
          AND NOT EXISTS (SELECT 1 FROM revenue_days rd WHERE rd.shift_id=s.id)
        ORDER BY s.started_at""", (month,)).fetchall()

    agg, plans = {}, {}
    charged_flat_days = set()

    def _plan(vid, day):
        pk = (vid, day)
        if pk not in plans:
            plans[pk] = day_type_of(conn, vid, day)
        return plans[pk]

    def _bucket(day, driver_id):
        return agg.setdefault((day, driver_id), {
            "day": day, "driver_id": driver_id, "n": 0, "km": 0,
            "net": 0, "bonus": 0, "support": 0, "outside": 0,
            "owner": 0, "driver": 0, "flat": 0, "hours": 0.0,
            "start": None, "end": None})

    for r in parts:
        day, did = r["day"], r["driver_id"]
        plan = _plan(r["vehicle_id"], day)
        money_in = {"app_net_income": int(r["net_part"] or 0),
                    "app_bonus": int(r["bonus_part"] or 0),
                    "app_weekly_support": 0,
                    "outside_amount": int(r["outside_amount"] or 0)}
        mny = shift_money({}, money_in, plan)
        a = _bucket(day, did)
        a["n"] += 1
        a["net"] += money_in["app_net_income"]
        a["bonus"] += money_in["app_bonus"]
        a["outside"] += money_in["outside_amount"]
        a["owner"] += int(mny["owner_share"])
        a["driver"] += int(mny["driver_share"]) + int(mny["driver_kept"])
        if mny["mode"] == "flat" and plan.get("flat_driver_id") == did and mny.get("flat_paid", True):
            key = (r["vehicle_id"], day)
            if key not in charged_flat_days:
                a["flat"] += int(mny["flat_fee"])
                charged_flat_days.add(key)
        if r["is_start"]:
            a["km"] += int(r["km_run"] or 0)
            a["start"] = r["started_at"] if a["start"] is None else min(a["start"], r["started_at"])
            if r["ended_at"]:
                a["hours"] += (r["ended_at"] - r["started_at"]).total_seconds() / 3600
        if r["ended_at"]:
            a["end"] = r["ended_at"] if a["end"] is None else max(a["end"], r["ended_at"])

    for s in legacy:
        d = s["started_at"].date()
        plan = _plan(s["vehicle_id"], d)
        mny = shift_money(s, s, plan)
        a = _bucket(d, s["driver_id"])
        a["n"] += 1
        a["km"] += int(s.get("km_run") or 0)
        a["net"] += int(s.get("app_net_income") or 0)
        a["bonus"] += int(s.get("app_bonus") or 0)
        a["support"] += int(s.get("app_weekly_support") or 0)
        a["outside"] += int(s.get("outside_amount") or 0)
        a["owner"] += int(mny["owner_share"])
        a["driver"] += int(mny["driver_share"]) + int(mny["driver_kept"])
        if mny["mode"] == "flat" and plan.get("flat_driver_id") == s["driver_id"] and mny.get("flat_paid", True):
            key = (s["vehicle_id"], d)
            if key not in charged_flat_days:
                a["flat"] += int(mny["flat_fee"])
                charged_flat_days.add(key)
        a["start"] = s["started_at"] if a["start"] is None else min(a["start"], s["started_at"])
        if s["ended_at"]:
            a["end"] = s["ended_at"] if a["end"] is None else max(a["end"], s["ended_at"])
            a["hours"] += (s["ended_at"] - s["started_at"]).total_seconds() / 3600

    names = {r["id"]: r["full_name"] for r in
             conn.execute("SELECT id, full_name FROM drivers").fetchall()}
    fines = {}
    for f in conn.execute("""SELECT violated_at::date AS d, assigned_driver,
                                    COALESCE(SUM(amount),0) AS s
                             FROM fines
                             WHERE to_char(violated_at,'YYYY-MM')=%s AND assigned_driver IS NOT NULL
                             GROUP BY 1,2""", (month,)).fetchall():
        fines[(f["d"], f["assigned_driver"])] = int(f["s"])

    rows = []
    WD = ["Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "CN"]
    for key, a in agg.items():
        rows.append({**a, "driver_name": names.get(a["driver_id"], "—"),
                     "fines": fines.get(key, 0), "hours": round(a["hours"], 1),
                     "ddm": f"{a['day'].day:02d}/{a['day'].month:02d}",
                     "wd": WD[a["day"].weekday()]})
    rows.sort(key=lambda x: (x["day"], x["driver_name"]), reverse=True)

    keys = ("n", "km", "net", "bonus", "support", "outside", "owner", "driver", "flat", "fines")
    totals = {k: sum(r[k] for r in rows) for k in keys}
    totals["hours"] = round(sum(r["hours"] for r in rows), 1)
    return {"month": month, "rows": rows, "totals": totals}


def _q_add(url: str, **kw) -> str:
    """Thêm/đổi query param trên URL, giữ nguyên path + fragment."""
    p = urllib.parse.urlsplit(url)
    q = dict(urllib.parse.parse_qsl(p.query, keep_blank_values=True))
    for k, v in kw.items():
        if v is None:
            q.pop(k, None)
        else:
            q[k] = str(v)
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path,
                                    urllib.parse.urlencode(q), p.fragment))


def daily_edit_map(conn, month: str) -> dict:
    """Gom từng CA (revenue_days) theo (ngày, tài xế) để sửa ngay trên trang tháng."""
    rows = conn.execute("""
        SELECT rd.id AS rd_id, rd.shift_id, rd.day, rd.driver_id,
               rd.net_part, rd.bonus_part, rd.outside_amount,
               s.started_at, s.ended_at, s.mode, s.status, d.full_name
        FROM revenue_days rd
        JOIN shifts s ON s.id = rd.shift_id
        JOIN drivers d ON d.id = rd.driver_id
        WHERE to_char(rd.day,'YYYY-MM') = %s
        ORDER BY rd.day, s.started_at""", (month,)).fetchall()
    out = {}
    for r in rows:
        st = r["started_at"]
        out.setdefault((r["day"], r["driver_id"]), []).append({
            "rd_id": r["rd_id"], "shift_id": r["shift_id"],
            "full_name": r["full_name"],
            "net_part": int(r["net_part"] or 0),
            "bonus_part": int(r["bonus_part"] or 0),
            "outside_amount": int(r["outside_amount"] or 0),
            "shm": "→".join([st.strftime("%H:%M"),
                             r["ended_at"].strftime("%H:%M") if r["ended_at"] else "…"]),
            "status": r["status"], "mode": r["mode"],
        })
    return out


@app.get("/admin/thang", response_class=HTMLResponse)
@app.get("/admin/thang/{m}", response_class=HTMLResponse)
def admin_months(request: Request, n: int = 12, m: str = "", user=Depends(require_admin)):
    """Thống kê doanh thu từng tháng + chi tiết từng ngày (n = 6|12|24|0; m = YYYY-MM)."""
    # URL gọn: /admin/thang/2026-12 (bỏ ?n=12&m=2026-12)
    if request.path_params.get("m"):
        if not re.fullmatch(r"\d{4}-\d{2}", m or ""):
            return RedirectResponse("/admin/thang", status_code=303)
    elif m:
        if not re.fullmatch(r"\d{4}-\d{2}", m):
            return RedirectResponse("/admin/thang", status_code=303)
        return RedirectResponse(f"/admin/thang/{m}" + (f"?n={n}" if n != 12 else ""),
                                status_code=303)
    n = n if n in (6, 12, 24, 0) else 12
    with db() as conn:
        stats = monthly_stats(conn, n)
        month = m if re.fullmatch(r"\d{4}-\d{2}", m or "") else date.today().strftime("%Y-%m")
        daily = daily_stats(conn, month)
        emap = daily_edit_map(conn, month)
        for _r in daily["rows"]:
            _r["edit_shifts"] = emap.get((_r["day"], _r["driver_id"]), [])
        vehicle = conn.execute("SELECT * FROM vehicles WHERE status='active' ORDER BY id LIMIT 1").fetchone()
        months_dd = [x["month"] for x in stats]
    if month not in months_dd:
        months_dd = [month] + months_dd
    y, mo = int(month[:4]), int(month[5:7])
    prev_m = f"{y - 1}-12" if mo == 1 else f"{y}-{mo - 1:02d}"
    next_m = f"{y + 1}-01" if mo == 12 else f"{y}-{mo + 1:02d}"
    totals = {k: sum(x[k] for x in stats) for k in
              ("n_shifts", "km", "app_gross", "outside", "flat_collected", "owner_share",
               "bonus_total", "bonus_owner", "owner_revenue", "driver_total", "fines_passthrough")}
    return templates.TemplateResponse("thang.html", {
        "request": request, "user": user, "stats": stats, "totals": totals,
        "n": n, "vehicle": vehicle, "today": date.today().isoformat(),
        "daily": daily, "month": month, "prev_m": prev_m, "next_m": next_m,
        "months_dd": months_dd})


PHOTO_KINDS = (("start_photo", "Vào ca", "#0a8f5b"),
               ("end_photo", "Kết thúc ca", "#1f6feb"),
               ("app_photo", "Thu nhập app", "#b26a00"),
               ("bonus_photo", "Thưởng", "#8a3fb0"))


def photos_month(conn, month: str) -> dict:
    """Gom ảnh vận doanh (ảnh vào ca / kết thúc / thu nhập / thưởng) theo TỪNG NGÀY."""
    rows = conn.execute("""
        SELECT s.id, s.started_at, d.full_name,
               s.start_photo, s.end_photo, r.app_photo, r.bonus_photo,
               COALESCE(r.mismatch_flag,FALSE) AS mismatch, r.app_ocr_net, r.app_net_income
        FROM shifts s
        JOIN drivers d ON d.id = s.driver_id
        LEFT JOIN revenues r ON r.shift_id = s.id
        WHERE to_char(s.started_at,'YYYY-MM') = %s
        ORDER BY s.started_at DESC""", (month,)).fetchall()

    per_shift = {}
    for x in conn.execute("""
            SELECT rd.shift_id, rd.day, rd.app_photo, rd.bonus_photo, rd.mismatch
            FROM revenue_days rd JOIN shifts s ON s.id = rd.shift_id
            WHERE to_char(rd.day,'YYYY-MM') = %s
            ORDER BY rd.shift_id, rd.day""", (month,)).fetchall():
        per_shift.setdefault(x["shift_id"], []).append(x)

    WD = ["Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "CN"]
    days, total, missing, flagged = {}, 0, [], []
    for r in rows:
        d = r["started_at"].date()
        key = d
        bucket = days.setdefault(key, {"day": d, "ddm": f"{d.day:02d}/{d.month:02d}",
                                       "wd": WD[d.weekday()], "photos": []})
        if r["mismatch"]:
            flagged.append({"shift_id": r["id"], "driver": r["full_name"],
                            "ddm": f"{d.day:02d}/{d.month:02d}", "wd": WD[d.weekday()],
                            "hm": r["started_at"].strftime("%H:%M"),
                            "declared": int(r["app_net_income"] or 0),
                            "ocr": int(r["app_ocr_net"]) if r["app_ocr_net"] is not None else None,
                            "fname": Path(r["app_photo"]).name if r["app_photo"] else None})
        got = 0
        for fld, label, color in PHOTO_KINDS[:2]:      # ảnh vào ca / kết thúc ca
            val = r[fld]
            if not val:
                continue
            fname = Path(val).name
            if not (UPLOAD_DIR / fname).is_file():
                continue
            got += 1
            total += 1
            bucket["photos"].append({
                "fname": fname, "label": label, "color": color,
                "driver": r["full_name"], "shift_id": r["id"],
                "hm": r["started_at"].strftime("%H:%M")})
        # ảnh thu nhập / thưởng: xếp vào ĐÚNG NGÀY phát sinh (ca qua đêm có ảnh mỗi ngày)
        _rd = per_shift.get(r["id"]) or []
        if _rd:
            for x in _rd:
                d2 = x["day"]
                b2 = days.setdefault(d2, {"day": d2, "ddm": f"{d2.day:02d}/{d2.month:02d}",
                                          "wd": WD[d2.weekday()], "photos": []})
                for fld, lab, color, val in (("app_photo", "Thu nhập", "#b26a00", x["app_photo"]),
                                             ("bonus_photo", "Thưởng", "#8a3fb0", x["bonus_photo"])):
                    if not val:
                        continue
                    fname = Path(val).name
                    if not (UPLOAD_DIR / fname).is_file():
                        continue
                    got += 1
                    total += 1
                    b2["photos"].append({"fname": fname, "label": f"{lab} {b2['ddm']}", "color": color,
                                         "driver": r["full_name"], "shift_id": r["id"],
                                         "hm": r["started_at"].strftime("%H:%M")})
        else:
            for fld, label, color in PHOTO_KINDS[2:]:   # dữ liệu cũ: 1 ảnh mỗi loại
                val = r[fld]
                if not val:
                    continue
                fname = Path(val).name
                if not (UPLOAD_DIR / fname).is_file():
                    continue
                got += 1
                total += 1
                bucket["photos"].append({
                    "fname": fname, "label": label, "color": color,
                    "driver": r["full_name"], "shift_id": r["id"],
                    "hm": r["started_at"].strftime("%H:%M")})
        if got == 0:
            missing.append({"ddm": f"{d.day:02d}/{d.month:02d}", "wd": WD[d.weekday()],
                            "driver": r["full_name"], "shift_id": r["id"],
                            "hm": r["started_at"].strftime("%H:%M")})
    ordered = [days[k] for k in sorted(days.keys(), reverse=True) if days[k]["photos"]]
    return {"days": ordered, "total": total, "missing": missing, "n_shifts": len(rows),
            "flagged": flagged}


def shifts_photos(conn, month: str) -> dict:
    """Ảnh vận doanh gom theo TỪNG CA — để chủ xe đối soát ảnh ↔ số tiền của ca đó."""
    rows = conn.execute("""
        SELECT s.*, d.full_name,
               r.app_net_income, r.app_bonus, r.app_weekly_support, r.outside_amount,
               r.app_photo, r.bonus_photo, COALESCE(r.mismatch_flag,FALSE) AS mismatch, r.app_ocr_net
        FROM shifts s
        JOIN drivers d ON d.id = s.driver_id
        LEFT JOIN revenues r ON r.shift_id = s.id
        WHERE to_char(s.started_at,'YYYY-MM') = %s
        ORDER BY s.started_at DESC""", (month,)).fetchall()
    per_shift = {}
    for x in conn.execute("""
            SELECT rd.shift_id, rd.day, rd.app_photo, rd.bonus_photo, rd.mismatch,
                   rd.net_cum, rd.bonus_cum, rd.ocr_net, rd.ocr_bonus
            FROM revenue_days rd JOIN shifts s ON s.id = rd.shift_id
            WHERE to_char(rd.day,'YYYY-MM') = %s
            ORDER BY rd.shift_id, rd.day""", (month,)).fetchall():
        per_shift.setdefault(x["shift_id"], []).append(x)

    WD = ["Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "CN"]
    cards, total, n_missing, n_flag = [], 0, 0, 0
    for r in rows:
        st = r["started_at"]
        d = st.date()
        plan = conn.execute("SELECT * FROM day_plans WHERE vehicle_id=%s AND day=%s",
                            (r["vehicle_id"], d)).fetchone() or {}
        money = shift_money(r, r, plan)
        km = (r["odo_end"] - r["odo_start"]) if (r["odo_end"] is not None
                                                and r["odo_start"] is not None) else int(r["km_run"] or 0)
        hours = round(((r["ended_at"] - st).total_seconds() / 3600), 1) if r["ended_at"] else 0
        slots, got = [], 0

        def _add_slot(fld, label, color, val):
            nonlocal got, total
            fname = Path(val).name if val else None
            exists = bool(fname and (UPLOAD_DIR / fname).is_file())
            if exists:
                got += 1
                total += 1
            slots.append({"fld": fld, "label": label, "color": color,
                          "fname": fname if exists else None})

        # ảnh vào ca / kết thúc ca: chỉ hiện khi có (tài xế không bắt buộc gửi 2 ảnh này)
        if r.get("start_photo"):
            _add_slot("start_photo", "Vào ca", "#0a8f5b", r.get("start_photo"))
        if r.get("end_photo"):
            _add_slot("end_photo", "Kết thúc ca", "#1f6feb", r.get("end_photo"))
        _rd = per_shift.get(r["id"]) or []
        if _rd:
            for x in _rd:
                dd = f"{x['day'].day:02d}/{x['day'].month:02d}"
                _add_slot("app_photo", f"Thu nhập {dd}", "#b26a00", x["app_photo"])
                _add_slot("bonus_photo", f"Thưởng {dd}", "#8a3fb0", x["bonus_photo"])
        else:
            _add_slot("app_photo", "Thu nhập app", "#b26a00", r.get("app_photo"))
            _add_slot("bonus_photo", "Thưởng", "#8a3fb0", r.get("bonus_photo"))
        if got == 0:
            n_missing += 1
        if r["mismatch"]:
            n_flag += 1
        cards.append({
            "shift_id": r["id"], "driver": r["full_name"],
            "days": [{"day": x["day"], "ddm": f"{x['day'].day:02d}/{x['day'].month:02d}",
                      "net_cum": int(x.get("net_cum") or 0),
                      "ocr_net": (int(x["ocr_net"]) if x.get("ocr_net") is not None else None),
                      "bonus_cum": int(x.get("bonus_cum") or 0),
                      "ocr_bonus": (int(x["ocr_bonus"]) if x.get("ocr_bonus") is not None else None),
                      "mismatch": bool(x.get("mismatch"))}
                     for x in (per_shift.get(r["id"]) or [])],
            "ddm": f"{d.day:02d}/{d.month:02d}", "wd": WD[d.weekday()],
            "start_hm": st.strftime("%H:%M"),
            "end_hm": (r["ended_at"].strftime("%H:%M") if r["ended_at"] else "—"),
            "status": r["status"], "km": int(km), "hours": hours, "slots": slots,
            "n_photos": got, "n_slots": len(slots), "mismatch": bool(r["mismatch"]),
            "net": int(r["app_net_income"] or 0), "bonus": int(r["app_bonus"] or 0),
            "support": int(r["app_weekly_support"] or 0), "outside": int(r["outside_amount"] or 0),
            "owner": money.get("owner_share", 0), "driver_share": money.get("driver_share", 0),
            "mode": money.get("mode", "share50"), "flat_fee": money.get("flat_fee", 0),
            "ocr_net": int(r["app_ocr_net"]) if r["app_ocr_net"] is not None else None,
        })
    return {"shifts": cards, "total": total, "n_shifts": len(rows),
            "n_missing": n_missing, "n_flag": n_flag}


@app.get("/admin/anh-file/{name}")
def admin_photo_file(name: str, user=Depends(require_admin)):
    """Ảnh chỉ cho chủ xe xem (không mở công khai thư mục uploads)."""
    from fastapi.responses import FileResponse
    safe = Path(str(name)).name
    fp = UPLOAD_DIR / safe
    if not safe or not fp.is_file():
        raise HTTPException(status_code=404, detail="Không có ảnh này")
    return FileResponse(fp, headers={"Cache-Control": "private, max-age=600"})


@app.get("/admin/shift/{sid}/days")
def admin_shift_days(sid: int, day: str = "", user=Depends(require_admin)):
    """Chi tiết từng ngày của 1 ca (số tài xế khai, số máy đọc, ảnh) cho tab Hôm nay."""
    with db() as conn:
        s = conn.execute("""SELECT s.id, s.driver_id, s.started_at, s.ended_at, s.status, s.mode,
                                   s.odo_start, s.odo_end, s.km_run, d.full_name
                            FROM shifts s JOIN drivers d ON d.id = s.driver_id
                            WHERE s.id = %s""", (sid,)).fetchone()
        if not s:
            raise HTTPException(status_code=404, detail="Không có ca này")
        rows = conn.execute("""SELECT rd.day, rd.net_cum, rd.bonus_cum, rd.outside_amount, rd.net_part, rd.bonus_part,
                                      rd.app_photo, rd.bonus_photo, rd.ocr_net, rd.ocr_bonus, rd.mismatch,
                                      rd.created_at, rd.billing_mode,
                                      COALESCE(dp.day_type, 'share50') AS day_type,
                                      COALESCE(dp.flat_fee, 0) AS flat_fee
                               FROM revenue_days rd
                               JOIN shifts sh ON sh.id = rd.shift_id
                               LEFT JOIN day_plans dp ON dp.vehicle_id = sh.vehicle_id AND dp.day = rd.day
                               WHERE rd.shift_id = %s ORDER BY rd.day""", (sid,)).fetchall()
        # các ca KHÁC của cùng tài xế trong cùng ngày (để thấy tiền không bị trùng)
        others = {}
        for o in conn.execute("""SELECT rd.day, rd.shift_id,
                                        (rd.net_part + rd.bonus_part + rd.outside_amount) AS tong
                                 FROM revenue_days rd
                                 WHERE rd.driver_id = %s AND rd.shift_id <> %s
                                   AND rd.day IN (SELECT day FROM revenue_days WHERE shift_id = %s)
                                 ORDER BY rd.day, rd.shift_id""", (s["driver_id"], sid, sid)).fetchall():
            others.setdefault(o["day"], []).append({"shift_id": o["shift_id"], "total": int(o["tong"] or 0)})

    WD = ["Thứ 2", "Thứ 3", "Thứ 4", "Thứ 5", "Thứ 6", "Thứ 7", "CN"]
    closed = (s["status"] == "closed")

    # phát hiện 2 NGÀY dùng CHUNG 1 ảnh (nội dung giống hệt) → cảnh báo để thầy xem
    import hashlib
    _hash, _dup = {}, {}
    for r in rows:
        for kind in ("app_photo", "bonus_photo"):
            nm = Path(r[kind]).name if r[kind] else None
            if not nm:
                continue
            fp = UPLOAD_DIR / nm
            try:
                h = hashlib.md5(fp.read_bytes()).hexdigest()
            except Exception:
                continue
            _hash[(r["day"], kind)] = h
            _dup.setdefault(h, []).append((r["day"], kind))
    dup_of = {}
    for h, lst in _dup.items():
        if len({d for d, _ in lst}) > 1:                      # cùng ảnh ở ≥ 2 ngày
            for d, kind in lst:
                dup_of[(d, kind)] = [x for x in lst if x[0] != d]

    days = []
    for r in rows:
        d = r["day"]
        days.append({
            "day": d.isoformat(),
            "ddm": d.strftime("%d/%m"),
            "dow": WD[d.weekday()],
            "net_cum": int(r["net_cum"] or 0), "bonus_cum": int(r["bonus_cum"] or 0),
            "outside": int(r["outside_amount"] or 0),
            "net_part": int(r["net_part"] or 0), "bonus_part": int(r["bonus_part"] or 0),
            "ocr_net": (int(r["ocr_net"]) if r["ocr_net"] is not None else None),
            "ocr_bonus": (int(r["ocr_bonus"]) if r["ocr_bonus"] is not None else None),
            "mismatch": bool(r["mismatch"]),
            "captured_at": (r["created_at"].astimezone(tz_vn).strftime("%H:%M %d/%m") if r["created_at"] else None),
            "income_url": (f"/admin/anh-file/{Path(r['app_photo']).name}" if r["app_photo"] else None),
            "bonus_url": (f"/admin/anh-file/{Path(r['bonus_photo']).name}" if r["bonus_photo"] else None),
            "state": ("final" if closed else "provisional"),
            "day_type": r["day_type"],
            "flat_fee": int(r["flat_fee"] or 0),
            "owner_part": ((int(r["net_part"] or 0) + int(r["bonus_part"] or 0) + int(r["outside_amount"] or 0)) // 2
                           + (int(r["flat_fee"] or 0) if r["day_type"] == "flat" else 0)),
            "driver_part": ((int(r["net_part"] or 0) + int(r["bonus_part"] or 0) + int(r["outside_amount"] or 0))
                            - (int(r["net_part"] or 0) + int(r["bonus_part"] or 0) + int(r["outside_amount"] or 0)) // 2),
            "dup_income": bool(dup_of.get((d, "app_photo"))),
            "dup_bonus": bool(dup_of.get((d, "bonus_photo"))),
            "file_time": (datetime.fromtimestamp((UPLOAD_DIR / Path(r["app_photo"]).name).stat().st_mtime, tz_vn).strftime("%H:%M %d/%m")
                          if r["app_photo"] and (UPLOAD_DIR / Path(r["app_photo"]).name).is_file() else None),
            "others": others.get(d, []),
            "day_total": int(r["net_part"] or 0) + int(r["bonus_part"] or 0) + int(r["outside_amount"] or 0)
                         + sum(o["total"] for o in others.get(d, [])),
        })
    n_all = len(days)
    if day:
        days = [x for x in days if x["day"] == day] or days[:1]

    return {
        "shift_id": s["id"], "driver": s["full_name"], "status": s["status"], "n_all": n_all,
        "mode": s["mode"], "day_type": ("flat" if s["mode"] == "flat" else "share50"),
        "started": s["started_at"].astimezone(tz_vn).strftime("%d/%m %H:%M"),
        "ended": (s["ended_at"].astimezone(tz_vn).strftime("%H:%M %d/%m") if s["ended_at"] else None),
        "odo_start": s["odo_start"], "odo_end": s["odo_end"], "km": s["km_run"],
        "n_days": len(days), "days": days,
    }


@app.get("/admin/anh", response_class=HTMLResponse)
@app.get("/admin/anh/{m}", response_class=HTMLResponse)
def admin_photos(request: Request, m: str = "", shift_id: int = 0, user=Depends(require_admin)):
    """Ảnh vận doanh theo TỪNG CA (m = YYYY-MM, mặc định tháng hiện tại)."""
    if request.path_params.get("m"):
        if not re.fullmatch(r"\d{4}-\d{2}", m or ""):
            return RedirectResponse("/admin/anh", status_code=303)
    elif m:
        if not re.fullmatch(r"\d{4}-\d{2}", m):
            return RedirectResponse("/admin/anh", status_code=303)
        return RedirectResponse(f"/admin/anh/{m}" + (f"?shift_id={shift_id}" if shift_id else ""),
                                status_code=303)
    with db() as conn:
        # có shift_id (bấm từ trang chủ) → mở đúng tháng của ca đó
        _mm = m if re.fullmatch(r"\d{4}-\d{2}", m or "") else ""
        if not _mm and shift_id:
            _r = conn.execute("""SELECT to_char(started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','YYYY-MM') AS m
                                  FROM shifts WHERE id=%s""", (shift_id,)).fetchone()
            _mm = (_r or {}).get("m") or ""
        month = _mm or _month_arg("")
        data = shifts_photos(conn, month)
        months_dd = [r["m"] for r in conn.execute("""
            SELECT DISTINCT to_char(started_at,'YYYY-MM') AS m FROM shifts
            ORDER BY m DESC LIMIT 24""").fetchall()]
    if month not in months_dd:
        months_dd = [month] + months_dd
    y, mo = int(month[:4]), int(month[5:7])
    prev_m = f"{y - 1}-12" if mo == 1 else f"{y}-{mo - 1:02d}"
    next_m = f"{y + 1}-01" if mo == 12 else f"{y}-{mo + 1:02d}"
    return templates.TemplateResponse("anh.html", {
        "request": request, "user": user, "data": data, "month": month,
        "months_dd": months_dd, "prev_m": prev_m, "next_m": next_m,
        "focus_shift": shift_id, "today": date.today().isoformat()})


@app.post("/admin/anh/upload")
async def admin_photo_upload(shift_id: int = Form(...), loai: str = Form("income"),
                             photo: UploadFile = File(...), user=Depends(require_admin)):
    """Chủ xe đính kèm ảnh hộ tài xế (khi tài xế không tải được ảnh)."""
    loai = loai if loai in ("income", "bonus", "start", "end") else "income"
    with db() as conn:
        sh = conn.execute("""SELECT id, to_char(started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','YYYY-MM') AS m
                              FROM shifts WHERE id=%s""", (shift_id,)).fetchone()
        if not sh:
            return RedirectResponse("/admin/anh?err=" + urllib.parse.quote("Không tìm thấy ca"),
                                    status_code=303)
    _back = f"/admin/anh/{sh['m']}" if sh["m"] else "/admin/anh"
    prefix = f"{loai}-{shift_id}"
    path = await save_upload(photo, prefix)
    if not path:
        return RedirectResponse(_back + "?err=" + urllib.parse.quote("Chưa chọn ảnh"),
                                status_code=303)
    with db() as conn:
        if loai in ("start", "end"):
            conn.execute(f"UPDATE shifts SET {loai}_photo=%s WHERE id=%s", (path, shift_id))
        else:
            col = "bonus_photo" if loai == "bonus" else "app_photo"
            conn.execute(f"""INSERT INTO revenues(shift_id, {col}, declared_by) VALUES(%s,%s,%s)
                             ON CONFLICT (shift_id) DO UPDATE SET {col}=EXCLUDED.{col}""",
                         (shift_id, path, user["id"]))
        row = conn.execute("""SELECT to_char(started_at AT TIME ZONE 'Asia/Ho_Chi_Minh',
                                             'DD/MM HH24:MI') AS hm FROM shifts WHERE id=%s""",
                           (shift_id,)).fetchone()
    return RedirectResponse(_back + "?ok=" + urllib.parse.quote(
        f"Đã đính kèm ảnh cho ca #{shift_id} ({row['hm']})"), status_code=303)


@app.get("/admin/anh-file/{name}")
def admin_photo_file(name: str, user=Depends(require_admin)):
    """Xem ảnh trực tiếp (chỉ admin) — không ép tải về như /uploads."""
    from fastapi.responses import FileResponse
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(404, "Not found")
    p = UPLOAD_DIR / name
    if not p.is_file() or p.suffix.lower() not in ALLOWED_IMG_EXT:
        raise HTTPException(404, "Not found")
    return FileResponse(p, headers={
        "Content-Disposition": "inline",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=600",
    })


# ==================== SỬA DỮ LIỆU (chỉ chủ xe) ====================

def _month_arg(m):
    """Chuẩn hoá tham số tháng YYYY-MM; thiếu/sai thì lấy tháng hiện tại (giờ VN)."""
    if m and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", str(m)):
        return str(m)
    from zoneinfo import ZoneInfo as _ZI
    return datetime.now(_ZI("Asia/Ho_Chi_Minh")).strftime("%Y-%m")


def editable_shifts(conn, month: str):
    """Danh sách ca trong tháng để chọn sửa (kèm tổng tiền đang lưu)."""
    return conn.execute("""
        SELECT s.id, s.mode, s.status,
               to_char(s.started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','DD/MM HH24:MI') AS s_ddm,
               to_char(COALESCE(s.ended_at, s.started_at) AT TIME ZONE 'Asia/Ho_Chi_Minh','DD/MM HH24:MI') AS e_ddm,
               s.odo_start, s.odo_end, COALESCE(s.km_run,0) AS km, s.note,
               d.full_name,
               COALESCE((SELECT SUM(net_part) FROM revenue_days WHERE shift_id=s.id),0) AS net,
               COALESCE((SELECT SUM(bonus_part) FROM revenue_days WHERE shift_id=s.id),0) AS bonus,
               COALESCE((SELECT SUM(outside_amount) FROM revenue_days WHERE shift_id=s.id),0) AS outside,
               COALESCE((SELECT app_weekly_support FROM revenues WHERE shift_id=s.id),0) AS support,
               (SELECT count(*) FROM revenue_days WHERE shift_id=s.id) AS n_days,
               COALESCE((SELECT mismatch_flag FROM revenues WHERE shift_id=s.id), false) AS mismatch
        FROM shifts s JOIN drivers d ON d.id = s.driver_id
        WHERE to_char(s.started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','YYYY-MM') = %s
        ORDER BY s.started_at DESC
    """, (month,)).fetchall()


def shift_edit_detail(conn, sid: int):
    sh = conn.execute("""
        SELECT s.id, s.vehicle_id, s.driver_id, s.status, s.mode, s.note,
               s.odo_start, s.odo_end, COALESCE(s.km_run,0) AS km,
               d.full_name, COALESCE(d.phone,'') AS phone,
               to_char(s.started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','YYYY-MM-DD"T"HH24:MI') AS s_local,
               to_char(s.ended_at AT TIME ZONE 'Asia/Ho_Chi_Minh','YYYY-MM-DD"T"HH24:MI') AS e_local,
               COALESCE((SELECT app_weekly_support FROM revenues WHERE shift_id=s.id),0) AS support,
               COALESCE((SELECT verified FROM revenues WHERE shift_id=s.id), false) AS verified
        FROM shifts s JOIN drivers d ON d.id = s.driver_id
        WHERE s.id = %s
    """, (sid,)).fetchone()
    if not sh:
        return None, []
    days = conn.execute("""
        SELECT id, day, to_char(day,'DD/MM/YYYY') AS ddm, net_cum, net_part,
               bonus_cum, bonus_part, outside_amount, version
        FROM revenue_days WHERE shift_id = %s ORDER BY day
    """, (sid,)).fetchall()
    return sh, days


def _alloc_bonus(total: int, nets: list) -> list:
    """Chia `total` cho các ca theo tỷ lệ doanh thu ròng; lệch làm tròn dồn vào ca lớn nhất."""
    n = len(nets)
    if not n:
        return []
    total = max(0, int(total or 0))
    s = sum(max(0, int(x or 0)) for x in nets)
    if s <= 0:
        arr = [total // n] * n
    else:
        arr = [round(total * max(0, int(x or 0)) / s) for x in nets]
    diff = total - sum(arr)
    if diff:
        arr[max(range(n), key=lambda i: nets[i])] += diff
    return arr


@app.get("/admin/thuong", response_class=HTMLResponse)
@app.get("/admin/thuong/{m}", response_class=HTMLResponse)
def admin_bonus_page(request: Request, m: Optional[str] = None,
                     ok: Optional[str] = None, err: Optional[str] = None,
                     admin=Depends(require_admin)):
    """Nhập THƯỞNG theo NGÀY cho TỪNG tài xế (1 ngày có thể có 2 tài xế chạy)."""
    if request.path_params.get("m"):
        if not re.fullmatch(r"\d{4}-\d{2}", m or ""):
            return RedirectResponse("/admin/thuong", status_code=303)
    elif m:
        if not re.fullmatch(r"\d{4}-\d{2}", m):
            return RedirectResponse("/admin/thuong", status_code=303)
        return RedirectResponse(f"/admin/thuong/{m}", status_code=303)
    month = _month_arg(m)
    with db() as conn:
        rows = conn.execute("""
            SELECT rd.day, rd.driver_id, d.full_name,
                   SUM(rd.net_part) AS net,
                   SUM(rd.bonus_part) AS bonus,
                   COUNT(DISTINCT rd.shift_id) AS n_shift,
                   MIN(rd.bonus_cum) AS bonus_cum,
                   COALESCE(BOOL_AND(COALESCE(rv.bonus_is_estimate, TRUE)), TRUE) AS is_est
              FROM revenue_days rd
              JOIN drivers d ON d.id = rd.driver_id
              LEFT JOIN revenues rv ON rv.shift_id = rd.shift_id
             WHERE to_char(rd.day,'YYYY-MM') = %s
             GROUP BY rd.day, rd.driver_id, d.full_name
             ORDER BY rd.day DESC, d.full_name""", (month,)).fetchall()
    rows = [dict(r, key=f"b_{r['driver_id']}_{r['day']}") for r in rows]
    return templates.TemplateResponse("thuong.html", {
        "request": request, "rows": rows, "month": month, "ok": ok, "err": err})


@app.post("/admin/thuong")
async def admin_bonus_save(request: Request, admin=Depends(require_admin)):
    form = await request.form()
    month = (form.get("m") or "").strip()
    back = f"/admin/thuong/{month}"
    changed = 0
    with db() as conn:
        targets = []
        for k, v in form.items():
            if not k.startswith("b_"):
                continue
            try:
                _, did_s, day = k.split("_", 2)
                did, day = int(did_s), str(day)
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                    continue
            except Exception:
                continue
            targets.append((did, day, _num(v, 0)))
        for did, day, total in targets:
            rows = conn.execute("""SELECT id, shift_id, net_part, bonus_part, bonus_cum
                                     FROM revenue_days WHERE driver_id=%s AND day=%s
                                     ORDER BY id""", (did, day)).fetchall()
            if not rows:
                continue
            already = (sum(int(r["bonus_part"] or 0) for r in rows)
                       == total and all(int(r["bonus_cum"] or 0) == total for r in rows))
            if already:
                continue
            alloc = _alloc_bonus(total, [int(r["net_part"] or 0) for r in rows])
            for r, part in zip(rows, alloc):
                before = {"bonus_cum": int(r["bonus_cum"] or 0), "bonus_part": int(r["bonus_part"] or 0)}
                after = {"bonus_cum": total, "bonus_part": int(part)}
                if before == after:
                    continue
                conn.execute("""UPDATE revenue_days SET bonus_cum=%s, bonus_part=%s,
                                version=version+1 WHERE id=%s""",
                             (total, int(part), r["id"]))
                conn.execute("""INSERT INTO revenue_day_revisions
                                (revenue_day_id, shift_id, day, version, before_data, after_data,
                                 actor_type, actor_id, reason)
                                SELECT id, shift_id, day, version, %s::jsonb, %s::jsonb, 'owner', %s, %s
                                  FROM revenue_days WHERE id=%s""",
                             (jsonlib.dumps(before), jsonlib.dumps(after), admin.get("id"),
                              f"Chu xe nhap THUONG that ngay {day} = {total:,}d".replace(",", "."),
                              r["id"]))
                changed += 1
            for sid in {r["shift_id"] for r in rows}:
                conn.execute("""UPDATE revenues SET
                                  app_bonus = COALESCE((SELECT SUM(bonus_part) FROM revenue_days
                                                         WHERE shift_id=%s), 0),
                                  bonus_is_estimate = FALSE,
                                  verified = TRUE
                                WHERE shift_id=%s""", (sid, sid))
    if not changed:
        return RedirectResponse(back + "&ok=" + urllib.parse.quote("Không có gì thay đổi"), status_code=303)
    return RedirectResponse(back + "&ok=" + urllib.parse.quote(
        f"Đã lưu thưởng cho {changed} dòng ngày"), status_code=303)


@app.get("/admin/sua", response_class=HTMLResponse)
def admin_edit_list(request: Request, m: str = None, admin=Depends(require_admin)):
    if m and not request.path_params.get("key"):  # URL cũ ?m=2026-12 → /admin/sua/2026-12
        return RedirectResponse(f"/admin/sua/{m}" if re.fullmatch(r"\d{4}-\d{2}", m or "")
                                else "/admin/sua", status_code=303)
    month = _month_arg(m)
    with db() as conn:
        rows = editable_shifts(conn, month)
    return templates.TemplateResponse("sua.html", {
        "request": request, "admin": admin, "rows": rows, "month": month,
        "ok": request.query_params.get("ok"),
        "err": request.query_params.get("err"),
    })


@app.get("/admin/sua/{key}", response_class=HTMLResponse)
def admin_sua_key(key: str, request: Request, admin=Depends(require_admin)):
    """Một đường dẫn cho cả hai: /admin/sua/2026-12 (theo tháng) và /admin/sua/134 (ca)."""
    if re.fullmatch(r"\d{4}-\d{2}", key or ""):
        return admin_edit_list(request, key, admin)
    if (key or "").isdigit():
        return admin_edit_form(int(key), request, admin)
    return RedirectResponse("/admin/sua", status_code=303)


def admin_edit_form(sid: int, request: Request, admin=Depends(require_admin)):
    with db() as conn:
        sh, days = shift_edit_detail(conn, sid)
    if not sh:
        return RedirectResponse("/admin/sua?err=" + urllib.parse.quote("Không tìm thấy ca"),
                                status_code=303)
    return templates.TemplateResponse("sua_form.html", {
        "request": request, "admin": admin, "sh": sh, "days": days,
        "ok": request.query_params.get("ok"),
        "err": request.query_params.get("err"),
    })


@app.post("/admin/sua/{sid}")
async def admin_edit_save(sid: int, request: Request, admin=Depends(require_admin)):
    form = await request.form()
    reason = (form.get("reason") or "").strip()[:400]
    inline = bool(form.get("inline"))
    back = f"/admin/sua/{sid}"
    _ret = (form.get("return") or "").strip()
    if _ret.startswith("/admin/thang"):
        back = _ret
    with db() as conn:
        sh, days = shift_edit_detail(conn, sid)
        if not sh:
            return RedirectResponse(_q_add(back, err="Không tìm thấy ca"), status_code=303)
        errs = []

        # ---- doanh thu từng ngày ----
        day_new = []
        for d in days:
            pre = f"rd_{d['id']}_"
            row = {
                "net_cum": _num(form.get(pre + "net_cum"), d["net_cum"]),
                "net_part": _num(form.get(pre + "net_part"), d["net_part"]),
                "bonus_cum": _num(form.get(pre + "bonus_cum"), d["bonus_cum"]),
                "bonus_part": _num(form.get(pre + "bonus_part"), d["bonus_part"]),
                "outside_amount": _num(form.get(pre + "outside"), d["outside_amount"]),
            }
            if not inline and row["net_part"] > row["net_cum"]:
                errs.append(f"Ngày {d['ddm']}: phần của ca lớn hơn số cả ngày")
            if not inline and row["bonus_part"] > row["bonus_cum"]:
                errs.append(f"Ngày {d['ddm']}: thưởng phần ca lớn hơn thưởng cả ngày")
            other = conn.execute("""SELECT COALESCE(SUM(net_part),0) AS n, COALESCE(SUM(bonus_part),0) AS b
                                     FROM revenue_days
                                     WHERE driver_id=%s AND day=%s AND shift_id<>%s""",
                                 (sh["driver_id"], d["day"], sid)).fetchone()
            # số "cả ngày" = lũy kế LỚN NHẤT trong ngày (ca trước có thể thấp hơn số cuối ngày)
            cum_max = conn.execute("""SELECT COALESCE(MAX(net_cum),0) AS n, COALESCE(MAX(bonus_cum),0) AS b
                                      FROM revenue_days WHERE driver_id=%s AND day=%s""",
                                   (sh["driver_id"], d["day"])).fetchone()
            day_max_n = max(int(cum_max["n"]), row["net_cum"])
            day_max_b = max(int(cum_max["b"]), row["bonus_cum"])
            if not inline and row["net_part"] + int(other["n"]) > day_max_n:
                errs.append(f"Ngày {d['ddm']}: tổng phần các ca vượt số ròng cả ngày")
            if not inline and row["bonus_part"] + int(other["b"]) > day_max_b:
                errs.append(f"Ngày {d['ddm']}: tổng thưởng các ca vượt thưởng cả ngày")
            day_new.append((d, row))

        # ---- thông tin ca ----
        _s_raw = form.get("started_local")
        _e_raw = form.get("ended_local")
        s_new = (_s_raw or "").strip() if _s_raw is not None else (sh["s_local"] or "")
        e_new = (_e_raw or "").strip() if _e_raw is not None else (sh["e_local"] or "")
        for lb, v in (("giờ vào", s_new), ("giờ ra", e_new)):
            if v and not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", v):
                errs.append(f"Định dạng {lb} không hợp lệ")
        odo_s = _num(form.get("odo_start"), sh["odo_start"] or 0)
        odo_e = _num(form.get("odo_end"), sh["odo_end"] or 0)
        if odo_s and odo_e and odo_e <= odo_s:
            errs.append("Số km cuối ca phải LỚN HƠN số km đầu ca")
        mode = (form.get("mode") or sh["mode"] or "app").strip()
        if mode not in ("app", "flat"):
            errs.append("Hình thức ca không hợp lệ")
        _note_raw = form.get("note")
        note_new = ((_note_raw or "").strip()[:800] if _note_raw is not None
                    else (sh["note"] or ""))
        support = _num(form.get("support"), int(sh["support"] or 0))

        if errs:
            msg = " · ".join(dict.fromkeys(errs))
            return RedirectResponse(_q_add(back, err=msg[:600]), status_code=303)

        # ---- áp dụng: doanh thu từng ngày ----
        changed_any = False
        for d, row in day_new:
            before = {"net_cum": int(d["net_cum"]), "net_part": int(d["net_part"]),
                      "bonus_cum": int(d["bonus_cum"]), "bonus_part": int(d["bonus_part"]),
                      "outside_amount": int(d["outside_amount"])}
            if any(int(row[k]) != before[k] for k in before):
                conn.execute("""UPDATE revenue_days SET net_cum=%s, net_part=%s, bonus_cum=%s,
                                bonus_part=%s, outside_amount=%s, version=version+1 WHERE id=%s""",
                             (row["net_cum"], row["net_part"], row["bonus_cum"],
                              row["bonus_part"], row["outside_amount"], d["id"]))
                conn.execute("""INSERT INTO revenue_day_revisions
                                (revenue_day_id, shift_id, day, version, before_data, after_data,
                                 actor_type, actor_id, reason)
                                SELECT id, shift_id, day, version, %s::jsonb, %s::jsonb, 'owner', %s, %s
                                FROM revenue_days WHERE id=%s""",
                             (jsonlib.dumps(before), jsonlib.dumps(row), admin.get("id"),
                              reason or "Chủ xe sửa tay", d["id"]))
                changed_any = True

        # ---- áp dụng: thông tin ca ----
        s_fields, s_vals = [], []
        if s_new and s_new != (sh["s_local"] or ""):
            s_fields.append("started_at = %s::timestamp AT TIME ZONE 'Asia/Ho_Chi_Minh'")
            s_vals.append(s_new)
        if e_new != (sh["e_local"] or ""):
            if e_new:
                s_fields.append("ended_at = %s::timestamp AT TIME ZONE 'Asia/Ho_Chi_Minh'")
                s_vals.append(e_new)
            else:
                s_fields.append("ended_at = NULL")
        if odo_s != int(sh["odo_start"] or 0):
            s_fields.append("odo_start = %s")
            s_vals.append(odo_s)
        if odo_e != int(sh["odo_end"] or 0):
            s_fields.append("odo_end = %s")
            s_vals.append(odo_e)
        if mode != (sh["mode"] or "app"):
            s_fields.append("mode = %s")
            s_vals.append(mode)
        if note_new != (sh["note"] or ""):
            s_fields.append("note = %s")
            s_vals.append(note_new or None)

        if s_fields:
            before_s = {"started_local": sh["s_local"], "ended_local": sh["e_local"],
                        "odo_start": sh["odo_start"], "odo_end": sh["odo_end"],
                        "mode": sh["mode"], "note": sh["note"]}
            after_s = {"started_local": s_new or sh["s_local"], "ended_local": e_new,
                       "odo_start": odo_s, "odo_end": odo_e, "mode": mode, "note": note_new}
            conn.execute("UPDATE shifts SET " + ", ".join(s_fields) + " WHERE id=%s",
                         (*s_vals, sid))
            conn.execute("""INSERT INTO admin_edits (actor, shift_id, day, kind, before_data, after_data, reason)
                            VALUES (%s,%s,NULL,'shift',%s::jsonb,%s::jsonb,%s)""",
                         (f"admin#{admin.get('id')}", sid, jsonlib.dumps(before_s),
                          jsonlib.dumps(after_s), reason or "Chủ xe sửa tay"))
            changed_any = True

        # ---- đồng bộ lại tổng của ca ----
        if days:
            conn.execute("""UPDATE revenues SET
                              app_net_income = COALESCE(t.net,0),
                              app_bonus = COALESCE(t.bonus,0),
                              outside_amount = COALESCE(t.out,0),
                              verified = TRUE
                            FROM (SELECT SUM(net_part) AS net, SUM(bonus_part) AS bonus,
                                         SUM(outside_amount) AS out
                                  FROM revenue_days WHERE shift_id=%s) t
                            WHERE revenues.shift_id = %s""", (sid, sid))
        conn.execute("UPDATE revenues SET app_weekly_support=%s WHERE shift_id=%s AND app_weekly_support<>%s",
                     (support, sid, support))

        # ---- sửa nhanh từ trang tháng: đồng bộ "số cả ngày" theo phần ca ----
        if inline and days:
            for d, row in day_new:
                ag = conn.execute("""SELECT COUNT(*) AS c, COALESCE(SUM(net_part),0) AS n,
                                            COALESCE(SUM(bonus_part),0) AS b
                                     FROM revenue_days WHERE driver_id=%s AND day=%s""",
                                  (sh["driver_id"], d["day"])).fetchone()
                if int(ag["c"]) <= 1:
                    conn.execute("""UPDATE revenue_days SET net_cum=net_part, bonus_cum=bonus_part
                                    WHERE driver_id=%s AND day=%s
                                      AND (net_cum<>net_part OR bonus_cum<>bonus_part)""",
                                 (sh["driver_id"], d["day"]))
                else:
                    conn.execute("""UPDATE revenue_days
                                    SET net_cum=GREATEST(net_cum,%s), bonus_cum=GREATEST(bonus_cum,%s)
                                    WHERE driver_id=%s AND day=%s""",
                                 (int(ag["n"]), int(ag["b"]), sh["driver_id"], d["day"]))

        msg = "Đã lưu thay đổi" if changed_any else "Không có gì thay đổi"
        return RedirectResponse(_q_add(back, ok=msg), status_code=303)


@app.get("/admin", response_class=HTMLResponse)
def admin_dashboard(request: Request, admin=Depends(require_admin)):
    with db() as conn:
        drivers = conn.execute("SELECT * FROM drivers ORDER BY id").fetchall()
        vehicle = conn.execute("SELECT * FROM vehicles WHERE status='active' ORDER BY id LIMIT 1").fetchone()
        open_shifts = conn.execute("""
            SELECT s.*, d.full_name FROM shifts s JOIN drivers d ON d.id=s.driver_id
            WHERE s.status='open' ORDER BY s.started_at""").fetchall()

        # ── doanh thu HÔM NAY: tách theo TỪNG NGÀY, không gộp cả ca qua đêm vào 1 ngày
        today_rows = conn.execute("""
            SELECT rd.day, rd.net_part, rd.bonus_part, rd.outside_amount,
                   rd.net_cum, rd.bonus_cum, rd.mismatch, rd.app_photo, rd.bonus_photo,
                   s.id AS shift_id, s.started_at, s.ended_at, s.km_run, s.status,
                   s.vehicle_id, d.full_name,
                   (rd.net_part + rd.bonus_part + rd.outside_amount) AS gross,
                   COALESCE((SELECT rv.verified FROM revenues rv WHERE rv.shift_id = s.id), FALSE) AS verified,
                   COALESCE(dp.day_type, 'share50') AS day_type,
                   ((rd.net_part + rd.bonus_part + rd.outside_amount) / 2)
                     + CASE WHEN COALESCE(dp.day_type,'share50') = 'flat' AND COALESCE(dp.flat_paid, TRUE)
                            THEN COALESCE(dp.flat_fee, 0) ELSE 0 END AS owner_part,
                   (SELECT COALESCE(SUM(rd2.net_part+rd2.bonus_part+rd2.outside_amount),0)
                      FROM revenue_days rd2
                     WHERE rd2.shift_id = s.id AND rd2.day < rd.day) AS prev_part,
                   (SELECT MIN(rd3.day) FROM revenue_days rd3 WHERE rd3.shift_id = s.id) AS first_day
            FROM revenue_days rd
            JOIN shifts s ON s.id = rd.shift_id
            JOIN drivers d ON d.id = s.driver_id
            LEFT JOIN day_plans dp ON dp.vehicle_id = s.vehicle_id AND dp.day = rd.day
            WHERE rd.day = CURRENT_DATE
            ORDER BY s.started_at""").fetchall()

        # ca ĐANG MỞ mà chưa có số liệu của hôm nay → vẫn hiện để thầy biết đang chạy
        open_rows = conn.execute("""
            SELECT s.id AS shift_id, s.started_at, s.km_run, s.status,
                   to_char(s.started_at AT TIME ZONE 'Asia/Ho_Chi_Minh','HH24:MI') AS vao,
                   d.full_name
            FROM shifts s JOIN drivers d ON d.id = s.driver_id
            WHERE s.status = 'open'
              AND NOT EXISTS (SELECT 1 FROM revenue_days rd
                              WHERE rd.shift_id = s.id AND rd.day = CURRENT_DATE)
            ORDER BY s.started_at""").fetchall()

        month = conn.execute("""
            SELECT d.id, d.full_name,
              COALESCE(SUM(r.app_net_income+r.app_bonus+r.app_weekly_support+r.outside_amount),0) AS gross
            FROM drivers d
            LEFT JOIN shifts s ON s.driver_id=d.id AND s.status='closed'
                 AND date_trunc('month', s.started_at)=date_trunc('month', CURRENT_DATE)
            LEFT JOIN revenues r ON r.shift_id=s.id
            GROUP BY d.id, d.full_name ORDER BY d.id""").fetchall()

        plans = conn.execute("""
            SELECT * FROM day_plans WHERE day >= CURRENT_DATE - INTERVAL '10 days'
            ORDER BY day DESC LIMIT 15""").fetchall()

        fines = conn.execute("""
            SELECT f.*, d.full_name FROM fines f LEFT JOIN drivers d ON d.id=f.assigned_driver
            ORDER BY f.violated_at DESC NULLS LAST LIMIT 10""").fetchall()

        bonuses_pending = conn.execute("""
            SELECT b.*, d.full_name FROM monthly_bonuses b
            LEFT JOIN drivers d ON d.id=b.driver_id
            WHERE b.status='pending' ORDER BY b.id DESC""").fetchall()

        payments = conn.execute("""
            SELECT p.*, d.full_name FROM payments p JOIN drivers d ON d.id=p.driver_id
            ORDER BY p.paid_on DESC LIMIT 10""").fetchall()

        # ── trạng thái làm việc trực tiếp của từng tài xế
        live = []
        now_dt = datetime.now()
        for d in drivers:
            op = conn.execute("""SELECT * FROM shifts WHERE driver_id=%s AND status='open'
                                 ORDER BY id DESC LIMIT 1""", (d["id"],)).fetchone()
            td = conn.execute("""
                SELECT (SELECT COUNT(*) FROM shifts WHERE driver_id=%s
                          AND date(started_at)=CURRENT_DATE) AS n,
                       (SELECT MAX(ended_at) FROM shifts WHERE driver_id=%s) AS last_end,
                       COALESCE(SUM(rd.net_part+rd.bonus_part+rd.outside_amount),0) AS gross,
                       (SELECT COALESCE(SUM(km_run),0) FROM shifts WHERE driver_id=%s
                          AND date(started_at)=CURRENT_DATE) AS km
                FROM revenue_days rd
                WHERE rd.driver_id=%s AND rd.day=CURRENT_DATE""",
                     (d["id"], d["id"], d["id"], d["id"])).fetchone()
            minutes = int((datetime.now(op["started_at"].tzinfo) - op["started_at"]).total_seconds() // 60) if op else 0
            live.append({**d, "op": op, "minutes": minutes, "mode": (op or {}).get("mode") or "app",
                         "today_plan": conn.execute("""SELECT * FROM day_plans
                             WHERE vehicle_id=%s AND day=CURRENT_DATE""",
                             ((vehicle or {}).get("id") or 0,)).fetchone(),
                         "today_n": td["n"],
                         "today_gross": int(td["gross"]), "today_km": int(td["km"]),
                         "last_end": td["last_end"]})
        rental_now = conn.execute("""SELECT * FROM day_plans WHERE vehicle_id=%s AND day_type='flat'
                AND rental_start IS NOT NULL AND now() BETWEEN rental_start AND rental_end
                ORDER BY rental_start DESC LIMIT 1""",
                (vehicle["id"],)).fetchone() if vehicle else None

        # công nợ: owner phải thu = owner_share + flat + fines(+charging/2) - paid
        settle = compute_settlement(conn)
        prev_due = outstanding_prev_map(conn)
        _ms = monthly_stats(conn, 12)
        mnow = _month_arg("")
        mcur = next((x for x in _ms if x["month"] == mnow), None)
        due_now = sum(int(x.get("receivable") or 0) for x in settle)
        due_prev = sum(int((v or {}).get("total") or 0) for v in (prev_due or {}).values())
        return templates.TemplateResponse("admin.html", {
            "request": request, "drivers": drivers, "vehicle": vehicle,
            "open_shifts": open_shifts, "today_rows": today_rows, "open_rows": open_rows,
            "n_todo": (sum(1 for r in today_rows if not r["verified"])
                       + sum(1 for r in today_rows if r["mismatch"])
                       + len(open_rows)
                       + sum(1 for b in (bonuses_pending or []))
                       + sum(1 for f in fines if (f["status"] or "open") == "open")
                       + sum(1 for d in drivers
                             if d["login_token_expires_at"] and d["login_token_expires_at"] < datetime.now(timezone.utc))),
            "today_total": sum(int(r["gross"] or 0) for r in today_rows),
            "today_owner_total": sum(int(r["owner_part"] or 0) for r in today_rows),
            "month": month,
            "plans": plans, "fines": fines, "payments": payments, "settle": settle,
            "prev_due": prev_due,
            "mcur": mcur, "mnow": mnow, "due_now": due_now, "due_prev": due_prev,
            "bonuses": conn.execute("""SELECT b.*, d.full_name FROM monthly_bonuses b
                LEFT JOIN drivers d ON d.id=b.driver_id
                ORDER BY (b.status='pending') DESC, b.id DESC LIMIT 12""").fetchall(),
            "owner": owner_month(conn), "live": live, "rental_now": rental_now,
            "track_from": _track_from(conn),
            "now": datetime.now(timezone.utc),
            "now_hm": datetime.now().strftime("%H:%M:%S"),
            "today": date.today().isoformat(),
        })


def compute_settlement(conn, month: Optional[str] = None) -> list[dict]:
    month = month or date.today().strftime("%Y-%m")
    drivers = conn.execute("SELECT * FROM drivers ORDER BY id").fetchall()
    out = []
    for d in drivers:
        shifts = conn.execute("""
            SELECT s.*, r.app_net_income, r.app_bonus, r.app_weekly_support, r.outside_amount
            FROM shifts s LEFT JOIN revenues r ON r.shift_id=s.id
            WHERE s.driver_id=%s AND s.status='closed'
              AND to_char(s.started_at,'YYYY-MM')=%s
            ORDER BY s.started_at""", (d["id"], month)).fetchall()
        agg = {"gross_shared": 0, "owner_share": 0, "driver_share": 0,
               "flat_total": 0, "flat_collected": 0, "driver_kept": 0,
               "shifts": len(shifts), "km": 0}
        charged_flat_days = set()
        for s in shifts:
            key = (s["vehicle_id"], s["started_at"].date())
            plan = day_type_of(conn, *key)
            m = shift_money(s, s, plan)
            agg["gross_shared"] += m["gross_shared"]
            agg["owner_share"] += m["owner_share"]
            agg["driver_share"] += m["driver_share"]
            if m["mode"] == "flat" and plan.get("flat_driver_id") == d["id"] and key not in charged_flat_days:
                charged_flat_days.add(key)
                if m.get("flat_paid", True):
                    agg["flat_collected"] += m["flat_fee"]   # thu ngay -> doanh thu của thầy, không vào nợ
                else:
                    agg["flat_total"] += m["flat_fee"]       # chưa thu -> còn nợ
            agg["driver_kept"] += m["driver_kept"]
            if s.get("km_run"):
                agg["km"] += s["km_run"]
        bonus_sum = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM monthly_bonuses
                                    WHERE driver_id=%s AND month=%s AND status='confirmed'""",
                                 (d["id"], month)).fetchone()["s"]
        bonus_pending = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM monthly_bonuses
                                        WHERE driver_id=%s AND month=%s AND status='pending'""",
                                     (d["id"], month)).fetchone()["s"]
        fine_sum = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM fines
                                   WHERE assigned_driver=%s AND status='open'""", (d["id"],)).fetchone()["s"]
        paid = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM payments
                               WHERE driver_id=%s AND to_char(paid_on,'YYYY-MM')=%s""",
                            (d["id"], month)).fetchone()["s"]
        bonus_owner = int(bonus_sum) // 2
        receivable = agg["owner_share"] + agg["flat_total"] + int(fine_sum) + bonus_owner - int(paid)
        out.append({**d, **agg, "fines": int(fine_sum), "paid": int(paid),
                    "bonus_total": int(bonus_sum), "bonus_owner": bonus_owner,
                    "bonus_pending": int(bonus_pending),
                    "receivable": receivable, "month": month})
    return out


def _track_from(conn):
    """Mốc bắt đầu theo dõi phạt nguội (YYYY-MM-DD) — đọc từ bảng settings."""
    try:
        r = conn.execute("SELECT value FROM settings WHERE key='fines_tracking_from'").fetchone()
        return r["value"] if r else None
    except Exception:
        return None


def owner_month(conn, month: Optional[str] = None) -> dict:
    """Doanh thu thực của chủ xe trong tháng = chia 50/50 + tiền khoán đã thu."""
    month = month or date.today().strftime("%Y-%m")
    share = conn.execute("""
        SELECT COALESCE(SUM(
            (rd.net_part + rd.bonus_part + rd.outside_amount
             + CASE WHEN (s.started_at AT TIME ZONE 'Asia/Ho_Chi_Minh')::date = rd.day
                    THEN COALESCE(r.app_weekly_support,0) ELSE 0 END)/2
        ),0) AS s
        FROM revenue_days rd
        JOIN shifts s ON s.id = rd.shift_id
        LEFT JOIN revenues r ON r.shift_id = rd.shift_id
        WHERE s.status='closed' AND to_char(rd.day,'YYYY-MM')=%s""", (month,)).fetchone()["s"]
    flat = conn.execute("""SELECT COALESCE(SUM(flat_fee),0) AS s FROM day_plans
                           WHERE day_type='flat' AND flat_paid
                             AND to_char(day,'YYYY-MM')=%s""", (month,)).fetchone()["s"]
    fines = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM fines
                            WHERE status='open' AND to_char(violated_at,'YYYY-MM')=%s""",
                         (month,)).fetchone()["s"]
    bonus = conn.execute("""SELECT COALESCE(SUM(amount),0) AS s FROM monthly_bonuses
                            WHERE month=%s AND status='confirmed'""", (month,)).fetchone()["s"]
    bonus_owner = int(bonus) // 2
    return {"month": month, "owner_share": int(share), "flat_collected": int(flat),
            "bonus_total": int(bonus), "bonus_owner": bonus_owner,
            "fines_passthrough": int(fines),
            "owner_revenue": int(share) + int(flat) + bonus_owner}


@app.post("/admin/dayplan")
def admin_dayplan(vehicle_id: int = Form(...), day: str = Form(...), day_type: str = Form(...),
                  flat_fee: int = Form(0), flat_driver_id: Optional[int] = Form(None),
                  flat_paid: Optional[str] = Form(None), flat_paid_method: str = Form("cash"),
                  rental_from: Optional[str] = Form(None), rental_to: Optional[str] = Form(None),
                  rental_customer: Optional[str] = Form(None), rental_phone: Optional[str] = Form(None),
                  admin=Depends(require_staff)):
    paid = flat_paid == "on"
    with db() as conn:
        conn.execute("""INSERT INTO day_plans(vehicle_id,day,day_type,flat_fee,flat_driver_id,
                        flat_paid,flat_paid_on,flat_paid_method,rental_customer,rental_phone)
                        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (vehicle_id,day) DO UPDATE
                        SET day_type=EXCLUDED.day_type, flat_fee=EXCLUDED.flat_fee,
                            flat_driver_id=EXCLUDED.flat_driver_id,
                            flat_paid=EXCLUDED.flat_paid, flat_paid_on=EXCLUDED.flat_paid_on,
                            flat_paid_method=EXCLUDED.flat_paid_method,
                            rental_customer=EXCLUDED.rental_customer,
                            rental_phone=EXCLUDED.rental_phone""",
                     (vehicle_id, day, day_type, flat_fee, flat_driver_id or None,
                      paid, day if paid else None, flat_paid_method,
                      rental_customer or None, rental_phone or None))
        # khung giờ khách thuê (mặc định 06:00 -> 22:00); qua đêm tự +1 ngày
        if day_type == "flat":
            f = rental_from or "06:00"
            t = rental_to or "22:00"
            conn.execute("""
                UPDATE day_plans SET
                  rental_start = (%(d)s::date + %(f)s::time),
                  rental_end   = (%(d)s::date + %(t)s::time) + CASE WHEN %(t)s::time <= %(f)s::time
                                                                   THEN INTERVAL '1 day' ELSE INTERVAL '0' END
                WHERE vehicle_id=%(v)s AND day=%(d)s::date""",
                {"d": day, "f": f, "t": t, "v": vehicle_id})
    return RedirectResponse("/nhap-lieu" if admin["role"] == "entry" else "/admin", status_code=303)


@app.post("/admin/payment")
def admin_payment(driver_id: int = Form(...), amount: int = Form(...), paid_on: str = Form(...),
                  method: str = Form("cash"), note: Optional[str] = Form(None),
                  admin=Depends(require_staff)):
    with db() as conn:
        conn.execute("INSERT INTO payments(driver_id,paid_on,amount,method,note) VALUES(%s,%s,%s,%s,%s)",
                     (driver_id, paid_on, amount, method, note))
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/fine")
def admin_fine(vehicle_id: int = Form(...), violated_at: str = Form(...), amount: int = Form(...),
               violation: Optional[str] = Form(None), location: Optional[str] = Form(None),
               admin=Depends(require_staff)):
    """Nhập phạt nguội tay -> tự gán tài xế theo ca chứa thời điểm vi phạm."""
    with db() as conn:
        ts = datetime.fromisoformat(violated_at)
        # (1) ưu tiên: thời điểm vi phạm có nằm trong khung giờ KHÁCH THUÊ không?
        rental = conn.execute("""
            SELECT * FROM day_plans
            WHERE vehicle_id=%s AND day_type='flat' AND rental_start IS NOT NULL
              AND %s BETWEEN rental_start AND rental_end
            ORDER BY rental_start DESC LIMIT 1""", (vehicle_id, ts)).fetchone()
        if rental:
            conf = "rental"
            driver_id = rental["flat_driver_id"]
            note = "Trong giờ khách thuê" + (f" ({rental['rental_customer']})" if rental.get("rental_customer") else "") + " — trừ tài xế giao xe"
            conn.execute("""INSERT INTO fines(vehicle_id,violated_at,amount,violation,location,assigned_driver,
                            assigned_shift,confidence,source,in_rental,rental_note)
                            VALUES(%s,%s,%s,%s,%s,%s,NULL,%s,'manual',TRUE,%s)""",
                         (vehicle_id, ts, amount, violation, location, driver_id, conf, note))
            return RedirectResponse("/admin", status_code=303)
        # dung sai 3 phút cho lúc giao ca: nằm ngoài ca nhưng sát giờ giao -> gắn cờ "giao ca"
        shift = conn.execute("""
            SELECT *, (started_at <= %s AND (ended_at IS NULL OR ended_at >= %s)) AS strictly_inside
            FROM shifts
            WHERE vehicle_id=%s
              AND started_at - INTERVAL '3 minutes' <= %s
              AND (ended_at IS NULL OR ended_at + INTERVAL '3 minutes' >= %s)
            ORDER BY strictly_inside DESC, started_at DESC LIMIT 1""",
            (ts, ts, vehicle_id, ts, ts)).fetchone()
        driver_id = shift["driver_id"] if shift else None
        if not shift:
            conf = "no_shift"
        elif shift["strictly_inside"]:
            conf = "high"
        else:
            conf = "overlap"
        conn.execute("""INSERT INTO fines(vehicle_id,violated_at,amount,violation,location,assigned_driver,
                        assigned_shift,confidence,source) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'manual')""",
                     (vehicle_id, ts, amount, violation, location, driver_id,
                      shift["id"] if shift else None, conf))
    return RedirectResponse("/admin", status_code=303)


@app.post("/admin/approve/{shift_id}")
def admin_approve(shift_id: int, admin=Depends(require_admin)):
    """Duyệt ca = chủ xe đã xem ảnh và chốt số → tắt luôn cảnh báo lệch ảnh (OCR chỉ để tham khảo)."""
    with db() as conn:
        conn.execute("""UPDATE revenues SET verified=TRUE, mismatch_flag=FALSE
                         WHERE shift_id=%s""", (shift_id,))
        conn.execute("UPDATE revenue_days SET mismatch=FALSE WHERE shift_id=%s", (shift_id,))
    return RedirectResponse("/admin", status_code=303)


@app.get("/nhap-lieu", response_class=HTMLResponse)
def entry_page(request: Request, user=Depends(require_staff)):
    with db() as conn:
        drivers = conn.execute("SELECT id, full_name FROM drivers WHERE status='active' ORDER BY id").fetchall()
        vehicle = conn.execute("SELECT * FROM vehicles WHERE status='active' ORDER BY id LIMIT 1").fetchone()
        open_map = {r["driver_id"]: r for r in conn.execute(
            """SELECT driver_id, started_at FROM shifts WHERE status='open' ORDER BY started_at""").fetchall()}
        recent = conn.execute("""SELECT p.*, d.full_name FROM payments p JOIN drivers d ON d.id=p.driver_id
                                 ORDER BY p.id DESC LIMIT 5""").fetchall()
        plans = conn.execute("""SELECT * FROM day_plans WHERE day >= CURRENT_DATE - INTERVAL '7 days'
                                ORDER BY day DESC LIMIT 8""").fetchall()
    return templates.TemplateResponse("entry.html", {
        "request": request, "user": user, "drivers": drivers, "vehicle": vehicle,
        "recent": recent, "plans": plans, "today": date.today().isoformat(), "open_map": open_map,
        "role_label": ROLE_LABEL.get(user["role"], user["role"])})


@app.post("/admin/drivers/{driver_id}/token")
def admin_rotate_token(driver_id: int, admin=Depends(require_admin)):
    """Cấp link mới cho tài xế: token mới + hạn 30 ngày (link cũ mất hiệu lực ngay)."""
    token = secrets.token_urlsafe(9)[:12]
    with db() as conn:
        conn.execute("""UPDATE drivers SET login_token=%s,
                        login_token_expires_at = now() + interval '30 days'
                        WHERE id=%s""", (token, driver_id))
    return RedirectResponse("/admin?msg=" + urllib.parse.quote(
        f"Đã cấp link mới cho tài xế #{driver_id} (hạn 30 ngày)"), status_code=303)


@app.post("/admin/fine/{fid}/set")
def admin_fine_set(fid: int, amount: str = Form("0"), assigned_driver: str = Form(""),
                   note: Optional[str] = Form(None), user=Depends(require_admin)):
    """Sửa số tiền / người chịu phạt (phạt nguội là tiền thu hộ, không vào chia 50/50)."""
    amt = _num(amount)
    did = _num(assigned_driver) or None
    with db() as conn:
        row = conn.execute("SELECT id FROM fines WHERE id=%s", (fid,)).fetchone()
        if not row:
            return RedirectResponse("/admin?err=" + urllib.parse.quote("Không tìm thấy vụ phạt"),
                                    status_code=303)
        conn.execute("UPDATE fines SET amount=%s, assigned_driver=%s WHERE id=%s", (amt, did, fid))
        if note:
            conn.execute("UPDATE fines SET note=%s WHERE id=%s", (note, fid))
    return RedirectResponse("/admin?ok=" + urllib.parse.quote("Đã cập nhật vụ phạt"), status_code=303)


@app.post("/admin/fine/{fid}/paid")
def admin_fine_paid(fid: int, user=Depends(require_admin)):
    with db() as conn:
        conn.execute("UPDATE fines SET status='paid' WHERE id=%s", (fid,))
    return RedirectResponse("/admin?ok=" + urllib.parse.quote("Đã đánh dấu nộp phạt xong"),
                            status_code=303)


@app.get("/admin/users", response_class=HTMLResponse)
def users_page(request: Request, user=Depends(require_admin), msg: Optional[str] = None, err: Optional[str] = None):
    with db() as conn:
        users = conn.execute("""SELECT u.id, u.username, u.role, u.active, u.created_at, u.last_login_at,
                                       d.full_name AS driver_name
                                FROM users u LEFT JOIN drivers d ON d.id=u.driver_id ORDER BY u.id""").fetchall()
        drivers_all = conn.execute("SELECT id, full_name FROM drivers ORDER BY id").fetchall()
    return templates.TemplateResponse("users.html", {
        "request": request, "user": user, "users": users, "msg": msg, "err": err,
        "drivers_all": drivers_all, "role_label": ROLE_LABEL})


@app.post("/admin/users/create")
def users_create(username: str = Form(...), password: str = Form(...), role: str = Form("entry"),
                 driver_id: Optional[str] = Form(None),
                 user=Depends(require_admin)):
    username = username.strip().lower()
    if role not in ROLE_LABEL:
        role = "entry"
    did = int(driver_id) if (role == "driver" and driver_id and driver_id.isdigit()) else None
    if role == "driver":
        if not did:
            return RedirectResponse("/admin/users?err=" + urllib.parse.quote("Phải chọn tài xế cho tài khoản này"),
                                    status_code=303)
        with db() as conn:
            drow = conn.execute("SELECT phone FROM drivers WHERE id=%s", (did,)).fetchone()
        phone = "".join(ch for ch in ((drow or {}).get("phone") or "") if ch.isdigit())
        if not username and phone:
            username = phone            # tài xế: tên đăng nhập mặc định = số điện thoại
        if not password:
            password = DEFAULT_DRIVER_PW  # mật khẩu mặc định cho tài xế
    if not username:
        return RedirectResponse("/admin/users?err=" + urllib.parse.quote("Thiếu tên đăng nhập"), status_code=303)
    if len(password) < 8:
        return RedirectResponse("/admin/users?err=" + urllib.parse.quote("Mật khẩu tối thiểu 8 ký tự"), status_code=303)
    with db() as conn:
        dup = conn.execute("SELECT 1 FROM users WHERE lower(username)=lower(%s)", (username,)).fetchone()
        if dup:
            return RedirectResponse("/admin/users?err=" + urllib.parse.quote("Tên đăng nhập đã tồn tại"), status_code=303)
        conn.execute("INSERT INTO users(username, pass_hash, role, driver_id) VALUES(%s,%s,%s,%s)",
                     (username, hash_password(password), role, did))
    return RedirectResponse("/admin/users?msg=" + urllib.parse.quote(f"Đã tạo tài khoản {username} ({ROLE_LABEL[role]})"), status_code=303)


@app.post("/admin/users/{uid}/toggle")
def users_toggle(uid: int, user=Depends(require_admin)):
    if uid == user["id"]:
        return RedirectResponse("/admin/users?err=" + urllib.parse.quote("Không thể tự khoá chính mình"), status_code=303)
    with db() as conn:
        conn.execute("UPDATE users SET active = NOT active WHERE id=%s", (uid,))
    return RedirectResponse("/admin/users?msg=" + urllib.parse.quote("Đã đổi trạng thái tài khoản"), status_code=303)


@app.post("/admin/users/{uid}/reset")
def users_reset(uid: int, password: str = Form(...), user=Depends(require_admin)):
    if len(password) < 8:
        return RedirectResponse("/admin/users?err=" + urllib.parse.quote("Mật khẩu tối thiểu 8 ký tự"), status_code=303)
    with db() as conn:
        conn.execute("UPDATE users SET pass_hash=%s WHERE id=%s", (hash_password(password), uid))
    return RedirectResponse("/admin/users?msg=" + urllib.parse.quote("Đã đặt lại mật khẩu"), status_code=303)


@app.post("/nhap-lieu/revenue")
def entry_revenue(driver_id: int = Form(...), app_net_income: int = Form(0), app_bonus: int = Form(0),
                  outside_amount: int = Form(0), km: int = Form(0),
                  start_time: Optional[str] = Form(None), user=Depends(require_staff)):
    """Ghi doanh thu ca: dùng ca đang mở nếu có, không thì tạo ca đã kết thúc."""
    with db() as conn:
        shift = conn.execute("""SELECT * FROM shifts WHERE driver_id=%s AND status='open'
                                ORDER BY id DESC LIMIT 1""", (driver_id,)).fetchone()
        odo_end = None
        if km:
            odo_end = (shift["odo_start"] if shift and shift["odo_start"] else 0) + km
        if shift:
            conn.execute("""UPDATE shifts SET ended_at=NOW(), odo_end=COALESCE(%s,odo_end),
                            note=COALESCE(note,'nhập qua web'), status='closed' WHERE id=%s""",
                         (odo_end, shift["id"]))
            sid = shift["id"]
        else:
            vid = conn.execute("SELECT id FROM vehicles WHERE status='active' ORDER BY id LIMIT 1").fetchone()["id"]
            started = datetime.now()
            if start_time:
                try:
                    hh, mm = (start_time.split(":") + ["0"])[:2]
                    started = started.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
                    if started > datetime.now():
                        started -= timedelta(days=1)
                except Exception:
                    started = datetime.now()
            sid = conn.execute("""INSERT INTO shifts(vehicle_id,driver_id,started_at,ended_at,
                            odo_start,odo_end,note,status) VALUES(%s,%s,%s,NOW(),0,%s,'nhập qua web','closed')
                            RETURNING id""", (vid, driver_id, started, odo_end)).fetchone()["id"]
        conn.execute("""INSERT INTO revenues(shift_id,app_net_income,app_bonus,outside_amount,declared_by)
                        VALUES(%s,%s,%s,%s,%s)
                        ON CONFLICT (shift_id) DO UPDATE SET app_net_income=EXCLUDED.app_net_income,
                        app_bonus=EXCLUDED.app_bonus, outside_amount=EXCLUDED.outside_amount""",
                     (sid, app_net_income, app_bonus, outside_amount, driver_id))
    return RedirectResponse("/nhap-lieu?msg=" + urllib.parse.quote(f"Đã ghi doanh thu ca (mã ca #{sid})"),
                            status_code=303)


@app.post("/nhap-lieu/bonus")
def bonus_create(driver_id: int = Form(...), amount: int = Form(...), month: Optional[str] = Form(None),
                 program: Optional[str] = Form(None), note: Optional[str] = Form(None),
                 user=Depends(require_staff)):
    month = (month or date.today().strftime("%Y-%m"))[:7]
    with db() as conn:
        conn.execute("""INSERT INTO monthly_bonuses(driver_id, month, amount, program, note, status, declared_by)
                        VALUES(%s,%s,%s,%s,%s,'pending',%s)""",
                     (driver_id, month, amount, program or None, note or None, user["username"]))
    return RedirectResponse("/nhap-lieu?msg=" + urllib.parse.quote("Đã ghi thưởng tháng, chờ chủ xe duyệt"),
                            status_code=303)


@app.post("/admin/bonus/{bid}/{action}")
def bonus_decide(bid: int, action: str, user=Depends(require_admin)):
    if action not in ("confirm", "reject"):
        raise HTTPException(400, "Hành động không hợp lệ")
    with db() as conn:
        conn.execute("""UPDATE monthly_bonuses SET status=%s, confirmed_at=NOW() WHERE id=%s""",
                     ("confirmed" if action == "confirm" else "rejected", bid))
    back = "/admin"
    return RedirectResponse(back, status_code=303)


@app.get("/api/summary")
def api_summary(admin=Depends(require_admin)):
    with db() as conn:
        return JSONResponse(jsonable_encoder({"settlement": compute_settlement(conn)}))


@app.get("/healthz")
def healthz():
    with db() as conn:
        conn.execute("SELECT 1")
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def root(request: Request):
    u = current_user(request)
    if u and u["active"]:
        dest = {"owner": "/admin", "entry": "/nhap-lieu", "driver": "/taixe"}.get(u["role"], "/nhap-lieu")
        return RedirectResponse(dest, status_code=303)
    return RedirectResponse("/login", status_code=303)


@app.get("/admin/logout")
def admin_logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("sess", path="/")
    return resp


@app.get("/logout")
def any_logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("sess", path="/")
    return resp


@app.get("/taixe/password", response_class=HTMLResponse)
def taixe_password_page(request: Request, user=Depends(require_driver)):
    return templates.TemplateResponse("password.html", {"request": request, "user": user, "msg": None, "err": None})


@app.post("/taixe/password")
def taixe_password_change(request: Request, old_password: str = Form(...),
                          new_password: str = Form(...), confirm: str = Form(...),
                          user=Depends(require_driver)):
    return _do_password_change(request, user, old_password, new_password, confirm)


@app.get("/admin/password", response_class=HTMLResponse)
def password_page(request: Request, user=Depends(require_admin)):
    return templates.TemplateResponse("password.html", {"request": request, "user": user, "msg": None, "err": None})


def _do_password_change(request, user, old_password, new_password, confirm):
    def back(msg=None, err=None, code=200):
        return templates.TemplateResponse("password.html", {
            "request": request, "user": user, "msg": msg, "err": err}, status_code=code)

    if len(new_password) < 8:
        return back(err="Mật khẩu mới phải từ 8 ký tự trở lên.")
    if new_password != confirm:
        return back(err="Hai lần nhập mật khẩu mới không khớp.")
    with db() as conn:
        row = conn.execute("SELECT pass_hash FROM users WHERE id=%s", (user["id"],)).fetchone()
        if not verify_password(old_password, row["pass_hash"]):
            return back(err="Mật khẩu hiện tại không đúng.")
        conn.execute("UPDATE users SET pass_hash=%s WHERE id=%s",
                     (hash_password(new_password), user["id"]))
    return back(msg="✓ Đã đổi mật khẩu. Lần đăng nhập sau dùng mật khẩu mới.")


@app.post("/admin/password")
def password_change(request: Request, old_password: str = Form(...),
                    new_password: str = Form(...), confirm: str = Form(...),
                    user=Depends(require_admin)):
    return _do_password_change(request, user, old_password, new_password, confirm)


# ── Đổi mật khẩu dùng chung cho MỌI role (form action="/password") ──
require_user = require_role("owner", "entry", "driver")


@app.get("/password", response_class=HTMLResponse)
def any_password_page(request: Request, user=Depends(require_user)):
    return templates.TemplateResponse("password.html", {"request": request, "user": user,
                                                        "msg": None, "err": None})


@app.post("/password")
def any_password_change(request: Request, old_password: str = Form(...),
                        new_password: str = Form(...), confirm: str = Form(...),
                        user=Depends(require_user)):
    return _do_password_change(request, user, old_password, new_password, confirm)

# ─────────────────────────── header bảo mật ───────────────────────────
@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Permissions-Policy"] = "geolocation=(self), camera=(self), microphone=()"
    resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    resp.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/admin") else "no-cache"
    return resp
