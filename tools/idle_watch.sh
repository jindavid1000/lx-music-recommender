#!/bin/sh
# 把“人不在”上报给 lxrec：键鼠空闲超过 IDLE 秒 → 这段时间的播放不计入任何正负信号（需求里的“窗口失焦”）。
#
# 为什么不按字面监测“窗口失焦”：音乐播放器绝大多数时间都在后台，把“失焦”当噪音会让几乎所有收听都不计分。
# 需求的本意是“用户没在注意”，用“键鼠空闲 / 离开电脑”来近似更合理。
#
# 仅 macOS（空闲时间来自 ioreg 的 HIDIdleTime），只依赖 POSIX sh + curl。用法：
#   LXREC_URL=http://127.0.0.1:23340 IDLE=600 INTERVAL=30 ./tools/idle_watch.sh
# 上报带租约（3 × INTERVAL 秒）：本脚本崩掉或被 kill，服务端到期自动恢复计分。
set -u
URL="${LXREC_URL:-http://127.0.0.1:23340}"
IDLE="${IDLE:-600}"
INTERVAL="${INTERVAL:-30}"
KIND="${KIND:-unfocused}"      # lxrec 认得两种：unfocused（失焦 / 人不在）、headphones_off（拔耳机）
TTL=$((INTERVAL * 3))
state=""

idle_seconds() {
  ioreg -c IOHIDSystem 2>/dev/null | awk '/HIDIdleTime/ {print int($NF / 1000000000); exit}'
}

post() {   # post <true|false>；失败时返回非 0
  if curl -sS -m 5 -X POST "$URL/api/noise" -H 'Content-Type: application/json' \
       -d "{\"kind\":\"$KIND\",\"active\":$1,\"ttl_seconds\":$TTL}" >/dev/null 2>&1; then
    return 0
  fi
  echo "lxrec 不可达：$URL（看板服务启动了吗？）" >&2
  return 1
}

command -v ioreg >/dev/null 2>&1 || { echo "本脚本仅支持 macOS（需要 ioreg）" >&2; exit 1; }
command -v curl >/dev/null 2>&1 || { echo "需要 curl" >&2; exit 1; }

cleanup() {                      # 退出前清掉标志；必须显式 exit，否则被信号打断的循环会继续跑、继续续租
  trap - EXIT INT TERM
  [ "$state" = "true" ] && post false
  echo "已退出"
  exit 0
}
trap cleanup EXIT INT TERM

echo "监控键鼠空闲（阈值 ${IDLE}s，每 ${INTERVAL}s 检查一次）→ $URL  [kind=$KIND]"
while :; do
  idle="$(idle_seconds)"
  if [ -n "$idle" ]; then
    if [ "$idle" -ge "$IDLE" ]; then want=true; else want=false; fi
    if [ "$want" != "$state" ]; then
      post "$want" && state="$want" && echo "$(date '+%H:%M:%S')  ${KIND}=${want}（已空闲 ${idle}s）"
    elif [ "$state" = "true" ]; then
      post true || state=""                       # 续约；续不上就回到未知状态，下一轮重试
    fi
  fi
  sleep "$INTERVAL"
done
