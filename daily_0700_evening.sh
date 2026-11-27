#!/bin/bash
# 每日 07:00 抢场守护（06:50 起手做登录；两类任务按运行日星期分流）
#   · 周四(4) / 周五(5)：抢「两天后的周末下午场」
#       周四 → 周六下午、周五 → 周日下午
#       账号1 抢 14:00-16:00（3号），账号2 抢 15:00-17:00（2号）（2026-11-05 调整）
#   · 其余日子：抢「两天后晚上 20:00-22:00」连场（两账号都是 20:00+21:00）
#
# 编队：每账号单线程（--single-group），按顺序把场地打完，上限 5 次提交
# 验证码：07:00:00 现场解（T0 前解出的票会被放号作废，10-20/10-25/10-27 三次实测）
# 用法：nohup caffeinate -i -s bash daily_0700_evening.sh &
set -u
cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"
LOGF="daily_0700_evening.log"

log() { echo "$(date '+%m-%d %H:%M:%S') $*" >> "$LOGF"; }

# 下一次 06:50 的时间戳：今天还没到就今天，否则明天
# （2026-11-03 曾临时提前到 06:47 留余量，用户要求改回 06:50：两号顺序登录实测
#   112~146s，健康网络下仍有 7 分钟余量）
next_run_ts() {
  local t_today
  t_today=$(date -j -f "%Y-%m-%d %H:%M:%S" "$(date '+%Y-%m-%d') 06:50:00" "+%s")
  if [ "$(date +%s)" -lt "$t_today" ]; then
    echo "$t_today"
  else
    date -j -v+1d -f "%Y-%m-%d %H:%M:%S" "$(date '+%Y-%m-%d') 06:50:00" "+%s"
  fi
}

