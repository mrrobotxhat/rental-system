#!/usr/bin/env bash
# Tra cứu phạt nguội CSGT (1 lượt/ngày) rồi đồng bộ vào hệ thống + báo Telegram.
# Chạy bằng cron. Không cần mật khẩu: dùng phiên VNeTraffic đã đăng nhập sẵn
# trong trình duyệt (hết hạn thì fines_sync sẽ nhắc chủ xe đăng nhập lại).
set -u

BASE=/root/rental-system
LOG=$BASE/logs/fines.log
mkdir -p "$BASE/logs"

stamp() { date '+%F %T %Z'; }
echo "=== $(stamp) bắt đầu tra phạt nguội ===" >> "$LOG"

TMP=$(mktemp /tmp/fines_lookup.XXXXXX.json)
if ! python3 "$BASE/tools/csgt_lookup.py" > "$TMP" 2>>"$LOG"; then
  echo "[$(stamp)] tra cứu trả mã lỗi (vẫn thử đồng bộ)" >> "$LOG"
fi

# đọc status + số lượt còn lại để log gọn
STATUS=$(python3 -c "import json,sys;print(json.load(open('$TMP')).get('status'))" 2>/dev/null || echo unknown)
QREM=$(python3 -c "import json;d=json.load(open('$TMP'));q=d.get('quota_remaining');print('' if q is None else f' · còn {q}/3 lượt')" 2>/dev/null || echo '')
echo "[$(stamp)] trạng thái tra cứu: $STATUS$QREM" >> "$LOG"

TOKEN=$(grep -m1 '^TELEGRAM_TOKEN=' "$BASE/.env" | cut -d= -f2- | tr -d '"'"'"' ')
docker exec -i -e TELEGRAM_TOKEN="$TOKEN" rental-app python3 /app/tools/fines_sync.py < "$TMP" >> "$LOG" 2>&1
SYNC_RC=$?
if [ "$SYNC_RC" -ne 0 ]; then
  OWNER=$(grep -m1 '^OWNER_CHAT_IDS=' "$BASE/.env" | cut -d= -f2- | tr -d '"'"'"' ' | cut -d, -f1)
  echo "[$(stamp)] fines_sync lỗi (rc=$SYNC_RC) — báo qua bot Xanh SM" >> "$LOG"
  curl -s -m 20 -o /dev/null -X POST "https://api.telegram.org/bot${TOKEN}/sendMessage" \
    --data-urlencode "chat_id=${OWNER:-123456789}" \
    --data-urlencode "text=⚠️ <b>Tra phạt nguội</b>: bộ đồng bộ trong container không chạy được (trạng thái tra cứu: ${STATUS:-unknown}). Thầy kiểm tra giúp em ạ." \
    --data-urlencode "parse_mode=HTML" 2>>"$LOG"
fi
echo "[$(stamp)] xong" >> "$LOG"
rm -f "$TMP"

# giữ log 60 ngày
find "$BASE/logs" -name 'fines.log' -size +2M -exec truncate -s 500K {} \; 2>/dev/null
