#!/usr/bin/env python3
"""Tra cứu phạt nguội trên csgt.bocongan.gov.vn.

Đặc điểm (sửa 29/11/2026):
- Trình duyệt là chromium **headless với profile bền** ở /root/rental-system/browser-csgt
  (không nằm trong cache → dọn cache không mất phiên).
- Cookie phiên CSGT/VNeTraffic được nạp lại từ cookies.json (do `login_vnetraffic` lưu),
  nên không cần đăng nhập lại mỗi lần.
- **Kiểm tra số lượt còn lại TRƯỚC khi gửi tra cứu** (trang ghi "Còn X/3 lượt hôm nay"):
  còn 0 lượt thì không POST → không đốt lượt oan.
- Tự bật trình duyệt nếu chưa chạy; tự thử trình duyệt khác nếu trình duyệt chính chưa
  có phiên đăng nhập.

Trạng thái trả về:
  ok | no_violation | quota | need_login | parse_error | browser_error
"""
import asyncio
import glob
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

import websockets

PLATE = os.environ.get("PLATE", "30A12345")
PLATE_INPUT = os.environ.get("PLATE_INPUT", "30A12345")
URL = "https://csgt.bocongan.gov.vn/tra-cuu-phat-nguoi"
RECAPTCHA_KEY = "6LfcU6MsAAAAAF7XE191a3wa4_8B2pr6WJQoims1"  # site key của trang CSGT

BASE_DIR = "/root/rental-system/browser-csgt"
PROFILE_DIR = os.path.join(BASE_DIR, "profile")
COOKIE_FILE = os.path.join(BASE_DIR, "cookies.json")
PORT = int(os.environ.get("CSGT_CDP_PORT", "9444"))
CHROME = os.environ.get("CSGT_CHROME", "/usr/bin/chromium")
# trình duyệt do phiên làm việc của agent mở (nằm trong cache, có thể mất khi restart)
PROFILE_GLOB = "/root/.hermes/cache/browser/chromium/*/DevToolsActivePort"


# ---------------------------------------------------------------- trình duyệt
def _alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def _other_ports() -> list:
    out = []
    for f in sorted(glob.glob(PROFILE_GLOB), key=os.path.getmtime, reverse=True):
        try:
            p = int(open(f).read().split()[0])
            if p != PORT and p not in out and _alive(p):
                out.append(p)
        except Exception:
            continue
    return out


def ensure_browser() -> int:
    """Trả về cổng CDP của trình duyệt profile bền; tự bật nếu chưa chạy."""
    if os.environ.get("CSGT_CDP_PORT"):
        p = int(os.environ["CSGT_CDP_PORT"])
        if _alive(p):
            return p
    if _alive(PORT):
        return PORT
    os.makedirs(PROFILE_DIR, exist_ok=True)
    cmd = [
        CHROME, "--headless=new", "--no-sandbox", "--disable-gpu",
        "--disable-dev-shm-usage", "--no-first-run", "--no-default-browser-check",
        "--disable-features=Translate,MediaRouter",
        f"--user-data-dir={PROFILE_DIR}", f"--remote-debugging-port={PORT}",
        "about:blank",
    ]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except FileNotFoundError as e:
        raise RuntimeError(f"không tìm thấy trình duyệt {CHROME}: {e}")
    for _ in range(40):                      # chờ tối đa 20s
        time.sleep(0.5)
        if _alive(PORT):
            return PORT
    raise RuntimeError("không khởi động được trình duyệt (cổng CDP không mở)")


class CDP:
    def __init__(self, ws):
        self.ws = ws
        self.n = 0

    async def call(self, method, **params):
        self.n += 1
        mid = self.n
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=45))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error'].get('message')}")
                return msg.get("result", {})

    async def js(self, expr):
        r = await self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        return r.get("result", {}).get("value")


def load_cookies() -> list:
    try:
        with open(COOKIE_FILE, encoding="utf-8") as f:
            return json.load(f).get("cookies") or []
    except Exception:
        return []


