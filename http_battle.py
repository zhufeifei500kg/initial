#!/usr/bin/env python3
"""HTTP 直连抢场器 v3：多账号并行 + 浏览器驻留 + 页面 fetch 发射。

背景（2026-10-19 实测）：
- 纯 urllib/curl 提交 order/submit 会被 WAF 按 TLS 指纹拦截（伪造"验证码非法校验"）；
  页面内 fetch 稳定成功。故 submit 走驻留页面 fetch，其余（验证码、查场）走 urllib。
- 双账号模式：账号1/2 各自独立浏览器上下文（登录态、验证码、订单互不干扰），
  非重叠分场并行抢——两边都能中，可同时抢到两块场地。
- 注意：两笔订单的 1 分钟支付窗口会同时开始。

用法：
  # 单账号
  /usr/bin/python3 http_battle.py --date 2026-10-22 --time 07:00
  # 双账号同时抢（账号1打4,2,6；账号2打8,12,10）
  /usr/bin/python3 http_battle.py --date 2026-10-22 --time 07:00 --accounts 1,2
"""
import argparse
import itertools
import json
import os
import sys
import threading
import time
import traceback
import queue as queue_mod
from datetime import datetime, timedelta

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)
import importlib.util

spec = importlib.util.spec_from_file_location(
    "sevens", os.path.join(SCRIPT_DIR, "早上七点预约抢场.py"))
sevens = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sevens)

import captcha_solver
from thursday_watcher import send_daxiang, make_sign, APP_KEY

SITE = 38
STATE_FILE = "/tmp/http_battle_state.json"

def load_accounts():
    path = os.environ.get("VENUE_ACCOUNTS_FILE", os.path.join(SCRIPT_DIR, "accounts.json"))
    try:
        with open(path, encoding="utf-8") as account_file:
            configured = json.load(account_file)
    except FileNotFoundError as error:
        raise RuntimeError(
            f"缺少账号配置 {path}；请复制 accounts.example.json 为 accounts.json 并填写本地配置"
        ) from error
    if not isinstance(configured, dict) or not configured:
        raise ValueError(f"账号配置 {path} 必须是非空 JSON 对象")
    accounts = {}
    for account_id, account in configured.items():
        missing = [key for key in ("username", "password", "phone") if not account.get(key)]
        if missing:
            raise ValueError(f"账号 {account_id} 缺少配置：{', '.join(missing)}")
        normalized = dict(account)
        normalized.setdefault("buddy_ids", "")
        normalized.setdefault("label", f"账号{account_id}")
        accounts[str(account_id)] = normalized
    return accounts


ACCOUNTS = load_accounts()
# 双账号默认分场（非重叠；每账号内用 ; 分组 = 每组一个并发线程）。
# 场地优先级：最优 2/3/4/5/8，第二档 6/7/12，第三档 10。
# 账号2（主力）：【2,4】【10,3,6】；账号1：【5,7】【8,12,11】
# 10 号只留给账号2（账号1 队列末尾那份会与账号2 撞车，2026-10-27 去掉）
DUAL_SPLIT = {"1": "3,4,8,12,11", "2": "2,5,6,10,7", "3": "9,10,11,12"}
# 单账号默认分组：【2,4】【3,5】【8,6】【7,12,10】
DEFAULT_GROUPS = "2,4;3,5;8,6;7,12,10"

# 全局（跨账号）：IP 级限流时全部停；硬截止时刻（防风控）
g_abort = threading.Event()
g_deadline_ts = None     # epoch 秒；超过即全线收兵
g_any_hour = False       # True：多档时任一档空闲即可下单单档（任意一小时）
g_dry_run = False        # True：跑到验证码就绪即停，不发 submit（不烧预约配额）
g_dual_mode = False
g_plans = {}        # aid -> 本场该账号的计划队列（补位时用来避开另一账号正在打的场地）
g_acct_states = {}  # aid -> AcctState（判断另一账号是否还在打）      # True：双账号并行（首发落空后的“谁空抢谁”需按奇偶分掉剩余场地）
g_start_ts = None        # epoch 秒：开抢时刻（备胎组等首发落子后开火）
g_quota_per_acct = 0     # 账号级提交总上限（0=不限）。服务端额度只在预约成功时才扣，
                         # 失败的提交不占额度，所以默认不设限，能换场就一直打
prep_q = queue_mod.Queue()


def log(msg):
    print(f"[{time.strftime('%m-%d %H:%M:%S')}] {msg}", flush=True)


def court_sort_key(name):
    """补位时的场地优先级：最优 2/3/4/5/8 → 次选 6/7/12 → 其余按号升序。"""
    try:
        n = int(str(name).replace("号", ""))
    except ValueError:
        return (9, 0)
    if n in (2, 3, 4, 5, 8):
        return (0, n)
    if n in (6, 7, 12):
        return (1, n)
    return (2, n)


OCCUP_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "occupancy")
_STATUS_TEXT = {"1": "可约", "2": "不可约", "4": "已占"}


def dump_occupancy(date, data, tag, note="", mark_hours=(), mine=()):
    # mine: {(场地名, 时段)} —— 我方本账号本轮抢到的组合，单元格加 ★ 前缀便于区分自己人

    """全馆占用快照：宽表（行=时段，列=场地），CSV + 日志里各打一份明细。
    状态口径：1=可约、2=不可约、4=已占（已被订单占住），其它值原样输出。
    取状态必须用 space[str(timeId)]，space["spaceTime"] 恒为 null。"""
    os.makedirs(OCCUP_DIR, exist_ok=True)
    hours = sorted(((str(t.get("beginTime"))[:5], t["id"]) for t in (data.get("spaceTimeInfo") or [])),
                   key=lambda x: x[0])
    spaces = (data.get("reservationDateSpaceInfo") or {}).get(date) or []

    def name(s):
        return str(s.get("spaceName", ""))

    def cell_text(s, tid, h):
        st = str(((s.get(str(tid)) or {}).get("reservationStatus")) or "")
        txt = _STATUS_TEXT.get(st, st or "?")
        return ("★" + txt) if (name(s), h) in mine else txt

    path = os.path.join(OCCUP_DIR, f"{date}_{time.strftime('%H%M%S')}_{tag}.csv")
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"# {date} 采集 {time.strftime('%Y-%m-%d %H:%M:%S')} {note}"
                f" 口径：可约=1 已占=4 不可约=2\n")
        f.write("时段," + ",".join(name(s) for s in spaces) + ",可约数\n")
        for h, tid in hours:
            vals = [cell_text(s, tid, h) for s in spaces]
            star = "*" if h in mark_hours else ""
            f.write(f"{h}{star}," + ",".join(vals) + f",{vals.count('可约')}\n")

    # 日志里打同样的表（行=时段，列=场地），贴 mark_hours 的档位加 *
    # 对齐必须按「终端显示宽度」补空格：f"{v:>4}" 数的是字符数，
    # "18:00 "*6 与 "时段  "4 起点就差 2 列，"★3" 又比 "可约" 窄 1 列，
    # 2026-11-21 因此把 5号 的 3 读成了 6号（CSV 本身是对的）。
    def _dw(t):
        import unicodedata
        return sum(2 if unicodedata.east_asian_width(c) in ("W", "F", "A") else 1 for c in str(t))

    def _rpad(t, w):
        # 右对齐：短值（"3"）和长值（"不可约"）都落在同一列尾，不会挤占相邻列
        t = str(t)
        return " " * max(0, w - _dw(t)) + t

    COL = 7          # "不可约" 显示宽 6，列宽必须 ≥ 6+1
    head = _rpad("时段", 7) + "".join(_rpad(name(s), COL) for s in spaces) + "  可约"
    lines = [f"全馆快照 {os.path.basename(path)}（{len(spaces)}块场地×{len(hours)}档）", head]
    for h, tid in hours:
        vals = [cell_text(s, tid, h) for s in spaces]
        star = "*" if h in mark_hours else " "
        lines.append(_rpad(f"{h}{star}", 7) + "".join(_rpad(v, COL) for v in vals)
                     + f"  {vals.count('可约'):>2}")
    for ln in lines:
        log(ln)
    # 只留最近 30 天的快照
    try:
        cutoff = time.time() - 30 * 86400
        for fn in os.listdir(OCCUP_DIR):
            fp = os.path.join(OCCUP_DIR, fn)
            if os.path.isfile(fp) and os.path.getmtime(fp) < cutoff:
                os.remove(fp)
    except Exception:
        pass
    return path


