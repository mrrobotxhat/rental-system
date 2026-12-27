#!/usr/bin/env python3
"""Tạo / đặt lại mật khẩu tài khoản đăng nhập (bảng `users`).

CẦN thiết lập bí mật trước khi dùng trang /admin — vì hệ thống không tạo sẵn
tài khoản nào (không có mật khẩu mặc định).

Chạy trong container `app`:
    docker compose exec app python /app/tools/admin_account.py admin 'MatKhauCuaThay' --role owner
    docker compose exec app python /app/tools/admin_account.py nhaplieu 'MatKhauKhac' --role entry

Đặt lại mật khẩu (ghi đè) cho tài khoản đã có:
    docker compose exec app python /app/tools/admin_account.py admin 'MatKhauMoi'

Kiểm tra nhanh: --username/--password nhận từ argv, KHÔNG lưu ở đâu.
"""
import argparse
import hashlib
import os
import secrets
import sys

import psycopg
from psycopg.rows import dict_row

DSN = os.environ.get("DATABASE_URL") or "postgresql://rental:rental@db:5432/rental"
ROLES = ("owner", "entry", "driver")


def hash_password(pw: str) -> str:
    """Cùng định dạng với app/main.py: scrypt$n$r$p$salt$hash."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${dk.hex()}"


def main() -> int:
    ap = argparse.ArgumentParser(description="Tạo / đặt lại mật khẩu tài khoản (bảng users)")
    ap.add_argument("username", help="tên đăng nhập, VD: admin")
    ap.add_argument("password", help="mật khẩu mới")
    ap.add_argument("--role", choices=ROLES, default=None,
                    help="owner (toàn quyền) | entry (nhập liệu) | driver")
    ap.add_argument("--driver-id", type=int, default=None,
                    help="gắn tài khoản với 1 tài xế (drivers.id)")
    ap.add_argument("--list", action="store_true", help="chỉ liệt kê tài khoản rồi thoát")
    args = ap.parse_args()

    if len(args.password) < 8:
        print("Mật khẩu phải từ 8 ký tự trở lên.", file=sys.stderr)
        return 2

    with psycopg.connect(DSN, row_factory=dict_row, autocommit=True) as conn:
        if args.list:
            for r in conn.execute(
                    "SELECT id, username, role, active, driver_id, last_login_at "
                    "FROM users ORDER BY id").fetchall():
                print(r)
            return 0

        row = conn.execute("SELECT id, role FROM users WHERE username=%s",
                           (args.username,)).fetchone()
        ph = hash_password(args.password)
        if row:
            conn.execute(
                "UPDATE users SET pass_hash=%s, role=COALESCE(%s, role), "
                "driver_id=COALESCE(%s, driver_id), active=TRUE WHERE id=%s",
                (ph, args.role, args.driver_id, row["id"]))
            print(f"✓ Đã đặt lại mật khẩu cho '{args.username}' "
                  f"(role={args.role or row['role']})")
        else:
            conn.execute(
                "INSERT INTO users(username, pass_hash, role, driver_id) VALUES(%s,%s,%s,%s)",
                (args.username, ph, args.role or "owner", args.driver_id))
            print(f"✓ Đã tạo tài khoản '{args.username}' (role={args.role or 'owner'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
