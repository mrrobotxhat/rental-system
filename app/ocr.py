#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Đọc số tiền từ ảnh màn hình app Xanh SM (tài xế chụp).
Chiến lược: phóng to 2x + grayscale + autocontrast, OCR chế độ thưa (psm 11),
rồi lấy số tiền có CỠ CHỮ LỚN NHẤT ở nửa trên ảnh = con số hiển thị chính.
"""
import io
import re
from typing import Optional

import pytesseract
from PIL import Image, ImageOps

MONEY_TOKEN = re.compile(r"^(\d{1,3}(?:[.,]\d{3})+|\d{4,9})\s*(?:đ|d)?$", re.I)
HOURS = re.compile(r"(\d{1,2}[.,]\d{1,2})\s*giờ", re.I)
PCT = re.compile(r"(\d{1,3}(?:[.,]\d)?)\s*%")
NUMBER_ONLY = re.compile(r"\d{1,3}(?:[.,]\d{3})+")


def _prep(img: Image.Image, scale: float = 2.0) -> Image.Image:
    g = ImageOps.autocontrast(ImageOps.grayscale(img))
    w, h = g.size
    return g.resize((int(w * scale), int(h * scale)), Image.LANCZOS)


def _tokens(img: Image.Image, psm: int = 11) -> list[dict]:
    data = pytesseract.image_to_data(img, lang="vie", config=f"--psm {psm}",
                                     output_type=pytesseract.Output.DICT)
    out = []
    for i, txt in enumerate(data["text"]):
        t = (txt or "").strip()
        if not t:
            continue
        out.append({"text": t, "left": data["left"][i], "top": data["top"][i],
                    "w": data["width"][i], "h": data["height"][i]})
    return out


def _money(img: Image.Image, psm: int = 11) -> list[dict]:
    """Trả về các số tiền tìm thấy, kèm chiều cao chữ (để biết số nào là số chính)."""
    found = []
    toks = _tokens(img, psm=psm)
    for i, t in enumerate(toks):
        m = MONEY_TOKEN.match(t["text"])
        if m:
            digits = re.sub(r"\D", "", m.group(1))
            if len(digits) < 4:
                continue
            found.append({"value": int(digits), "height": t["h"], "top": t["top"],
                          "left": t["left"], "raw": t["text"], "idx": i})
            continue
        # OCR đọc méo ("905474d", "9054/4d") → dùng bộ đọc số khoan dung
        v = _line_money(t["text"])
        if v:
            found.append({"value": v, "height": t["h"], "top": t["top"],
                          "left": t["left"], "raw": t["text"], "idx": i})
    # gộp trường hợp OCR tách rời "434" và ".130đ"
    for i in range(len(toks) - 1):
        a, b = toks[i]["text"], toks[i + 1]["text"]
        if re.fullmatch(r"\d{1,3}", a) and re.fullmatch(r"[.,]\d{3}(đ|d)?", b, re.I):
            digits = re.sub(r"\D", "", a + "|" + b)
            if len(digits) >= 4:
                found.append({"value": int(digits), "height": toks[i]["h"],
                              "top": toks[i]["top"], "left": toks[i]["left"],
                              "raw": a + b, "idx": i})
    # bỏ trùng
    seen, uniq = set(), []
    for f in found:
        key = (f["value"], f["top"] // 10)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(f)
    return uniq


def _pick_main(money: list[dict], img: Image.Image) -> Optional[dict]:
    if not money:
        return None
    upper = [m for m in money if m["top"] < img.height * 0.60] or money
    # số chính của app là số có cỡ chữ lớn nhất; hoà thì lấy số ở trên cùng
    return max(upper, key=lambda m: (m["height"], -m["top"]))


def _deacc(t: str) -> str:
    """Bỏ dấu tiếng Việt để so nhãn khi OCR mất dấu."""
    import unicodedata
    t = t.replace("đ", "d").replace("Đ", "D")
    return "".join(c for c in unicodedata.normalize("NFD", t)
                   if unicodedata.category(c) != "Mn").lower()


_DIGIT_CONF = {"/": "7", "\\": "1", "|": "1", "l": "1", "I": "1", "i": "1", "O": "0", "o": "0",
               "D": "0", "S": "5", "s": "5", "B": "8", "g": "9", "q": "9", "Z": "2", "z": "2", "T": "7"}


def _digitize(t: str) -> str:
    """OCR hay đọc chữ số thành ký tự: 'Sl8.040d' = 518.040, 'S06.366' = 506.366."""
    return "".join(_DIGIT_CONF.get(ch, ch) for ch in t)


def _line_money(line: str, _retry: bool = True):
    """Đọc 1 dòng thành số tiền. Chấp nhận cả trường hợp OCR đọc nhầm dấu
    phân cách ('645./23đ' → 645723, '555.25 1đ' → 555251) và nhầm chữ số thành chữ
    ('Sl8.040d' → 518040)."""
    s0 = (line or "").strip()
    s = s0
    if not s:
        return None
    # bỏ phần ngày tháng (02/12/2026) để không bắt nhầm '2026'
    s = re.sub(r"\d{1,2}/\d{1,2}(?:/\d{2,4})?", " ", s).strip()
    if not s:
        return None
    m = re.fullmatch(r"(\d{1,3}(?:[.,]\d{3})+)\s*(?:d|đ|₫)?", s, re.I)
    if m:
        return int(re.sub(r"\D", "", m.group(1)))
    m = re.fullmatch(r"(\d{3})\D{1,2}(\d{3})\s*(?:d|đ|₫)?", s, re.I)
    if m:
        return int(m.group(1) + m.group(2))
    # số KHÔNG có dấu phân cách — app hiện "905474đ", OCR hay đọc thành "905474d"
    m = re.fullmatch(r"(\d{4,9})\s*(?:d|đ|₫)?", s, re.I)
    if m:
        return int(m.group(1))
    # 1 chữ số bị đọc thành ký tự lạ giữa số: "9054/4d" = 905474 · "3054/4d" = 905474
    m = re.fullmatch(r"(\d{2,4})\s*(\D)\s*(\d{2,3})\s*(?:d|đ|₫)?", s, re.I)
    if m and m.group(2) not in ".,":
        conf = {"/": "7", "\\": "1", "|": "1", "l": "1", "I": "1", "i": "1", "O": "0", "o": "0",
                "D": "0", "S": "5", "s": "5", "B": "8", "g": "9", "q": "9", "Z": "2", "z": "2", "T": "7"}
        d_fix = conf.get(m.group(2))
        if d_fix and len(m.group(1) + m.group(3)) == 5:
            return int(m.group(1) + d_fix + m.group(3))
        if d_fix and len(m.group(1) + m.group(3)) == 6:
            return int(m.group(1) + d_fix + m.group(3))
    # OCR đọc nhầm 1 CHỮ SỐ thành ký tự lạ: "645./23đ" = 645.723 · "5O6.366" = 506.366
    m = re.fullmatch(r"(\d{2,3})\s*[.,]\s*(\D)\s*(\d{2,3})\s*(?:d|đ|₫)?", s, re.I)
    if m:
        conf = {"/": "7", "\\": "1", "l": "1", "|": "1", "I": "1", "i": "1", "O": "0", "o": "0",
                "S": "5", "s": "5", "B": "8", "g": "9", "q": "9", "Z": "2", "z": "2", "T": "7"}
        d_fix = conf.get(m.group(2))
        if d_fix and len(m.group(1) + m.group(3)) == 5:
            return int(m.group(1) + d_fix + m.group(3))
    # thử lại sau khi đổi ký tự nhầm thành chữ số ('Sl8.040d' → '518.040d')
    if _retry:
        _d = _digitize(s0)
        if _d != s0:
            v = _line_money(_d, _retry=False)
            if v:
                return v
    return None


def _money_after(text: str, labels: tuple, within: int = 4):
    """Số tiền nằm ngay SAU nhãn (cùng dòng hoặc trong `within` dòng kế tiếp)."""
    lines = [l.strip() for l in (text or "").splitlines()]
    idx = None
    for i, l in enumerate(lines):
        low = _deacc(l)
        if any(_deacc(lb) in low for lb in labels):
            idx = i
            break
    if idx is None:
        return None
    pool = [lines[idx]] + lines[idx + 1: idx + 1 + within]
    for j, l in enumerate(pool):
        v = _line_money(l)
        if v:
            return v
    return None


def _full_text(img: Image.Image) -> str:
    return pytesseract.image_to_string(img, lang="vie", config="--psm 11")


def _money_multi(img0: Image.Image) -> list[dict]:
    """Gộp kết quả OCR ở nhiều cấu hình — mỗi cấu hình đọc sai một kiểu khác nhau,
    hợp lại thì con số đúng gần như luôn xuất hiện trong danh sách."""
    out, seen = [], set()
    for scale, psm in ((1.0, 11), (2.0, 11), (3.0, 11), (1.0, 6), (2.0, 6), (3.0, 6)):
        try:
            img = _prep(img0, scale)
            if psm != 11:
                img = ImageOps.autocontrast(ImageOps.grayscale(img0))
                w, h = img.size
                img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
            for m in _money(img, psm=psm):
                key = m["value"]
                if key in seen:
                    continue
                seen.add(key)
                out.append(m)
        except Exception:
            continue
    return out


def _anchor_value(toks: list[dict], money: list[dict], label_words: tuple) -> Optional[int]:
    """Tìm số tiền nằm NGAY DƯỚI nhãn (vd “Thu nhập ròng”, “Lịch sử”)."""
    labs = [t for t in toks
            if any(w in (t["text"] or "").lower() for w in label_words)]
    best = None
    for lab in labs:
        for m in money:
            dy = m["top"] - lab["top"]
            if 0 <= dy <= 260 and m.get("left", 0) + m.get("w", 0) > lab["left"] - 250:
                score = (dy, -m["height"])
                if best is None or score < best[0]:
                    best = (score, m["value"])
    return best[1] if best else None


def _band_money(img2: Image.Image, toks: list[dict], words: tuple, window: int) -> list[dict]:
    """OCR lại đúng DẢI chứa nhãn (cắt ảnh rồi phóng to) — cách duy nhất đọc đúng
    số tiêu đề trên ảnh app: OCR cả ảnh hay nhầm 5↔9, cắt dải thì đúng."""
    labs = [t for t in toks if any(w in (t["text"] or "").lower() for w in words)]
    out = []
    for lab in labs[:2]:
        top = max(0, lab["top"] - 20)
        bot = min(img2.height, lab["top"] + window)
        if bot <= top:
            continue
        crop2 = img2.crop((0, top, img2.width, bot))
        for scale in (1.5, 2.0):
            c = crop2.resize((int(crop2.width * scale), int(crop2.height * scale)), Image.LANCZOS)
            for psm in (6, 11):
                try:
                    d = pytesseract.image_to_data(c, lang="vie", config=f"--psm {psm}",
                                                  output_type=pytesseract.Output.DICT)
                except Exception:
                    continue
                for i, txt in enumerate(d["text"]):
                    t = (txt or "").strip()
                    m = MONEY_TOKEN.match(t)
                    if m:
                        dg = re.sub(r"\D", "", m.group(1))
                        if len(dg) < 4:
                            continue
                        out.append({"value": int(dg), "top": d["top"][i], "left": d["left"][i],
                                    "w": d["width"][i], "height": d["height"][i]})
                        continue
                    v = _line_money(t)
                    if v:
                        out.append({"value": v, "top": d["top"][i], "left": d["left"][i],
                                    "w": d["width"][i], "height": d["height"][i]})
    return out


def read_money_candidates(data: bytes) -> list[int]:
    """Danh sách mọi số tiền OCR đọc được (nhiều cấu hình) — dùng để đối chiếu với số tài xế khai."""
    try:
        img0 = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:
        return []
    vals = [m["value"] for m in _money_multi(img0)]
    try:
        img2 = _prep(img0, 2.0)
        toks = _tokens(img2)
        for lab, win in ((("thu nhập ròng", "ròng"), 260), (("lịch", "lich"), 520),
                         (("doanh số",), 200)):
            vals += [b["value"] for b in _band_money(img2, toks, lab, win)]
    except Exception:
        pass
    return vals


def _texts_by_scale(img0: Image.Image, scales=(1.0, 2.0, 3.0)) -> list[tuple]:
    """OCR toàn ảnh ở nhiều cỡ: nhãn “Thu nhập ròng” có lúc chỉ đọc được ở cỡ GỐC
    (phóng to 2x lại mất chữ “ròng”), nên phải thử nhiều cỡ rồi bầu chọn."""
    out = []
    for sc in scales:
        try:
            im = (ImageOps.autocontrast(ImageOps.grayscale(img0)) if sc == 1.0
                  else _prep(img0, sc))
            out.append((sc, im, _full_text(im)))
        except Exception:
            continue
    return out


NET_LABELS = ("thu nhập ròng", "thu nhap rong", "nhập ròng", "nhap rong", "ròng", "rong")
GROSS_LABELS = ("doanh số", "doanh so", "doanh thu chuyến", "doanh thu chuyen")
FLAT_LABELS = ("ròng", "rong", "nhập", "nhap")


def _vote(cands: list[tuple], gross_set: set) -> Optional[int]:
    """cands = [(ưu tiên, giá trị, nguồn)]. Bỏ các số trùng với “Doanh số”,
    rồi chọn số xuất hiện nhiều nguồn nhất; hoà thì lấy nguồn ưu tiên cao nhất."""
    if not cands:
        return None
    pool = [(p, v) for p, v, _ in cands if v not in gross_set]
    if len({v for _, v in pool}) < 1:
        pool = [(p, v) for p, v, _ in cands]
    if not pool:
        return None
    from collections import Counter
    cnt = Counter(v for _, v in pool)
    return sorted(cnt.items(),
                  key=lambda kv: (-kv[1], min(p for p, v in pool if v == kv[0])))[0][0]


def _gross_set(variants: list[tuple], img2: Image.Image, toks2: list[dict]) -> set:
    vals = set()
    for _, _, txt in variants:
        v = _money_after(txt, GROSS_LABELS, within=2)
        if v:
            vals.add(v)
    try:
        for b in _band_money(img2, toks2, ("doanh số", "doanh so"), 220):
            vals.add(b["value"])
    except Exception:
        pass
    return vals


def read_income(data: bytes) -> dict:
    """Ảnh 1: Thu nhập ròng + doanh số + chỉ số.

    Số tiền lấy bằng cách NEO THEO NHÃN ở NHIỀU CỠ ẢNH (“Thu nhập ròng”), có đối
    chiếu loại trừ số của “Doanh số” — nếu không, app có số Doanh số to hơn nên
    rất dễ đọc nhầm (đã xảy ra với ca #85: đọc ra 1.257.000 thay vì 905.474).
    """
    img0 = Image.open(io.BytesIO(data)).convert("RGB")
    img = _prep(img0, 2.0)
    toks = _tokens(img)
    money = _money_multi(img0)
    main = _pick_main(money, img)
    variants = _texts_by_scale(img0)
    gross_set = _gross_set(variants, img, toks)

    cands = []            # (ưu tiên, giá trị, nguồn) — ưu tiên nhỏ = đáng tin hơn
    for prio, (sc, im, txt) in enumerate(variants):
        v = _money_after(txt, NET_LABELS, within=3)
        if v:
            cands.append((prio, v, f"nhan@{sc}"))
    try:
        for b in _band_money(img, toks, FLAT_LABELS, 260):
            cands.append((1, b["value"], "band2x"))
    except Exception:
        pass
    anch = _anchor_value(toks, money, FLAT_LABELS)
    if anch:
        cands.append((2, anch, "anchor2x"))

    net_val = _vote(cands, gross_set if len({v for _, v, _ in cands if v not in gross_set}) else set())
    if net_val is None:
        for prio, (sc, im, txt) in enumerate(variants):
            v = _money_after(txt, NET_LABELS, within=6)
            if v:
                net_val = v
                break
    if net_val is None:
        # cuối cùng mới dùng số to nhất, nhưng tránh số của “Doanh số”
        others = [m for m in money if m["value"] not in gross_set]
        pick = _pick_main(others, img) if others else main
        net_val = pick["value"] if pick else None
    text = variants[0][2] if variants else _full_text(img)

    gross = None
    for _, _, txt in variants:
        gross = _money_after(txt, GROSS_LABELS, within=2)
        if gross:
            break
    if not gross:
        gs = [v for v in gross_set if v != net_val]
        gross = gs[0] if gs else None

    hours = HOURS.findall(text)
    pcts = [float(p.replace(",", ".")) for p in PCT.findall(text)]
    return {
        "net": net_val,
        "gross": gross,
        "online_hours": float(hours[0].replace(",", ".")) if hours else None,
        "operating_hours": float(hours[1].replace(",", ".")) if len(hours) > 1 else None,
        "accept_rate": pcts[0] if pcts else None,
        "complete_rate": pcts[1] if len(pcts) > 1 else None,
        "cancel_rate": pcts[2] if len(pcts) > 2 else None,
        "candidates": [m["value"] for m in money][:8],
        "raw": text[:1500],
    }


def read_bonus(data: bytes) -> dict:
    """Ảnh 2: Thưởng. Số thưởng THỰC NHẬN nằm ở mục “Lịch sử” (không phải
    “Tổng thưởng dự kiến” ở trên cùng) → neo theo nhãn “Lịch sử”."""
    img0 = Image.open(io.BytesIO(data)).convert("RGB")
    img = _prep(img0, 2.0)
    toks = _tokens(img)
    money = _money_multi(img0)
    main = _pick_main(money, img)
    text0 = _full_text(img)
    bonus_val = _money_after(text0, ("lịch sử", "lich su", "lch s", "lịch s"), 6)
    # dải “Lịch sử”: bên trái là doanh số, bên phải là thưởng thực nhận
    band = _band_money(img, toks, ("lịch", "lich"), 520)
    if bonus_val is not None:
        band = []
    if band:
        right = sorted(band, key=lambda b: b.get("left", 0))
        bonus_val = right[-1]["value"]
    if bonus_val is None:
        bonus_val = _anchor_value(toks, money, ("lịch sử",))
    if bonus_val is None:
        bonus_val = main["value"] if main else None
    text = _full_text(img)
    program = None
    for line in text.splitlines():
        low = line.lower()
        if "mùa" in low or "thưởng" in low or "ưu đãi" in low:
            program = line.strip()[:60]
            break
    return {
        "bonus": bonus_val,
        "program": program,
        "candidates": [m["value"] for m in money][:8],
        "raw": text[:1500],
    }