def snapshot_worker(settings, date, offset=6.0, mark_hours=(), mine_fn=None, venue_site_id=None):
    """T0+offset 秒采集一次全馆占用快照。
    独立线程、只烧 1 次 day/info（不进 captcha 限频桶），不碰抢场关键路径；
    用 account 1 的会话读，只读不受并发提交影响。"""
    try:
        target = (g_start_ts or time.time()) + offset
        while time.time() < target - 0.05:
            time.sleep(0.02)
        data = day_info(settings, date, retries=2, timeout=6, gap=0.4,
                        venue_site_id=venue_site_id)
        actual = time.time() - (g_start_ts or time.time())
        try:
            mine = mine_fn() if mine_fn else ()
        except Exception:
            mine = ()
        dump_occupancy(date, data, f"T0+{offset:g}s",
                       note=f"实际采集 T0+{actual:.2f}s", mark_hours=mark_hours, mine=mine)
    except Exception as e:
        log(f"T0 快照失败：{str(e)[:70]}")


def day_info(settings, date, retries=3, timeout=15, gap=1.0, venue_site_id=None):
    # venue_site_id: 不传则用主馆 SITE=38；副馆传 39（2026-11-18 新增，向后兼容）
    _vid = SITE if venue_site_id is None else venue_site_id
    for i in range(retries):
        try:
            body = captcha_solver.api_get(
                "/api/reservation/day/info",
                {"venueSiteId": _vid, "searchDate": date}, settings, timeout=timeout)
        except Exception as e:
            log(f"day/info 网络异常 {str(e)[:60]}，重试 {i+1}/{retries}")
            time.sleep(gap)
            continue
        code = body.get("code") if isinstance(body, dict) else None
        data = body.get("data") if isinstance(body, dict) else None
        if code == 200 and isinstance(data, dict):
            return data
        log(f"day/info 异常 code={code} msg={str(body.get('message') if isinstance(body, dict) else body)[:60]}，重试 {i+1}/{retries}")
        time.sleep(gap)
    raise RuntimeError("day/info failed")


def find_slot(data, date, hours, blind=False):
    """多档版：
    - 默认（连场）：要求场地在所有档位都空闲，返回 {名称: [(sid, tid), ...]}
    - blind=True（放号战盲打）：不看 reservationStatus，场地在数据里即返回条目。
      放号瞬间本地数据可能旧/未刷出，空闲判断交给服务端裁决。
    - g_any_hour=True（任意一小时）：返回每块场地的首个空闲档（按 hours 顺序优先）
    """
    if isinstance(hours, str):
        hours = [hours]
    tids = []
    for h in hours:
        tid = None
        for t in data.get("spaceTimeInfo") or []:
            if str(t.get("beginTime", "")).startswith(h):
                tid = t["id"]
                break
        if tid is None:
            raise RuntimeError(f"no timeId for {h}")
        tids.append(tid)
    spaces = (data.get("reservationDateSpaceInfo") or {}).get(date) or []
    free = {}
    for s in spaces:
        name = str(s.get("spaceName", ""))
        if g_any_hour:
            # 任一档空闲即可：取首个空闲档（优先 hours[0]）
            for tid in tids:
                cell = s.get(str(tid)) or {}
                if str(cell.get("reservationStatus")) == "1":
                    free[name] = [(s.get("spaceId") or s.get("id"), tid)]
                    break
        else:
            entries = []
            for tid in tids:
                cell = s.get(str(tid)) or {}
                if not blind and str(cell.get("reservationStatus")) != "1":
                    entries = None
                    break
                entries.append((s.get("spaceId") or s.get("id"), tid))
            if entries:
                free[name] = entries
    return free


EVID_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captcha_evidence")
_EVID_PRUNED = [False]
_EVID_SEQ = itertools.count(1)


def _evidence_prefix():
    """本次解票的取证前缀；目录保留 7 天，进程内只清理一次。

    2026-11-03：生产路径原本不留任何证据，早上 3 连 6111 事后无法定位是哪张图、
    点偏了哪个字。开启后每张票约 50KB（boxed+raw+json），单轮最多 10 张。
    """
    if not _EVID_PRUNED[0]:
        _EVID_PRUNED[0] = True
        try:
            os.makedirs(EVID_DIR, exist_ok=True)
            now = time.time()
            for fn in os.listdir(EVID_DIR):
                fp = os.path.join(EVID_DIR, fn)
                if now - os.path.getmtime(fp) > 7 * 86400:
                    os.remove(fp)
        except Exception:
            pass
    # 双账号同毫秒解票时前缀会撞，加一个进程内自增序号
    return os.path.join(EVID_DIR,
                        f"{time.strftime('%m%d_%H%M%S')}_{int(time.time() * 1000) % 1000}"
                        f"_{next(_EVID_SEQ):02d}")