async def inject_cookies(page: CDP, cookies: list) -> int:
    """Nạp cookie phiên đã lưu vào trình duyệt (bỏ qua cái hỏng)."""
    if not cookies:
        return 0
    await page.call("Network.enable")
    ok = 0
    for c in cookies:
        params = {k: c[k] for k in ("name", "value", "domain", "path", "secure", "httpOnly",
                                    "sameSite", "expires") if k in c and c[k] is not None}
        if params.get("sameSite") not in ("Strict", "Lax", "None"):
            params.pop("sameSite", None)
        if isinstance(params.get("expires"), (int, float)) and params["expires"] < 0:
            params.pop("expires", None)
        try:
            r = await page.call("Network.setCookie", **params)
            ok += 1 if r.get("success") else 0
        except Exception:
            continue
    return ok


QUOTA_RE = re.compile(r"Còn\s*(\d+)\s*/\s*3\s*lượt", re.I)


def parse_cards(text: str) -> list:
    """Đọc khối 'CHI TIẾT VI PHẠM' của giao diện thẻ (không còn bảng)."""
    m = re.search(r"CHI TIẾT VI PHẠM(.*?)(THÔNG TIN XỬ LÝ|TRA CỨU PHẠT NGUỘI|$)", text, re.S | re.I)
    block = m.group(1) if m else ""
    if not block:
        return []
    labels = re.compile(r"(Lỗi vi phạm|Thời gian|Địa điểm)\s*:\s*", re.I)
    hits = list(labels.finditer(block))
    out, cur = [], None
    for i, h in enumerate(hits):
        key = h.group(1).lower()
        end = hits[i + 1].start() if i + 1 < len(hits) else len(block)
        val = " ".join(block[h.end():end].split()).strip(" ;|")
        if not val:
            continue
        if key == "lỗi vi phạm":
            if cur:
                out.append(cur)
            cur = {"Lỗi vi phạm": val}
        elif cur is None:
            continue
        elif key == "thời gian":
            cur["Thời gian"] = re.sub(r"^(\d{1,2}[:h]\d{2})\s*,?\s*", r"\1 ", val).strip()
        elif key == "địa điểm":
            cur["Địa điểm"] = val
    if cur:
        out.append(cur)

    rows = []
    for c in out:
        cells = [c.get("Lỗi vi phạm", ""), c.get("Thời gian", ""), c.get("Địa điểm", "")]
        cells = [x for x in cells if x]
        rows.append({"map": c, "cells": cells, "joined": " | ".join(cells)})
    return rows


