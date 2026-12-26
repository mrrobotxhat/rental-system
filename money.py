#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Lõi tính tiền: mô hình ăn chia 50/50 + ngày thuê khoán full ngày.
Tiền tính bằng đồng (int), không dùng float.

Quy tắc:
  Ngày share50 : pool = doanh thu app + doanh thu chạy ngoài  -> chủ 50% / tài xế 50%
  Ngày flat    : tài xế trả giá khoán cố định; doanh thu trong ngày VẪN ghi nhận để thống kê.
                 - FLAT_APP_STILL_SHARED = False (mặc định): tài xế giữ 100% doanh thu ngày khoán
                 - FLAT_APP_STILL_SHARED = True           : doanh thu APP vẫn chia 50/50,
                                                            doanh thu chạy ngoài tài xế giữ
  Tiền sạc     : chia 50/50 khi phát sinh (hiện đang sạc free -> 0đ)
  Phạt nguội   : trừ 100% vào tài xế của ca tương ứng
  Chốt        : đầu tháng, 1 lần
"""
from dataclasses import dataclass, field

FLAT_APP_STILL_SHARED = False   # <-- thầy chốt giúp em: False hay True


@dataclass
class Shift:
    driver: str
    day: str
    app: int = 0            # doanh thu app Xanh SM
    outside: int = 0        # doanh thu chạy ngoài
    km: int = 0


@dataclass
class DayPlan:
    day: str
    day_type: str = "share50"   # share50 | flat | off
    flat_fee: int = 0
    flat_driver: str | None = None


@dataclass
class Settlement:
    driver: str
    gross_shared: int = 0
    driver_share: int = 0
    owner_share: int = 0
    flat_total: int = 0
    flat_kept: int = 0            # doanh thu ngày khoán tài xế được giữ
    charging_total: int = 0
    charging_split: int = 0
    fines_total: int = 0
    paid_total: int = 0

    @property
    def owner_receivable(self) -> int:
        """Số tiền tài xế phải trả chủ xe trong kỳ."""
        return self.owner_share + self.flat_total + self.charging_split + self.fines_total - self.paid_total

    @property
    def driver_net(self) -> int:
        """Thu nhập thực tế tài xế giữ lại sau khi trả chủ xe."""
        return self.driver_share + self.flat_kept


def settle(shifts: list[Shift], plans: dict[str, DayPlan],
           charging: list[dict], fines: list[dict], paid: dict[str, int]) -> dict[str, Settlement]:
    out: dict[str, Settlement] = {}

    def st(name: str) -> Settlement:
        return out.setdefault(name, Settlement(driver=name))

    for s in shifts:
        plan = plans.get(s.day, DayPlan(day=s.day))
        if plan.day_type == "off":
            continue  # xe nghỉ: doanh thu (nếu có) không tính

        if plan.day_type == "flat":
            # tiền khoán do người thuê ngày đó trả
            payer = plan.flat_driver or s.driver
            st(payer).flat_total += plan.flat_fee
            if FLAT_APP_STILL_SHARED:
                gross = s.app
                owner = gross // 2
                st(s.driver).gross_shared += gross
                st(s.driver).owner_share += owner
                st(s.driver).driver_share += gross - owner
                st(s.driver).flat_kept += s.outside      # chạy ngoài tài xế giữ
            else:
                st(s.driver).flat_kept += s.app + s.outside
            continue

        # share50
        gross = s.app + s.outside
        owner = gross // 2
        st(s.driver).gross_shared += gross
        st(s.driver).owner_share += owner
        st(s.driver).driver_share += gross - owner

    for c in charging:
        owner_who = c["driver"]
        st(owner_who).charging_total += c["amount"]
        if c.get("split", True):
            st(owner_who).charging_split += c["amount"] // 2

    for f in fines:
        st(f["driver"]).fines_total += f["amount"]

    for name, amount in paid.items():
        st(name).paid_total += amount

    return out


def fmt(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def main() -> None:
    # ── Dữ liệu mẫu tháng 11/2026 ────────────────────────────────
    plans = {
        # 4 ngày khoán 600k cho tài xế A, 2 ngày khoán 500k cho tài xế B
        "2026-11-03": DayPlan("2026-11-03", "flat", 600_000, "A"),
        "2026-11-10": DayPlan("2026-11-10", "flat", 600_000, "A"),
        "2026-11-17": DayPlan("2026-11-17", "flat", 600_000, "A"),
        "2026-11-24": DayPlan("2026-11-24", "flat", 600_000, "A"),
        "2026-11-07": DayPlan("2026-11-07", "flat", 500_000, "B"),
        "2026-11-21": DayPlan("2026-11-21", "flat", 500_000, "B"),
        "2026-11-30": DayPlan("2026-11-30", "off"),
    }

    # phân công ngày: ngày khoán do đúng người trả tiền khoán chạy; ngày 30 xe nghỉ
    flat_owner = {"03": "A", "10": "A", "17": "A", "24": "A", "07": "B", "21": "B"}
    shifts: list[Shift] = []
    for d in range(1, 31):
        key = f"{d:02d}"
        day = f"2026-11-{key}"
        if plans.get(day, DayPlan(day)).day_type == "off":
            continue
        driver = flat_owner.get(key) or ("A" if d % 2 == 1 else "B")
        if key in flat_owner:      # ngày khoán: chạy cả app + ngoài
            shifts.append(Shift(driver, day, app=520_000, outside=180_000, km=145))
        else:
            base_app = 430_000 if driver == "A" else 395_000
            shifts.append(Shift(driver, day,
                                app=base_app + (d % 4) * 25_000,
                                outside=(120_000 if d % 3 == 0 else (90_000 if d % 5 == 0 else 0)),
                                km=118 + (d % 5) * 9))

    charging = []                      # đang sạc free
    fines = [{"driver": "A", "amount": 5_000_000, "violated_at": "2026-11-12 14:32"}]
    paid = {"A": 3_000_000, "B": 0}     # A đã trả trước 3 triệu trong tháng

    result = settle(shifts, plans, charging, fines, paid)

    print("=" * 78)
    print(f"BẢNG CHỐT THÁNG 11/2026  (chế độ ngày khoán: tài xế giữ 100% doanh thu = {not FLAT_APP_STILL_SHARED})")
    print("=" * 78)
    for name in sorted(result):
        s = result[name]
        print(f"\nTÀI XẾ {name}")
        print(f"  Số ca chạy                       : {sum(1 for x in shifts if x.driver == name)} ca / {sum(x.km for x in shifts if x.driver == name):,} km".replace(",", "."))
        print(f"  Doanh thu thuộc diện chia 50/50  : {fmt(s.gross_shared)} đ")
        print(f"    - tài xế được                 : {fmt(s.driver_share)} đ  (50%)")
        print(f"    - phần chủ xe                 : {fmt(s.owner_share)} đ  (50%)")
        print(f"  Doanh thu ngày khoán tài xế giữ  : {fmt(s.flat_kept)} đ")
        print(f"  Tiền khoán phải trả chủ xe       : {fmt(s.flat_total)} đ")
        print(f"  Tiền sạc (tài xế chịu 50%)       : {fmt(s.charging_split)} đ  (tổng phát sinh {fmt(s.charging_total)} đ)")
        print(f"  Phạt nguội phải chịu             : {fmt(s.fines_total)} đ")
        print(f"  Đã trả trong tháng               : {fmt(s.paid_total)} đ")
        print(f"  ➜ CÒN PHẢI TRẢ CHỦ XE           : {fmt(s.owner_receivable)} đ")
        print(f"  ➜ TÀI XẾ GIỮ ĐƯỢC (gộp)        : {fmt(s.driver_net)} đ")
        print(f"  ➜ THỰC NHẬN SAU KHI TRẢ CHỦ XE  : {fmt(s.driver_net - s.owner_receivable)} đ")

    total_owner = sum(s.owner_receivable + s.paid_total for s in result.values())
    print("\n" + "-" * 78)
    print(f"TỔNG CHỦ XE THU ĐƯỢC THÁNG 11     : {fmt(total_owner)} đ")
    print(f"  trong đó đã nhận                 : {fmt(sum(s.paid_total for s in result.values()))} đ")
    print(f"  còn phải thu                     : {fmt(sum(s.owner_receivable for s in result.values()))} đ")
    print("-" * 78)


if __name__ == "__main__":
    main()