log "每日抢场守护启动（周四/周五=周末下午场，其余=两天后晚上 20-22）"
while true; do
  TARGET_TS=$(next_run_ts)
  log "下一轮起手：$(date -r "$TARGET_TS" '+%m-%d %H:%M:%S')"
  while [ "$(date +%s)" -lt "$TARGET_TS" ]; do sleep 60; done

  DOW=$(date +%u)                       # 1=周一 … 7=周日
  # 可选：按日期覆盖参与账号（一行 "YYYY-MM-DD 账号列表"），用于给捡漏让出额度
  # 2026-11-27 用户指定：账号1、2 抢周日下午。
  ACCTS="1,2"
  TODAY=$(date '+%Y-%m-%d')
  if [ -f daily_acct_override.conf ]; then
    OV=$(awk -v d="$TODAY" '$1==d {print $2}' daily_acct_override.conf | tail -1)
    [ -n "${OV:-}" ] && ACCTS="$OV"
  fi
  DOW_NAME=$(date '+%a')
  TARGET_DATE=$(date -v+2d '+%Y-%m-%d')
  RETIME=""                             # 仅周末午场启用「空场≤3 块就换时段」

  if [ "$DOW" = "4" ] || [ "$DOW" = "5" ]; then
    MODE="周末下午场"
    # 2026-11-26 用户定：优先抢设定时段；若该时段空场 ≤4 块，
    # 改选 13:00 之后空场 ≥6 块的时段（阈值写在 fast_battle.py 的 RETIME_*）。
    RETIME="--retime-after 13:00"
    A1_TIME="14:00,15:00"               # 14:00-16:00 连场（2-4 点）
    A2_TIME="13:00,14:00"               # 13:00-15:00 连场（2026-11-27 用户改：账号2 抢 1-3 点）
    A1_COURTS="2"                       # 2026-11-27 用户改：账号1 打 2号场
    A2_COURTS="3"                       # 2026-11-27 用户改：账号2 打 3号场
    A3_TIME="15:00,16:00"               # 15:00-17:00 连场（2026-11-13 用户调整）
    A3_COURTS="7"                       # 2026-11-17 用户调整：周末午场账号3 改打 7号（原 4号）
    A4_TIME="16:00,17:00"               # 16:00-18:00 连场（2026-11-25 用户改：账号4 抢 4-6 点）
    A4_COURTS="9"                       # 2026-11-25 用户改：周末午场账号4 打 9号（原 8号）
  else
    MODE="两天后晚上场"
    A1_TIME="20:00,21:00"               # 20:00-22:00 连场
    A2_TIME="20:00,21:00"
    A1_COURTS="1"                       # 2026-11-24 用户调整：周中账号1 改打 1号（原 6号）
    A2_COURTS="2"                       # 2026-11-24 用户调整：周中账号2 改打 2号（原 7号）
    A3_TIME="20:00,21:00"               # 2026-11-13 新增账号3
    A3_COURTS="8"                       # 2026-11-17 用户调整：周中账号3 改打 8号（原 5号）
    A4_TIME="20:00,21:00"               # 2026-11-25 新增账号4
    A4_COURTS="3"
    # 2026-11-17 用户指定：目标日是周五时，账号1 抢 20:00-22:00，账号2/账号3 抢 19:00-21:00
    if [ "$(date -j -f "%Y-%m-%d" "$TARGET_DATE" "+%u")" = "5" ]; then
      A1_TIME="20:00,21:00"             # 20:00-22:00 连场
      A2_TIME="19:00,20:00"             # 19:00-21:00 连场
      A3_TIME="19:00,20:00"             # 19:00-21:00 连场
      A4_TIME="19:00,20:00"             # 19:00-21:00 连场（账号4）
    fi
  fi

  log "===== 起手[${DOW_NAME}]：${MODE} ${TARGET_DATE} 账号=${ACCTS} 账号1=${A1_TIME}/${A1_COURTS} 账号2=${A2_TIME}/${A2_COURTS} 账号4=${A4_TIME}/${A4_COURTS} ====="
  # 引擎开关：fast=快速链路（真实 UA + 页面组件取票，提交前累计约 1.7-1.9s）
  #           old =原链路（http_battle.py，请求被 WAF 拖 5s，实际落库 T0+6s）
  # 回退：ENGINE=old 覆盖，或直接改下一行的默认值
  # 2026-11-10 快速链路修复：票据快照防串图、OCR 兜底、换票重试与全账号提交限频；
  # 已验证 6111 后重试成功，真实提交已占场地返回「已被预约」而非验证码错误。
  # 2026-11-10 晚 用户定案：双账号全部走快速链路（11-10 16:58 双号演练均 200）。
  # 2026-11-25 用户确认改回快速链路：新链路真实提交实测 361ms 成功（10:33 抢 11-26 早 7 点 2号），
  # 证明链路/账号/IP 都正常；旧链路发射后要 10 秒才返回，等于自己往队尾退。
  ENGINE="${ENGINE:-fast}"
  log "引擎=${ENGINE}"
  if [ "$ENGINE" = "fast" ]; then
    # 双账号同一进程、各一条线程、各打各的场地/时段。
    # 提交闸门是模块级全局单例，不需要再加进程级限频。
    "$PYTHON" fast_battle.py \
      --date "${TARGET_DATE}" \
      --hour "${A1_TIME}" \
      --hours-acct1 "${A1_TIME}" \
      --hours-acct2 "${A2_TIME}" \
      --hours-acct3 "${A3_TIME}" \
      --hours-acct4 "${A4_TIME}" \
      --accounts "${ACCTS}" \
      --courts-acct1 "${A1_COURTS}" \
      --courts-acct2 "${A2_COURTS}" \
      --courts-acct3 "${A3_COURTS}" \
      --courts-acct4 "${A4_COURTS}" \
      ${RETIME} \
      --at 07:00 >> "$LOGF" 2>&1
  else
    # 双账号并行：每账号一条线程，各打自己的场地/时段。
    # 不能加 --single-group：单组模式只跑 acct_ids[0]，账号2 会被静默丢弃。
    "$PYTHON" http_battle.py \
      --date "${TARGET_DATE}" \
      --time "${A1_TIME}" \
      --time-acct1 "${A1_TIME}" \
      --time-acct2 "${A2_TIME}" \
      --accounts "${ACCTS}" \
      --courts-acct1 "${A1_COURTS}" \
      --courts-acct2 "${A2_COURTS}" \
      --at 07:00 \
      --until 07:03 \
      --max-submits 3 >> "$LOGF" 2>&1
  fi
  log "===== 本轮结束 rc=$? （${MODE} ${TARGET_DATE}）====="
  # 2026-11-12 用户要求：周末下午场抢完后，账号1 转入捡漏，
  # 蹲目标日下午 14:00-18:00 之间任意一小时的空位（有人退订/未支付释放就抢）。
  # 若抢场已拿到连场，额度已用满，watcher 会收到「每天只能预约2次」并自行退出；
  # 只有抢场失败时才真正有用，所以这里无条件拉起，由脚本自己判断。
  # 2026-11-26 默认关闭：账号1 已停用，且 30s 轮询一路跑到目标日 13:50 请求量过大
  # （11-26 那轮从 07:03 跑到 09:45 共 317 轮）。需要时用 PICKUP=1 手动开启。
  if [ "${PICKUP:-0}" = "1" ] && [ "$MODE" = "周末下午场" ]; then
    sleep 150                                   # 避开 07:00 抢场进程刚释放的 session
    "$PYTHON" pickup_watcher.py --date "${TARGET_DATE}" \
      --targets "14:00;15:00;16:00;17:00" --accounts 1 \
      --interval 30 --until "${TARGET_DATE} 13:50" >> pickup.log 2>&1 &
    log "已启动账号1 捡漏：${TARGET_DATE} 14:00-18:00 任意一小时，截止 13:50"
  fi
  sleep 120
done
