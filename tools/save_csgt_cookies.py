#!/usr/bin/env python3
"""Lưu cookie phiên CSGT/VNeTraffic từ trình duyệt đang đăng nhập vào cookies.json.

Dùng sau khi đăng nhập lại VNeTraffic (qua browser_vault trong trình duyệt của agent):
    python3 /root/rental-system/tools/save_csgt_cookies.py

Sau đó `csgt_lookup.py` sẽ nạp cookie này vào trình duyệt profile bền → không cần
đăng nhập lại cho tới khi phiên hết hạn.
"""
import glob
import json
import os
import sys
import time
import urllib.request

import websockets
import asyncio

BASE_DIR = "/root/rental-system/browser-csgt"
COOKIE_FILE = os.path.join(BASE_DIR, "cookies.json")
PROFILE_GLOB = "/root/.hermes/cache/browser/chromium/*/DevToolsActivePort"
OWN_PORT = int(os.environ.get("CSGT_CDP_PORT", "9444"))
DOMAINS = ("bocongan", "vnetraffic")


def alive(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def candidate_ports() -> list:
    """Các cổng CDP đang sống, ưu tiên trình duyệt của agent (nơi vừa đăng nhập)."""
    out = []
    for f in sorted(glob.glob(PROFILE_GLOB), key=os.path.getmtime, reverse=True):
        try:
            p = int(open(f).read().split()[0])
            if p != OWN_PORT and p not in out and alive(p):
                out.append(p)
        except Exception:
            continue
    if OWN_PORT not in out and alive(OWN_PORT):
        out.append(OWN_PORT)
    return out


class CDP:
    def __init__(self, ws):
        self.ws = ws
        self.n = 0

    async def call(self, method, **params):
        self.n += 1
        mid = self.n
        await self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        while True:
            msg = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=30))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message"))
                return msg.get("result", {})


async def grab(port: int) -> list:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3) as r:
        ws_url = json.load(r)["webSocketDebuggerUrl"]
    async with websockets.connect(ws_url, max_size=None, open_timeout=10) as ws:
        c = CDP(ws)
        res = await c.call("Storage.getCookies")
        ck = res.get("cookies") or []
        if not ck:
            await c.call("Network.enable")
            ck = (await c.call("Network.getAllCookies")).get("cookies") or []
        return ck


def main() -> int:
    ports = candidate_ports()
    if not ports:
        print("Không thấy trình duyệt nào đang mở cổng CDP — hãy đăng nhập VNeTraffic trước.")
        return 1
    for p in ports:
        try:
            ck = asyncio.run(grab(p))
        except Exception as e:
            print(f"  cổng {p}: lỗi {e}")
            continue
        keep = [c for c in ck if any(d in (c.get("domain") or "") for d in DOMAINS)]
        if not keep:
            print(f"  cổng {p}: không có cookie CSGT/VNeTraffic")
            continue
        out = [{k: c.get(k) for k in ("name", "value", "domain", "path", "secure",
                                      "httpOnly", "sameSite", "expires")} for c in keep]
        os.makedirs(BASE_DIR, exist_ok=True)
        with open(COOKIE_FILE, "w", encoding="utf-8") as f:
            json.dump({"saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "port": p,
                       "count": len(out), "cookies": out}, f, ensure_ascii=False)
        os.chmod(COOKIE_FILE, 0o600)
        has_session = any(c["name"] == "cuc_canh_sat_giao_thong_session" for c in out)
        print(f"✓ đã lưu {len(out)} cookie từ cổng {p} vào {COOKIE_FILE} "
              f"(có session CSGT: {'CÓ' if has_session else 'KHÔNG'})")
        return 0 if has_session else 2
    print("Không lấy được cookie — kiểm tra lại trạng thái đăng nhập.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