def _log_verdict(prefix, ok, err):
    """把「这批取证图对应哪次裁决」记一行，事后按前缀 join 图与结果。"""
    try:
        with open(os.path.join(EVID_DIR, "verdicts.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"prefix": os.path.basename(prefix), "ok": ok, "err": err,
                                "ts": time.strftime("%F %T")}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def solve_captcha(settings, rounds=1, attempts=2):
    """解一张票：每轮固定 2 次 API（get+check），预算可控。
    attempts=2（2026-11-03 演练定案）：首发失败后补一张新票，最多 4 次调用/场地。
    当晚实测 14 张：1 张首发 6111、补票立刻通过（累计 14/14）；而 attempts=1 时
    队列只有一块场地的账号（如账号2 只打 6号）一次 OCR 失手就整号收兵。
    单场地上限仍是 4 次，没回到 11-03 早上 8 次烧穿的局面。
    rounds：外层重试轮数，每次都是全新的 2 次调用。

    两轮之间不再 sleep(1)：2026-10-27 实测（失败后立即 get 3/3 通过、等 1s 也 3/3 通过），
    识别失败后的 get 不会被「重复提交」挡；真撞上「重复提交」时 captcha_solver 内部
    自带 1.2s 退避（只在真正报错时才睡）。开火窗口里这 1s 就是一次补发的机会。

    rounds=1（2026-11-03 定案）：这里**只能有一层重试**。11-01 把 rounds 提到 3 时漏看了
    外层已经有 tries=2，两层叠乘最多 6 张票 = 12 次调用，直接击穿本地桶和服务器 IP 红线
    （约 10 次/分钟）。11-03 实证：账号 1 三轮 6111 烧 6 次 + 外层第 2 次再用 2 次 = 8 次，
    把 IP 配额吃光，另一账号的补位票全被「次数超出限制」挡死。
    重试只保留在外层（每块场地最多 2 张票 = 4 次调用）。

    历史备注 rounds=3（2026-11-01 复盘）：10-31 两号第 1 轮同时 6111，各烧 6.1s 才进第 2 轮，
    窗口被吃掉 10s。多给一轮的代价很低 —— 每次都是全新 get+check，且真撞限频时
    fail-fast 直接返回 None，不会白睡。"""
    for i in range(rounds):
        t0 = time.time()
        prefix = _evidence_prefix()
        try:
            rep, coords, verification = captcha_solver.solve_and_check(
                settings, verbose=False, attempts=attempts, debug_prefix=prefix)
            log(f"  captcha round {i+1} OK ({time.time()-t0:.1f}s)")
            _log_verdict(prefix, True, "")
            return rep, verification
        except Exception as e:
            msg = str(e)
            _log_verdict(prefix, False, msg[:160])
            log(f"  captcha round {i+1} fail ({time.time()-t0:.1f}s): {msg[:200]}")
            if "次数超出限制" in msg:
                # 本地令牌桶 fail-fast 或服务端真限流：再等也没用，直接交回上层
                return None, None
    return None, None


def build_fields(date, week_start, space_entries, token, phone,
                 buddy_ids, verification, cap_token, pin):
    oj = json.dumps([{"spaceId": sid, "timeId": tid} for sid, tid in space_entries],
                    separators=(",", ":"))
    return {
        "venueSiteId": SITE, "reservationDate": date, "weekStartDate": week_start,
        "reservationOrderJson": oj, "phone": phone, "buddyIds": buddy_ids,
        "token": token, "totalAmt": 15, "orderPrice": 15, "orderPin": pin,
        "captchaVerification": verification, "captchaToken": cap_token,
    }


def sign_fields(fields):
    ts = int(time.time() * 1000)
    sign = make_sign(ts, "/api/reservation/order/submit",
                     {k: v for k, v in fields.items() if v not in (None, "")})
    return ts, sign


# ---------- 页面内 JS ----------

INIT_BATTLE_JS = """
() => { window.__battleResult = {}; return true; }
"""

FIRE_JS = """
(args) => {
  const body = new URLSearchParams(args.fields).toString();
  const ctl = new AbortController();
  setTimeout(() => ctl.abort(), 15000);   // 与业务侧 15s 结果等待对齐
  fetch('/venue-server/api/reservation/order/submit', {
    method: 'POST',
    headers: {
      'app-key': args.appkey,
      'timestamp': String(args.ts),
      'sign': args.sign,
      'cgAuthorization': localStorage.getItem('dataSix'),
      'Content-Type': 'application/x-www-form-urlencoded',
    },
    body: body,
    credentials: 'include',
    signal: ctl.signal,
  }).then(r => r.json())
    .then(j => { window.__battleResult[args.key] = j; })
    .catch(e => { window.__battleResult[args.key] =
      {code: -1, message: 'fetch error: ' + String(e)}; });
  return true;
}
"""

POLL_JS = "() => window.__battleResult || {}"

# ---------- 每账号状态 ----------

class AcctState:
    def __init__(self, acct_id, cfg):
        self.id = acct_id
        self.cfg = cfg
        self.lock = threading.Lock()
        self.stop = threading.Event()      # 该账号成功/被阻即停
        self.submits = 0
        self.submits_by_gid = {}             # gid -> 本线程已用提交次数（首发/备胎各自独立上限）
        self.cond = threading.Condition()
        self.results = {}                   # (gid, seq) -> 提交结果（同一个 gid 可能发多次）
        self.trade_no = None
        self.pin = None
        self.pre_solved = None               # 兼容旧字段（不再使用）
        self.cap_cache = None                # (captchaToken, verification, solved_ts) 战斗中可复用缓存（未提交过）
        self.di_lock = threading.Lock()      # 同账号两线程串行化 day/info（并发会撞服务端"重复提交"）
        self.cap_lock = threading.Lock()     # 同账号两线程串行化解票：避免两线程同时抢 65s 限频额度
        self.last_cap_ts = 0.0               # 本账号最近一次 captcha/check 完成时刻（备胎避让用）
        self.first_done = threading.Event()  # 首发组已拿到结果（备胎组据此决定是否补枪）
        self.di_cache = None                 # (ts, data) 短 TTL 缓存
        self.snapshot = None                 # 待命期抓的 day/info 快照（T0 实时查询失败时兑底）
        self.cap_retries = 0                 # 本账号「验证码被拒 → 重解再试」的次数（上限 2）
        self.token_retries = 0               # token 类报错的补打次数（上限 1）
        self.di_last_ok = None               # 最近一次成功的 day/info（含 spaceId/timeId/token），
                                             # 07:00 抢场时 day/info 大概率打不通，靠它盲打

    def me(self, gid=None):
        base = f"[{self.cfg['label']}]"
        return f"{base}[G{gid}]" if gid else base


def wait_day_info(settings, date, max_wait=20, timeout=2.0):
    """放号瞬间 day/info 可能 250（未放号）/网络抖动：短暂重试而非退出。
    开火期用 2s 短超时 + 0.15s 间隔反复猛试：2026-10-23 07:00 实测 15s 超时×2
    会把首发拖到 T0+16s、第二个线程 T0+33s，直接错过整场。"""
    last = None
    t_end = time.time() + max_wait
    while time.time() < t_end:
        try:
            return day_info(settings, date, retries=1, timeout=timeout)
        except RuntimeError as e:
            last = e
            time.sleep(0.15)
    raise last


def day_info_shared(acct, settings, date, max_wait=3.0, retries=None, timeout=None,
                    stale_ok=0.8):
    """同账号多线程共享的 day/info：加锁串行化避免并发"重复提交"，
    stale_ok 秒内的结果直接复用（首枪给 12s：T-8s 预取的 token 直接拿来发射，
    07:00:00 站点拥塞时这一下能省 1.3-3s）。"""
    with acct.di_lock:
        cached = acct.di_cache
        if cached and time.time() - cached[0] < stale_ok:
            # 10-27 07:00 复盘：T-6s 刷的快照是「未放号」数据（day/info 对目标日仍报
            # 「最多只能查看2天后」），07:00 后若命中这个缓存，find_slot 只会返回空表，
            # 首发整块场地被跳过、直接空枪。这里同样不能等「已经过了 T0」才判废：
            # 线程在 T-5s 就取参数，取到的必然是 T0 前的空数据，所以比 T0 早一律作废。
            if g_start_ts and cached[0] < g_start_ts:
                cached = None
            else:
                return cached[1]
        if retries is None:
            data = wait_day_info(settings, date, max_wait=max_wait)
        else:
            # 首枪专用：只打一发 + 短超时，拿不到立刻回退，绝不在 T0 上耗秒
            data = day_info(settings, date, retries=retries,
                            timeout=timeout or 1.0, gap=0.05)
        if data:
            acct.di_cache = (time.time(), data)
            acct.di_last_ok = (time.time(), data)
        return data


def group_worker(acct, gid, courts, settings, date, hour, week_start,
                 max_submits, max_submits_backup=2):
    captcha_solver.set_account(acct.id)   # captcha 限频按账号分桶
    me = acct.me(gid)
    cond = acct.cond
    hours = [hour] if isinstance(hour, str) else hour
    slots = "+".join(hours)
    courts = list(courts)   # 可变副本：验证码被拒时把场次塞回队首重试
    first_shot = True   # 首抢盲打：07:00 整默认场地全空直接发射；首枪之后恢复查占用（数据已真实）
    try:
        # 放号会把 T0 之前解出的验证码票全部作废（10-25 07:00:04 / 10-27 07:00:00 实测：
        # 票 check 通过、提交却一律「验证码没有通过」；同一天白天同流程都能过）。
        # 所以线程即使被提前叫醒，也要等到 T0 才开始取票——宁可晚 1-2s，
        # 也不拿一把废票去打第一枪。T0 前那 12s 只用来预热字形模板。
        while g_start_ts and time.time() < g_start_ts:
            if acct.stop.is_set() or g_abort.is_set():
                return
            if g_deadline_ts and time.time() > g_deadline_ts:
                return
            time.sleep(0.01)

        def resolve(name, prefetched=None):
            """取下单 token 并判定这块场地能不能打。
            prefetched：首枪并行预取到的 day/info 结果（None 表示没取到/未预取）。
            返回 (token, entries)：entries=None 表示已被占/不在 day/info 返回中，调用方换下一块。"""
            t_di = time.time()
            data = None
            # 首枪盲打：07:00 默认全场可约，不看本地 reservationStatus（放号瞬间数据可能旧/未刷出），
            # 空闲与否交服务端裁决；拿不到就用 T0 后真实取到的 day/info 兜底。
            try:
                if first_shot and name == courts[0]:
                    if prefetched is not None:
                        data = prefetched    # 与解票并行取到的，直接复用，不再占关键路径
                    else:
                        # 并行预取失败（T0 瞬间 250/超时）→ 现场补一次，仍失败就走快照盲打
                        data = day_info_shared(acct, settings, date, retries=1, timeout=2.0)
                else:
                    data = day_info_shared(acct, settings, date, max_wait=3.0)
            except Exception as e:
                log(f"{me} 实时 day/info 失败（{str(e)[:60]}），改走 T0 后快照盲打")
            token = data.get("token") if data else None
            free = {}
            if data:
                try:
                    free = find_slot(data, date, hour, blind=first_shot)
                except RuntimeError as e:
                    log(f"{me} {name} 时段映射失败（{e}），跳过")
                    return token, None
            if name not in free and not g_abort.is_set():
                # 先分清两种「不在可约列表」：
                #  a) day/info 里根本没有这块场地（放号瞬间接口没刷出/250）→ 盲打，交服务端裁决
                #  b) day/info 明确标了已被占 → 立刻换下一块，不拿验证码票去撞死场
                listed = set()
                if data:
                    try:
                        listed = set(find_slot(data, date, hour, blind=True))
                    except RuntimeError:
                        listed = set()
                if name in listed:
                    log(f"{me} {name} 已被占，换下一块（不烧验证码票）")
                    return token, None
                # 盲打兜底链：最近一次成功的 day/info（10-25 07:00 教训：T-6s 快照是
                # 「未放号」空数据，一旦 T0 后接口打不通就会把整张单跳过 —— 宁可让服务端裁决）
                cand, cts = acct.di_last_ok or (0, None)
                if cand and not (g_start_ts and cts and cts < g_start_ts):
                    try:
                        cand_free = find_slot(cand, date, hour, blind=True)
                    except RuntimeError:
                        cand_free = {}
                    if name in cand_free:
                        free = cand_free
                        token = token or cand.get("token")
                        log(f"{me} {name} 实时 day/info 未刷出，改用 T0 后快照盲打")
            log(f"{me} 下单参数就绪（day/info 耗时 {time.time()-t_di:.2f}s）")
            if name not in free:
                log(f"{me} {name} 不可打（无数据/连场不满足），跳过")
                return token, None
            return token, free[name]


        expand_count = 0   # 补位查询次数上限 3：队列打完现查空场；补来的也被占可再补，
                           # 最多 3 次（每次多一个 day/info，约 0.3~2s，不会打爆接口）

        def try_expand():
            """首发落空后：不再死守队列顺序，改为「谁空抢谁」——把此刻仍空余的场地补进队尾。
            2026-11-01 定案：10-29 / 10-31 两次失败都是"队列里剩下的全被占、别处还有空场"，
            只按预设顺序打等于把机会让掉。连场口径 = 所有档位都空闲才算空。"""
            nonlocal expand_count
            if first_shot or expand_count >= 3 or acct.stop.is_set() or g_abort.is_set():
                return False
            expand_count += 1
            free_all = set()
            # T0 高峰 day/info 会超时：11-02 账号1 就是 3s 预算用完直接收兵（07:00:18
            # urlopen timeout → 07:00:19 failed），而同一时刻账号2 的查询要 2s 才回来。
            # 这里给 2 轮、单轮 6s/4s（wait_day_info 内部本来就会小步重试），别一次抖动就放弃。
            got = False
            for rnd, budget in enumerate((6.0, 4.0), 1):
                try:
                    d_now = day_info_shared(acct, settings, date, max_wait=budget)
                    free_all = set(find_slot(d_now, date, hour))
                    got = True
                    break
                except Exception as e:
                    log(f"{me} 补位查询第{rnd}轮失败（{str(e)[:50]}）")
                    if rnd < 2:
                        time.sleep(0.2)
            if not got:
                return False   # 队列此时已空，由 while 收尾统一打一条「收兵」日志
            extra = [c for c in sorted(free_all, key=court_sort_key) if c not in courts]
            if extra and g_dual_mode:
                # 双账号：先避开另一账号正在打的场地（账号1 掉到补位时别去抢账号2 的号），
                # 再按奇偶分掉剩下的，避免两号撞同一块白烧两张票。
                # 2026-11-01 离线演练实测：不排除会直接选中对方的目标场地。
                busy = set()
                for oid, o in g_acct_states.items():
                    if oid == acct.id or o.trade_no or o.stop.is_set():
                        continue
                    busy |= set(g_plans.get(oid) or [])
                if busy:
                    extra = [c for c in extra if c not in busy]
                extra = [c for i, c in enumerate(extra)
                         if i % 2 == (0 if acct.id == "1" else 1)]
            if extra:
                log(f"{me} 首发未成，改打当前空余场地：{extra}")
                courts.extend(extra)
                return True
            if free_all:
                log(f"{me} 补位查询：没有能打的空位（空闲 {sorted(free_all)} 已在队列或归另一账号）")
            else:
                log(f"{me} 补位查询：此刻全馆没有可连场的空位")
            return False

        # 用 while 而非 for：补位是往队尾追加，队列打完时先补位再接着打（for 做不到边打边加
        # 而不拖慢最后一块场地 —— 原写法要在打最后一块之前先查 day/info，白搭 0.3~2s）
        idx = 0
        # 条件里的 try_expand：队列打完时现查还有哪些场地空着，补进来继续打；补不到就收兵
        while idx < len(courts) or try_expand():
            name = courts[idx]
            idx += 1
            if acct.stop.is_set() or g_abort.is_set():
                return
            if g_deadline_ts and time.time() > g_deadline_ts:
                log(f"{me} 到达放弃时刻，收兵")
                return
            # 0) 备胎组：等首发把票校验完再动手（同账号紧挨着的 get 会被服务端「重复提交」
            #    保护拒掉，data 为空 → 解出来必然 6111；2026-10-24 09:02 演练复现）。
            #    而且要留够 captcha 预算（全局 10 次/65s）：首发两张票已用 4 次，
            #    剩不足 4 次就让位给首发的补救，不抢额度。
            if gid > 1:
                # 关键约束（2026-10-24 07:00 复盘）：同一账号任何时刻只能有【一张】
                # 验证码在飞 —— 两线程各自 check 一张票会互相顶掉校验状态，四枪全废。
                # 所以备胎不再与首发同时开火，而是等首发落子（拿到提交返回）后再取新票。
                log(f"{me} 备胎待命：等首发落子后再开火（同账号只允许一张票在飞）")
                acct.first_done.wait(timeout=15)
                if acct.stop.is_set() or g_abort.is_set() or acct.trade_no:
                    log(f"{me} 首发已得手/已停，备胎组不开枪（配额已到手）")
                    return
                # 首发提交返回后还要再等 0.5s：10-25 07:00 首发的提交在服务端排队 6s，
                # 备胎在这 6s 里发 captcha 请求疑似把首发的校验状态顶掉了（首发被拒「验证码没有通过」）。
                time.sleep(0.5)
                while time.time() < acct.last_cap_ts + 1.3:
                    if acct.stop.is_set() or g_abort.is_set():
                        return
                    time.sleep(0.05)
                left = captcha_solver.cap_remaining_both()
                if left < 4:
                    log(f"{me} captcha 预算只剩 {left} 次，备胎组不开枪（留给首发补救）")
                    return
                log(f"{me} 首发已落子未成，备胎现取新票开火（剩余 captcha {left} 次）")

            # 1) 换场阶段先判占用（首枪除外）：已被占的场地直接跳过，不烧验证码票。
            #    2026-10-27 10:13 真实演练实测：服务端验证码额度只够每账号 ~5 张/分钟，
            #    一张票必须花在真能打的场上，否则第 4~5 块场地会因为没票而整块错过。
            pre_token = None
            pre_entries = None
            if not first_shot:
                pre_token, pre_entries = resolve(name)
                if pre_entries is None:
                    continue

            # 2) 验证码：T0 现场解，不预解、不抢跑。
            #    10-20 抢到那次的打法原样保留：07:00:00 get→solve→check，07:00:01 提交。
            #    T0 之前解出来的票在放号后一律作废（10-25 / 10-27 各实测一次），
            #    所以这里只认「本次开火现场解的票」和「同一轮开火里被占跳过时留存的票」。
            #
            # B) 首枪把 day/info 与解票并行：day/info 实测 0.31~2.35s，解票 0.7~6s，
            #    原先两者串行（10-31 累计 T0+12.4s 才发射），并行后关键路径只取二者的较大值。
            #    token 不稳定（每次 day/info 都会变），所以这个请求省不掉，只能挪到后台。
            di_box = {}
            di_thread = None
            if first_shot:
                def _prefetch_di():
                    t0 = time.time()
                    try:
                        d = wait_day_info(settings, date, max_wait=3.0, timeout=1.5)
                        di_box["data"] = d
                        with acct.di_lock:
                            acct.di_cache = (time.time(), d)
                            acct.di_last_ok = (time.time(), d)
                        log(f"{me} day/info 预取完成（{time.time()-t0:.2f}s，与解票并行）")
                    except Exception as e:
                        log(f"{me} day/info 预取失败（{time.time()-t0:.2f}s）：{str(e)[:60]}")
                        di_box["err"] = e
                di_thread = threading.Thread(target=_prefetch_di, daemon=True)
                di_thread.start()
                # C) 双账号错峰：两号不要同一毫秒挤验证码接口（10-31 两号同时 6111 各烧 6.1s）
                if acct.id != "1":
                    time.sleep(0.3)
            CAP_TTL = 25   # 抓图→提交校验的票龄上限（真实口径：25s 内有效；get 后 40s 仍能 check）
            cap_token = None
            verification = None
            solved_at = None
            fetched_at = None
            with acct.lock:
                # 被占跳过的场次留下的票还很新鲜，同一次开火内可以复用
                cache = acct.cap_cache
                acct.cap_cache = None
            if cache:
                cap_token, verification, solved_at, fetched_at = cache
                age = time.time() - fetched_at
                if age > CAP_TTL:
                    log(f"{me} 缓存验证码票龄 {age:.0f}s（超有效线），弃用")
                    cap_token = None
                    verification = None
                    solved_at = None
                    fetched_at = None
                else:
                    log(f"{me} {name} 复用未消耗验证码（票龄 {age:.0f}s）")
            if not verification:
                # 本地令牌桶按账号 8 次/65s，一张票 = get+check = 2 次 → 满打满算 4 张票。
                # 预算不够时别挂上去排队：acquire 会等到 12s 上限再报「次数超出限制」，
                # 白耗开火窗口（2026-11-01 复核 --max-submits 5 与桶容量的关系）。
                left = captcha_solver.cap_remaining_both()
                if left < 2:
                    log(f"{me} captcha 预算只剩 {left} 次（不足一张票），本线程收兵")
                    return
            # 现解（含重解）：最多 2 轮，每轮解出后立刻验票龄。
            # 硬规则：解出即超线就丢弃并跳过，绝不发射废票（废票会吃掉每日 2 次配额）
            tries = 0
            while not verification and tries < 2:
                # 每张票 2 次调用，余额不足就别开新票（11-03：配额是两号共享的 IP 资源）
                if captcha_solver.cap_remaining_both() < 2:
                    log(f"{me} captcha 余额不足一张票，停止重解")
                    break
                tries += 1
                log(f"{me} {name} 现解验证码（第{tries}次）…")
                # 同账号串行解票：另一线程已在校验码接口排队时不要抢额度
                with acct.cap_lock:
                    rep, verification = solve_captcha(settings, rounds=1, attempts=2)
                if not verification:
                    log(f"{me} 验证码未解出（第{tries}次）")
                    continue
                cap_token = rep["token"]
                solved_at = time.time()
                fetched_at = rep.get("_fetched_at") or solved_at
                age = time.time() - fetched_at
                if age > CAP_TTL:
                    log(f"{me} 解出时票龄已 {age:.0f}s（超 {CAP_TTL}s），弃用（第{tries}次）")
                    cap_token = None
                    verification = None
                    solved_at = None
                    fetched_at = None
                    continue
            if not verification:
                log(f"{me} 验证码未就绪，跳过 {name}（不烧配额）")
                continue
            # 3) 首枪：解完票再取 token（T0 上解票最稳，token 只差 0.2s）；
            #    换场：上面已经查好，直接用，省一次请求也省一张票。
            if first_shot:
                if di_thread is not None:
                    di_thread.join(timeout=2.0)   # 解票一般 1~6s，这里基本无需等待
                token, space_entries = resolve(name, prefetched=di_box.get("data"))
            else:
                token, space_entries = pre_token, pre_entries
            if space_entries is None:
                log(f"{me} {name} 不在 day/info 返回中，跳过（验证码留存待复用）")
                # 未提交：验证码不标记消耗，留存缓存供下一场地复用（真实解题时刻）
                if verification and solved_at:
                    with acct.lock:
                        if not acct.cap_cache:
                            acct.cap_cache = (cap_token, verification, solved_at, fetched_at)
                continue

            # 4) 该线程提交预算（首发/备胎各自计数，互不影响）
            with acct.lock:
                if acct.stop.is_set() or g_abort.is_set():
                    return
                lim = max_submits if gid == 1 else max_submits_backup
                used = acct.submits_by_gid.get(gid, 0)
                if used >= lim:
                    log(f"{me} 本线程提交次数已达上限 {lim}，收兵")
                    return
                # 账号级总闸（默认关闭）：只有预约成功才扣额度，失败不扣，
                # 所以默认 0=不限；需要时用 --quota-per-acct 手动收紧
                if g_quota_per_acct and acct.submits >= g_quota_per_acct:
                    # 只收这条线程，不 stop 账号：另一条线程可能正有一发在飞
                    log(f"{me} 本账号已提交 {acct.submits} 次（服务端上限 {g_quota_per_acct}），"
                        f"本线程收兵")
                    return
                acct.submits_by_gid[gid] = used + 1
                acct.submits += 1
                nth = used + 1
            fields = build_fields(date, week_start, space_entries, token,
                                  acct.cfg["phone"], acct.cfg["buddy_ids"],
                                  verification, cap_token, acct.pin)
            ts, sign = sign_fields(fields)
            slots = "+".join(h for h in ([hour] if isinstance(hour, str) else hour))
            first_shot = False   # 首枪已发射，后续换场恢复严格查占用
            # 4) 发射闸门：票/day-info 都提前备好（T-4.5s 起），提交卡在 T0 才发出去
            gate = g_start_ts or 0.0
            while time.time() < gate and not acct.stop.is_set() and not g_abort.is_set():
                time.sleep(0.004)
            log(f"{me} 第{nth}次提交（页面fetch发射）：{name} {slots} id={space_entries[0][0]}"
                f"　[解票→发射 {int((time.time() - (solved_at or time.time())) * 1000)}ms]")
            if g_dry_run:
                log(f"{me} [dry-run] 验证码链路已到发射位（{name} {slots}），跳过真实提交")
                return
            with cond:
                acct.results[(gid, nth)] = None
            # key 必须带序号：单组模式下 gid 恒为 1，只用 a{id}g{gid} 的话
            # fire_loop 的 fired 集合会把第 2、3 发当成重复直接丢掉（永远发不出去）。
            prep_q.put({"key": f"a{acct.id}g{gid}s{nth}", "gid": gid, "seq": nth,
                        "fields": fields,
                        "ts": ts, "sign": sign, "page": acct.id})
            with cond:
                # 15s 内拿不到结果就弃掉这一发、换队列里的下一块场地继续试。
                # 超过 15s 的返回已经没意义（支付窗口就 1 分钟），而且继续拖着会把后面
                # 的场地一起耗死；fetch 侧 AbortController 也是 15s，两头对齐。
                deadline = time.time() + 15
                while acct.results.get((gid, nth)) is None and time.time() < deadline:
                    cond.wait(timeout=0.5)
                result = acct.results.get((gid, nth))
            if result is None:
                log(f"{me} {name} 提交 15s 未返回结果，弃掉这一发，改打队列里的下一块场地")
                continue
            code = result.get("code")
            msg = str(result.get("message"))[:80]
            log(f"{me} {name} 提交返回 code={code} msg={msg}")
            if gid == 1:
                acct.first_done.set()   # 首发已落子：备胎组此时才允许开枪
            if code == 200:
                trade_no = (result.get("data") or {}).get("tradeNo")
                acct.trade_no = trade_no
                log(f"{me} ✅ 抢到！{name} {date} {slots} tradeNo={trade_no}")
                acct.stop.set()
                for i in range(3):
                    try:
                        send_daxiang(
                            f"🏸 抢到场地！（{acct.cfg['label']}）\n"
                            f"{date} {slots} {name} 主馆羽毛球\n"
                            f"订单号:{trade_no}\n⚠️ 支付窗口仅1分钟，立刻支付！({i+1}/3)")
                    except Exception as e:
                        log(f"{me} notify fail: {e}")
                    if i < 2:
                        time.sleep(20)
                return
            if "未支付" in msg:
                log(f"{me} 存在未支付订单，该账号停止")
                acct.stop.set()
                send_daxiang(f"⛔ {acct.cfg['label']} 抢场中止：存在未支付的订单，请处理")
                return
            if "每天只能预约" in msg:
                # 额度按【目标日】+【预约成功】计算：该账号对这一天已经订满 2 小时
                # （失败提交不扣），说明已经抢到过了，换场次也没用 → 停号并告警。
                log(f"{me} 该账号对 {date} 的额度已用尽（{msg}），停止")
                acct.stop.set()
                send_daxiang(f"⛔ {acct.cfg['label']} 今日预约次数已用尽（{msg}），停止")
                return
            if "验证码" in msg:
                # 账本级刹车：放号后约 20s 才抢完，允许补 2 次（每次 2 个 captcha 槽），
                # 但整账号最多 2 次 —— 2026-10-24 07:00 连续重解把额度烧穿，
                # 触发「次数超出限制」后排队 40s+，整个窗口全废。
                with acct.lock:
                    acct.cap_retries += 1
                    cnt = acct.cap_retries
                if cnt <= 2 and not acct.stop.is_set() and not g_abort.is_set():
                    log(f"{me} 验证码被拒（本账号第{cnt}/2次补解），重解后重试同一块场 {name}")
                    with acct.lock:
                        courts.insert(0, name)
                    continue
                log(f"{me} 验证码被拒且本账号补解次数已用尽，放弃 {name}")
                continue
            if ("非法" in msg) or ("登录" in msg) or ("token" in msg.lower()):
                # T0 用的是 T-9s 预取的 token，万一服务端判它过期，立刻重新拉一份再打
                with acct.lock:
                    acct.token_retries += 1
                    tn = acct.token_retries
                if tn <= 1 and not acct.stop.is_set() and not g_abort.is_set():
                    log(f"{me} token 类报错（{msg}），强制重拉 day/info 后补打 {name}")
                    acct.di_cache = None          # 绕过缓存，下次现取
                    with acct.lock:
                        courts.insert(0, name)
                    continue
                log(f"{me} token 类报错且已补打过，放弃 {name}")
                continue
            if code in (408, 508):
                log(f"{me} IP 级限流 code={code}，全部账号停止")
                g_abort.set()
                return
            # 其它失败：换下一块场地（队列打完时由 while 条件里的补位接手）
        log(f"{me} 队列打完且没有可补的空场，收兵")
    except Exception as e:
        log(f"{me} 异常退出: {e}")
        log("  " + " | ".join(l.strip() for l in traceback.format_exc().strip().split("\n")[-6:]))
    finally:
        if gid == 1:
            acct.first_done.set()   # 无论成功/失败/异常，都要放开备胎组（否则它会干等到放弃时刻）


# ---------- 发射线程：驱动各账号页面发射 + 回收结果 ----------

def fire_loop(pages, accts, workers):
    fired = set()
    while any(w.is_alive() for w in workers) and not g_abort.is_set():
        try:
            while True:
                item = prep_q.get_nowait()
                if item["key"] not in fired:
                    page = pages[item["page"]]
                    page.evaluate(FIRE_JS, {
                        "fields": item["fields"], "ts": item["ts"],
                        "sign": item["sign"], "appkey": APP_KEY,
                        "key": item["key"]})
                    fired.add(item["key"])
                    log(f"已发射 {item['key']}")
        except queue_mod.Empty:
            pass
        for acct in accts.values():
            try:
                results = pages[acct.id].evaluate(POLL_JS)
            except Exception as e:
                log(f"poll {acct.id} 异常: {e}")
                continue
            for key, res in (results or {}).items():
                if key in fired:
                    # key 格式 a{acct}g{gid}s{seq}
                    gid_s, _, seq_s = key.split("g")[-1].partition("s")
                    try:
                        gid, seq = int(gid_s), int(seq_s)
                    except ValueError:
                        continue
                    with acct.cond:
                        if acct.results.get((gid, seq)) is None:
                            acct.results[(gid, seq)] = res
                            acct.cond.notify_all()
        time.sleep(0.1)
    # 收尾：再收一轮
    for acct in accts.values():
        try:
            results = pages[acct.id].evaluate(POLL_JS)
            for key, res in (results or {}).items():
                gid_s, _, seq_s = key.split("g")[-1].partition("s")
                try:
                    gid, seq = int(gid_s), int(seq_s)
                except ValueError:
                    continue
                with acct.cond:
                    if acct.results.get((gid, seq)) is None:
                        acct.results[(gid, seq)] = res
                        acct.cond.notify_all()
        except Exception:
            pass


def parse_groups(spec, courts):
    if ";" in spec or ("," in spec and not spec.isdigit()):
        return [[f"{c}号" for c in g.split(",") if c.strip()]
                for g in spec.split(";") if g.strip()]
    if spec.isdigit():
        n = int(spec)
        return [courts[i::n] for i in range(n)]
    raise ValueError(f"分组格式不合法: {spec}")


def main():
    global g_deadline_ts, g_any_hour, g_dry_run, g_start_ts, g_dual_mode
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--time", default="07:00",
                    help="时段：单档 '20:00' 或连场 '20:00,21:00'（同一场地连续多小时）")
    ap.add_argument("--accounts", default="2",
                    help="账号选择：'1'、'2' 或 '1,2'（双账号同时抢）")
    ap.add_argument("--any-hour", action="store_true",
                    help="多档时任一档空闲即下单单档（如 8-10 任意一小时）；缺省为严格连场")
    ap.add_argument("--at", default=None, help="开抢时刻 HH:MM（登录后静默待命，零请求防风控）")
    ap.add_argument("--until", default=None,
                    help="放弃时刻 HH:MM（默认 at+2min；防风控硬止损）")
    ap.add_argument("--courts", default="4,2,6,8,12,10",
                    help="单账号模式场地列表")
    ap.add_argument("--groups", default=DEFAULT_GROUPS,
                    help="单账号模式分组规格 '4,2,6;8,12,10'；纯数字 N 轮流分组")
    ap.add_argument("--time-acct1", default=None,
                    help="双账号模式账号1时段（如 '13:00,14:00'=13-15点连场；缺省同 --time）")
    ap.add_argument("--time-acct2", default=None,
                    help="双账号模式账号2时段（如 '14:00,15:00'=14-16点连场；缺省同 --time）")
    ap.add_argument("--courts-acct1", default=None,
                    help="双账号模式账号1分组（默认 '5,7;8,12,10'，; 分组=每小组一线程）")
    ap.add_argument("--courts-acct2", default=None,
                    help="双账号模式账号2分组（默认 '2,4;3,6'）")
    ap.add_argument("--dry-run", action="store_true",
                    help="演练：验证码就绪后不真提交（不消耗每日 2 次预约配额）")
    ap.add_argument("--max-submits", type=int, default=None,
                    help="（兼容旧参数）同时覆盖首发/备胎线程上限；不传则用下面两个独立上限")
    ap.add_argument("--max-submits-primary", type=int, default=3,
                    help="首发线程（T0 线程）每账号提交次数上限，默认 3")
    ap.add_argument("--max-submits-backup", type=int, default=2,
                    help="备胎线程（等首发落子后开火）每账号提交次数上限，默认 2")
    ap.add_argument("--single-group", action="store_true",
                    help="每账号只起一条线程、按顺序打完所有场地（对齐 10-20 抢到那次的打法）")
    ap.add_argument("--quota-per-acct", type=int, default=0,
                    help="账号级提交总上限（0=不限）。服务端只在【预约成功】时扣额度"
                         "（每账号每目标日 2 小时），失败提交不扣，所以默认不限制")
    ap.add_argument("--headful", action="store_true", help="有头模式调试")
    args = ap.parse_args()

    hours = [h.strip() for h in args.time.split(",") if h.strip()]
    # 双账号分时段：账号各自小时档列表（缺省回落到 --time）
    hours_map = {"1": hours, "2": hours}
    for _aid, _opt in (("1", args.time_acct1), ("2", args.time_acct2)):
        if _opt:
            hours_map[_aid] = [h.strip() for h in _opt.split(",") if h.strip()]
    if args.time_acct1 or args.time_acct2:
        log(f"分时段模式：账号1={hours_map['1']} 账号2={hours_map['2']}")
    g_any_hour = args.any_hour
    g_dry_run = args.dry_run

    # 开抢/放弃时刻
    now = datetime.now()
    if args.at:
        start_at = now.replace(hour=int(args.at[:2]), minute=int(args.at[3:5]),
                               second=0, microsecond=0)
    else:
        start_at = now
    if args.until:
        deadline = now.replace(hour=int(args.until[:2]), minute=int(args.until[3:5]),
                               second=0, microsecond=0)
    elif args.at:
        deadline = start_at + timedelta(minutes=2)
    else:
        deadline = now + timedelta(minutes=30)
    g_deadline_ts = deadline.timestamp()
    # 首发线程 T0 开火；备胎线程等首发落子（约 T+6s）再取新票开火
    g_start_ts = start_at.timestamp()
    global g_quota_per_acct
    g_quota_per_acct = args.quota_per_acct
    # captcha 限频排队最多 12s：放号后约 20s 才抢完，排十几秒队值得等；
    # 超过 12s 就 fail-fast 换场/停号，别把整个窗口耗在队列里
    captcha_solver.CAP_MAX_WAIT = 12.0
    # captcha 单请求超时收到 1.6s：T0 服务端最拥塞，8s 超时会让一张票把整条线程拖死 10s+。
    # 2026-10-27 11:15 真实演练实测：get 挂到 2.5s 才超时，补解 0.5s，首枪被推到 T0+3.5s。
    # 正常 get 只需 0.15~0.25s，1.6s 足够；挂住时能在 T0+2.1s 补发，而不是 T0+3.5s。
    captcha_solver.CAP_HTTP_TIMEOUT = 1.6
    primary_lim = args.max_submits or args.max_submits_primary
    backup_lim = args.max_submits or args.max_submits_backup
    lim_desc = (f"单组单线程，每账号最多提交 {primary_lim} 次（被占跳过不消耗次数）"
                if args.single_group else
                f"首发上限 {primary_lim} 次 / 备胎上限 {backup_lim} 次（备胎等首发落子后再开火）")
    log(f"目标 {args.date} {hours} 开抢={start_at:%H:%M:%S} 放弃={deadline:%H:%M:%S} {lim_desc}")

    acct_ids = [a.strip() for a in args.accounts.split(",") if a.strip()]
    for a in acct_ids:
        if a not in ACCOUNTS:
            ap.error(f"未知账号 {a}（可选 1 / 2）")

    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome",
                                     headless=not args.headful)

        accts, pages, settings_map = {}, {}, {}
        for aid in acct_ids:
            cfg = ACCOUNTS[aid]
            # 2026-10-28 定案：登录不再"一次失败整场退出"。
            # 每账号最多试 3 次（每次全新 context，避免脏 session），
            # 全挂才告警 + 跳过该账号，另一账号照常抢。
            page = settings = pin = None
            for attempt in range(1, 4):
                context = browser.new_context()
                page = context.new_page()
                context.add_init_script(sevens.INIT_SCRIPT)
                log(f"登录账号{aid}：{cfg['label']}（第{attempt}/3次）…")
                try:
                    sevens.cas_login(page, cfg["username"], cfg["password"], SITE)
                    settings = sevens.browser_session(page)
                    if not settings.get("cgauthorization"):
                        raise RuntimeError("无 dataSix（未登录成功）")
                    pin = page.evaluate("""
                    () => {
                      const root = document.querySelector('.fullHeight');
                      const walk = n => !n ? [] : [n, ...(n.$children || []).flatMap(walk)];
                      const vm = walk(root.__vue__).find(n => n.$options && n.$options.name === 'reservationStepOne');
                      return vm ? String(vm.commonMethods.keySetPassword('356,428')) : null;
                    }
                    """)
                    if not pin:
                        raise RuntimeError("orderPin 获取失败")
                    page.evaluate(INIT_BATTLE_JS)
                    break
                except Exception as e:
                    log(f"账号{aid} 第{attempt}/3次登录失败：{str(e)[:160]}")
                    page = settings = pin = None
                    try:
                        context.close()
                    except Exception:
                        pass
                    if attempt < 3:
                        time.sleep(3)
            if not pin:
                log(f"账号{aid} 登录连续 3 次失败，跳过该账号（另一账号继续）")
                try:
                    send_daxiang(
                        f"⚠️ 抢场告警：{cfg['label']} 登录连续 3 次失败，"
                        f"该账号本轮不参与，请尽快手动检查。")
                except Exception as e:
                    log(f"告警发送失败：{str(e)[:120]}")
                continue
            accts[aid] = AcctState(aid, cfg)
            accts[aid].pin = pin
            pages[aid] = page
            settings_map[aid] = settings
            log(f"账号{aid} 就绪（{cfg['label']}）orderPin={pin[:10]}…")

        if not accts:
            log("所有账号登录失败，本轮结束")
            try:
                send_daxiang("⛔ 抢场告警：两个账号都登录失败，本轮完全没抢。请手动处理。")
            except Exception:
                pass
            return
        single_mode = (len(acct_ids) == 1)
        if len(accts) < len(acct_ids):
            log(f"本轮可用账号 {sorted(accts)}（原计划 {acct_ids}），继续抢")
        acct_ids = [a for a in acct_ids if a in accts]

        # 备份凭据快照（首个账号，供监控/调试）
        try:
            aid0 = acct_ids[0]
            with open(STATE_FILE, "w") as f:
                json.dump({"settings": settings_map[aid0],
                           "order_pin": accts[aid0].pin,
                           "account": {"username": ACCOUNTS[aid0]["username"],
                                       "phone": ACCOUNTS[aid0]["phone"],
                                       "buddy_ids": ACCOUNTS[aid0]["buddy_ids"],
                                       "label": ACCOUNTS[aid0]["label"]}},
                          f, ensure_ascii=False)
        except Exception:
            pass

        # 统一分组计划：双账号每账号 ; 分组（每组一线程），单账号 parse_groups。
        # 并发线程数 = 分组数（不预解，每线程 T0 现场取票）
        plan = {}
        if not single_mode:
            for aid in acct_ids:
                cspec = (args.courts_acct1 if aid == "1" else args.courts_acct2) or \
                    DUAL_SPLIT[aid]
                plan[aid] = [[f"{c}号" for c in g.split(",") if c.strip()]
                             for g in cspec.split(";") if g.strip()]
        else:
            aid = acct_ids[0]
            courts0 = [f"{c}号" for c in args.courts.split(",") if c.strip()]
            plan[aid] = parse_groups(args.groups, courts0)

        g_dual_mode = not single_mode
        g_acct_states.clear()
        g_acct_states.update(accts)
        g_plans.clear()
        for aid in acct_ids:
            g_plans[aid] = [c for g in plan[aid] for c in g]
        # 10-20 抢到那次的阵型：每账号一条线程，按顺序把场地打完（不设备胎、不预解）
        if args.single_group:
            for aid in plan:
                merged = [c for g in plan[aid] for c in g]
                plan[aid] = [merged] if merged else []
            log(f"单组模式：每账号一线程 {plan}")

        # week_start：放号前 day/info 对目标日一律回「查看失败，最多只能查看2天后的预约」，
        # 待命期预取 100% 失败，只剩两次账号 × 两次重试 = 4 次无用请求和噪声日志
        # （2026-11-02 06:52 实证）。直接回落目标日 —— 历史上的提交用
        # weekStartDate == 目标日始终被受理（250 都是「已被占」而非参数错），T0 路径零网络。
        week_start_map = {aid: args.date for aid in acct_ids}

        # 静默待命：开抢前不发业务请求（防风控，零请求）。
        # 【 10-27 定案 · 回到 10-20 抢到那次的打法】07:00:00 才开始解验证码，彻底不预解。
        # 10-20 07:00 的铁证：账号 2 现解后提交，07:00:06 code=200 抢到；
        # 同一秒账号 1 用 T0 前的预解票 →「验证码没有通过」。10-25 / 10-27 又各复现一次，
        # 且 10-27 白天用同一套 get→check→submit 打已占场地 3 次全过验证码 →
        # 放号会把 T0 之前解出的票全部作废。所以不预解、不抢跑，T0 现场解、现场打。
        # 提前 4.5s 起线程只是让 python 线程先就位；线程内部还有一道 T0 门，
        # 到 07:00:00 才开始 get 验证码、取 day/info（见 group_worker）。
        if start_at > datetime.now():
            wait_s = (start_at - datetime.now()).total_seconds() - 4.5
            if wait_s > 0:
                log(f"待命 {wait_s:.0f}s（静默，零请求）…")
                time.sleep(wait_s)
            log(f"预备开抢 {start_at:%H:%M:%S}（线程就位，{start_at:%H:%M:%S} 现场解票 → 提交）")

        workers = []
        if not single_mode:
            # 双账号：非重叠分场，每账号内 ; 分组 → 每组一个并发线程
            c1 = args.courts_acct1 or DUAL_SPLIT["1"]
            c2 = args.courts_acct2 or DUAL_SPLIT["2"]
            for aid in acct_ids:
                cspec = c1 if aid == "1" else c2
                a = accts[aid]
                week_start = week_start_map.get(aid, args.date)
                for gid, courts in enumerate(plan[aid], 1):
                    if not courts:
                        continue
                    t = threading.Thread(target=group_worker,
                                         args=(a, gid, courts, settings_map[aid],
                                               args.date, hours_map[aid], week_start,
                                               primary_lim, backup_lim),
                                         daemon=True)
                    t.start()
                    workers.append(t)
            for aid in acct_ids:
                log(f"账号{aid} 打{plan[aid]}@{'+'.join(hours_map[aid])}，{lim_desc}")
        else:
            aid = acct_ids[0]
            courts = [f"{c}号" for c in args.courts.split(",") if c.strip()]
            a = accts[aid]
            week_start = week_start_map.get(aid, args.date)
            for gid, gcourts in enumerate(plan[aid], 1):
                if not gcourts:
                    continue
                t = threading.Thread(target=group_worker,
                                     args=(a, gid, gcourts, settings_map[aid],
                                           args.date, hours, week_start,
                                           primary_lim, backup_lim),
                                     daemon=True)
                t.start()
                workers.append(t)
            log(f"单账号模式：分组={plan[aid]} {lim_desc}")

        # T0+6s 全馆占用快照（用户要看别人抢场情况）：独立线程，1 次只读请求
        snap_t = threading.Thread(target=snapshot_worker,
                                  args=(settings_map[acct_ids[0]], args.date, 6.0,
                                        sorted({h for aid in acct_ids for h in hours_map[aid]})),
                                  daemon=True)
        snap_t.start()

        fire_loop(pages, accts, workers)
        for t in workers:
            t.join(timeout=90)
        # 快照线程必须在退出前 join：抢场可能 0 秒就收兵（首发被占、dry-run），
        # 不等它的话进程先退、T0+6 那张表永远打不出来。
        snap_t.join(timeout=max(1.0, (g_start_ts or 0) + 15 - time.time()))

        # 汇总
        wins = [(a.cfg["label"], a.trade_no) for a in accts.values() if a.trade_no]
        summary = "、".join(f"{l}({t})" for l, t in wins) if wins else "无"
        stats = " / ".join(f"{a.cfg['label']}提交{a.submits}次" for a in accts.values())
        log(f"结束：{stats} 成功=[{summary}]")
        if len(wins) == 2:
            try:
                send_daxiang(
                    f"🎉 双账号双双得手！\n" +
                    "\n".join(f"{l}: {t}" for l, t in wins) +
                    "\n⚠️ 两笔订单支付窗口同时计时（各1分钟），立刻双开支付！")
            except Exception:
                pass
        browser.close()


if __name__ == "__main__":
    main()