async def lookup_on(port: int, inject: bool) -> dict | None:
    """Chạy tra cứu trên 1 trình duyệt. Trả None nếu trình duyệt đó chưa đăng nhập."""
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=5) as r:
        browser_ws = json.load(r)["webSocketDebuggerUrl"]

    async with websockets.connect(browser_ws, max_size=None, open_timeout=20) as bws:
        tid = (await CDP(bws).call("Target.createTarget", url="about:blank"))["targetId"]
    try:
        page_ws = f"ws://127.0.0.1:{port}/devtools/page/{tid}"
        async with websockets.connect(page_ws, max_size=None, open_timeout=20) as pws:
            p = CDP(pws)
            await p.call("Page.enable")
            await p.call("Runtime.enable")

            if inject:
                n = await inject_cookies(p, load_cookies())
            else:
                n = 0
            await p.call("Page.navigate", url=URL)
            for _ in range(40):
                await asyncio.sleep(0.5)
                if await p.js("document.readyState") == "complete":
                    break
            await asyncio.sleep(2.0)

            body = (await p.js("document.body.innerText.replace(/\\s+/g,' ')")) or ""
            if not await p.js("!!document.querySelector('#violationsForm')"):
                return None                                  # không có form → coi như chưa đăng nhập

            mq = QUOTA_RE.search(body)
            q_left = int(mq.group(1)) if mq else None
            authed = ("Xác thực VNeTraffic thành công" in body) or (q_left is not None)

            if not authed:
                return None
            if q_left == 0:
                # KHÔNG gửi tra cứu để khỏi đốt lượt
                return {"status": "quota", "rows": [], "quota_remaining": 0,
                        "text": "Hết lượt tra cứu hôm nay (0/3) — không gửi tra cứu để tiết kiệm lượt"}

            captcha_key = await p.js("""(() => {
                const m = document.documentElement.innerHTML.match(/recaptcha\\/api2\\/anchor\\?[^"']*?k=([\\w-]{20,})/);
                return m ? m[1] : null;
            })()""") or RECAPTCHA_KEY
            token = await p.js("grecaptcha.execute(%s,{action:'submit'})" % json.dumps(captcha_key))
            if not token:
                return {"status": "parse_error", "rows": [], "quota_remaining": q_left,
                        "text": "không lấy được token reCAPTCHA"}

            raw = await p.js("""(async () => {
                const f = document.querySelector('#violationsForm');
                f.querySelector('[name=vehicle_type]').value = 'car';
                f.querySelector('[name=plate_number]').value = %s;
                const g = f.querySelector('[name=g-recaptcha-response]');
                if (g) g.value = %s;
                const r = await fetch(f.action, {method:'POST', body:new FormData(f),
                    headers:{'X-Requested-With':'XMLHttpRequest'}});
                return await r.text();
            })()""" % (json.dumps(PLATE_INPUT), json.dumps(token)))
            try:
                data = json.loads(raw or "{}")
            except Exception:
                return {"status": "parse_error", "rows": [], "quota_remaining": q_left,
                        "text": (raw or "")[:400]}
            qrem = data.get("quotaRemaining")
            if qrem is None:
                qrem = q_left

            if data.get("needVneAuth"):
                return {"status": "need_login", "rows": [], "quota_remaining": qrem,
                        "text": data.get("message") or "cần xác thực VNeTraffic mức 2"}
            if not data.get("status"):
                msg = data.get("message") or ""
                alt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", data.get("resultHtml") or "")).strip()
                blob = f"{msg} {alt}"
                if any(k in blob.lower() for k in ("lượt", "vượt quá", "hết")):
                    return {"status": "quota", "rows": [], "quota_remaining": qrem,
                            "text": (msg or alt)[:300]}
                return {"status": "parse_error", "rows": [], "quota_remaining": qrem,
                        "text": (msg or alt or raw or "")[:400]}

            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", data.get("resultHtml") or "")).strip()
            cards = parse_cards(text)
            if cards:
                return {"status": "ok", "rows": cards, "quota_remaining": qrem, "text": text[:400]}
            if any(k in text for k in ("Không tìm thấy", "không có dữ liệu", "Không có vi phạm")):
                return {"status": "no_violation", "rows": [], "quota_remaining": qrem, "text": text[:300]}
            return {"status": "parse_error", "rows": [], "quota_remaining": qrem,
                    "text": text[:800] or (raw or "")[:400]}
    finally:
        try:
            async with websockets.connect(browser_ws, max_size=None, open_timeout=10) as bws2:
                await CDP(bws2).call("Target.closeTarget", targetId=tid)
        except Exception:
            pass


async def scrape() -> dict:
    # 1) trình duyệt profile bền (nạp cookie đã lưu)
    try:
        main_port = ensure_browser()
    except Exception as e:
        return {"status": "browser_error", "rows": [], "quota_remaining": None,
                "text": f"{type(e).__name__}: {e}"}
    res = await lookup_on(main_port, inject=True)

    # 2) nếu trình duyệt chính chưa đăng nhập → thử trình duyệt khác đang mở
    if res is None:
        for port in _other_ports():
            try:
                res = await lookup_on(port, inject=False)
            except Exception:
                res = None
            if res is not None:
                break

    if res is None:
        res = {"status": "need_login", "rows": [], "quota_remaining": None,
               "text": "Không có trình duyệt nào đang đăng nhập VNeTraffic (cần đăng nhập lại)"}
    return res


def main():
    try:
        res = asyncio.run(scrape())
    except Exception as e:
        res = {"status": "browser_error", "rows": [], "quota_remaining": None,
               "text": f"{type(e).__name__}: {e}"}
    print(json.dumps(res, ensure_ascii=False, indent=1))
    # quota/need_login là tình huống bình thường (không phải lỗi) → rc=0 để không báo động oan
    return 0 if res.get("status") in ("ok", "no_violation", "quota", "need_login") else 1


if __name__ == "__main__":
    sys.exit(main())
