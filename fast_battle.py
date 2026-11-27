#!/usr/bin/env python3
"""快速抢场链路（独立脚本，暂不替换 http_battle.py）。

与现有 http_battle.py 的区别（2026-11-06 实测结论）：
1. 浏览器上下文使用**真实 Chrome UA**。Playwright 默认 HeadlessChrome UA 会被前置 WAF
   限速：同一个静态资源 TTFB 5018ms，换真实 UA 后 36ms；提交接口 5100ms → ~100ms。
2. 验证码由**页面自己的组件**取（form.doVerify → VerifyPoints），不再用 urllib。
   真实 UA 下服务端会严格校验验证码归属，urllib 取的票一律 250「验证码非法校验」。
3. 校验串按组件口径：坐标先归一化成 310×155，再
   pointJson    = AES(json, secretKey)
   verification = AES(token + "---" + json, secretKey)
4. 打开验证码后等待 0.4s，check 成功后停留 1s 再提交（2026-11-10 双账号真实首发验证）。
5. 同伴 ID 优先用 ACCOUNTS 里配置的值；配置值不在表单列表里才退回
   userRoleId==3 的第一个。部分同伴可能为非在校状态，不能盲目取列表第一个。

线程模型：每个账号一个独立线程，自己持有 Chromium/context/page，各自取自己的票；
Playwright sync API 不做跨线程调用。账号之间只共享「哪块场地归谁」的纯数据。
"""
import argparse
import base64
import importlib.util
import json
import os
import sys
import threading
import time
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)

import captcha_solver as cs          # noqa: E402
import http_battle as hb            # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36")

DWELL = float(os.environ.get("FAST_DWELL", "0.4"))
CHECK_TO_SUBMIT_DWELL = float(os.environ.get("FAST_CHECK_TO_SUBMIT_DWELL", "1.0"))
# 提交时机（默认不等待）。曾尝试「账号 2/3 最早 T0+4.5s 才提交」，依据是
# 11-21~11-22 的样本里 T0+4.9s 之后发起的提交都 ≤570ms。**该结论已被证伪**：
# 11-25 10:33 探针实测（无并发）提交只要 361ms，说明 5 秒是 07:00 放号瞬间的服务端队列，
# 与发起时刻无关；等到 4.5s 只是让自己晚 2.5 秒进队列。现在默认留空，
# 需要时可用 FAST_SUBMIT_PLATEAU="2:4.5" 重新启用。


def _parse_plateau(spec):
    """\"2:4.5,3:4.5\" → {\"2\": 4.5, \"3\": 4.5}；未列出的账号不受影响。"""
    out = {}
    for part in str(spec).split(","):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip()] = float(v)
    return out


SUBMIT_PLATEAU = _parse_plateau(os.environ.get("FAST_SUBMIT_PLATEAU", ""))
# 服务端验证码限流的文案（2026-11-27 加）：这类失败换票/整页重开都救不了，
# 只能等限流窗口过去。之前被当成「识别错」重试，导致反复撞同一道墙
# （11-27 一个账号在 12号/11号 连撞 3 次，白耗 4.9s + 3 次取码）。
THROTTLE_KEYS = ("次数超出限制", "稍后再操作")
HOURS = []          # 默认目标时段（两个时段即连场）
HOURS_MAP = {}      # 按账号覆盖：{"1": [...], "2": [...]}
ATTEMPTS = int(os.environ.get("FAST_ATTEMPTS", "2"))   # 每块场地最多解几张票（6111 概率约 18%）
# 2026-11-13 用户调整：全局提交闸门从 3 次/分钟提到 8 次/分钟。
# 今早 3 次/分钟被两号互相抢光，导致一个账号的补位提交被排到 T0+64s 才发出。
SUBMIT_LIMIT = min(8, max(1, int(os.environ.get("FAST_SUBMIT_MAX_PER_MIN", "8"))))
LOG_LOCK = threading.Lock()


def log(msg):
    with LOG_LOCK:
        print(f"[{time.strftime('%m-%d %H:%M:%S')}] {msg}", flush=True)


def install_submit_network_probe(page, me):
    """记录 order/submit 的网络层耗时；只监听，不修改请求。"""
    cdp = page.context.new_cdp_session(page)
    cdp.send("Network.enable")
    requests = {}

    def on_request(params):
        request = params.get("request") or {}
        if "/api/reservation/order/submit" not in str(request.get("url") or ""):
            return
        request_id = params["requestId"]
        requests[request_id] = {"sent_ts": params.get("timestamp")}
        log(f"{me} [NET] order/submit 发出")

    def on_response(params):
        request_id = params.get("requestId")
        if request_id not in requests:
            return
        response = params.get("response") or {}
        sent_ts = requests[request_id].get("sent_ts")
        now_ts = params.get("timestamp")
        elapsed = ((now_ts - sent_ts) * 1000
                   if sent_ts is not None and now_ts is not None else None)
        timing = response.get("timing") or {}
        ttfb = timing.get("receiveHeadersStart")
        elapsed_text = f"{elapsed:.1f}ms" if elapsed is not None else "未知"
        ttfb_text = f"{ttfb:.1f}ms" if isinstance(ttfb, (int, float)) and ttfb >= 0 else "未知"
        log(f"{me} [NET] order/submit 响应头 status={response.get('status')} "
            f"protocol={response.get('protocol')} 请求→响应头={elapsed_text} TTFB={ttfb_text}")
        requests[request_id]["response_ts"] = now_ts

    def on_finished(params):
        request_id = params.get("requestId")
        if request_id not in requests:
            return
        sent_ts = requests[request_id].get("sent_ts")
        now_ts = params.get("timestamp")
        total = ((now_ts - sent_ts) * 1000
                 if sent_ts is not None and now_ts is not None else None)
        total_text = f"{total:.1f}ms" if total is not None else "未知"
        log(f"{me} [NET] order/submit 网络完成 total={total_text}")

    def on_failed(params):
        request_id = params.get("requestId")
        if request_id not in requests:
            return
        sent_ts = requests[request_id].get("sent_ts")
        now_ts = params.get("timestamp")
        total = ((now_ts - sent_ts) * 1000
                 if sent_ts is not None and now_ts is not None else None)
        total_text = f"{total:.1f}ms" if total is not None else "未知"
        log(f"{me} [NET] order/submit 网络失败 total={total_text} "
            f"error={params.get('errorText')} canceled={params.get('canceled')}")

    cdp.on("Network.requestWillBeSent", on_request)
    cdp.on("Network.responseReceived", on_response)
    cdp.on("Network.loadingFinished", on_finished)
    cdp.on("Network.loadingFailed", on_failed)
    return cdp


class SubmitLimiter:
    """所有账号共享的滚动窗口提交闸门；dry-run 不经过这里。"""

    def __init__(self, limit=SUBMIT_LIMIT, window=60.0, clock=time.monotonic, label="提交闸门"):
        self.limit = limit
        self.window = window
        self.clock = clock
        self.label = label
        self.times = deque()
        self.cond = threading.Condition()

    def acquire(self, me):
        with self.cond:
            while True:
                now = self.clock()
                while self.times and now - self.times[0] >= self.window:
                    self.times.popleft()
                if len(self.times) < self.limit:
                    self.times.append(now)
                    log(f"{me} {self.label}：近 {self.window:.0f}s 第 {len(self.times)}/{self.limit} 次")
                    return
                wait_s = self.window - (now - self.times[0])
                log(f"{me} {self.label}限速：近 {self.window:.0f}s 已达 {self.limit} 次，等待 {wait_s:.1f}s")
                self.cond.wait(timeout=wait_s)


SUBMIT_LIMITER = SubmitLimiter()
# 取码闸门：全局 9 次/60s（2026-11-13 用户定，服务端实测约 10 次/分触发限流，留 1 次余量）
CAPTCHA_LIMITER = SubmitLimiter(limit=9, window=60.0, label="取码闸门")


def load_sevens():
    spec = importlib.util.spec_from_file_location("seven", os.path.join(HERE, "早上七点预约抢场.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


OPEN_JS = """
() => { const root = document.querySelector('.fullHeight');
  const walk = n => !n ? [] : [n, ...(n.$children || []).flatMap(walk)];
  const vm = walk(root.__vue__).find(n => n.$options && n.$options.name === 'reservationStepOne');
  const f = vm && vm.$refs.reservationForm;
  if (!f) return {err: 'no form'};
  f.doVerify(true);
  return {ok: true}; }
"""

READ_JS = """
() => { const root = document.querySelector('.fullHeight');
  const walk = n => !n ? [] : [n, ...(n.$children || []).flatMap(walk)];
  const vp = walk(root.__vue__).find(n => n.$options && n.$options.name === 'VerifyPoints');
  if (!vp || !vp.pointBackImgBase) return {err: 'no vp'};
  return {img: vp.pointBackImgBase, token: vp.backToken, secret: vp.secretKey, words: vp.poinTextList}; }
"""

GRAB_JS = """
async (dwellMs) => {
  const root = document.querySelector('.fullHeight');
  const walk = n => !n ? [] : [n, ...(n.$children || []).flatMap(walk)];
  const vm = walk(root.__vue__).find(n => n.$options && n.$options.name === 'reservationStepOne');
  const f = vm && vm.$refs.reservationForm;
  if (!f) return {err: 'no form'};
  const t0 = performance.now();
  f.doVerify(true);
  await new Promise(r => setTimeout(r, dwellMs));      // 停留放在 JS 内，精度毫秒级，不跨进程
  let vp = null;
  for (let i = 0; i < 40; i++) {                        // 再等图真正就绪，最多 800ms
    vp = walk(root.__vue__).find(n => n.$options && n.$options.name === 'VerifyPoints');
    if (vp && vp.pointBackImgBase) break;
    await new Promise(r => setTimeout(r, 20));
  }
  if (!vp || !vp.pointBackImgBase) return {err: 'no img', ms: Math.round(performance.now() - t0)};
  return {img: vp.pointBackImgBase, token: vp.backToken, secret: vp.secretKey,
          words: vp.poinTextList, ms: Math.round(performance.now() - t0)};
}
"""

CHECK_JS = """
async (a) => { const root = document.querySelector('.fullHeight');
  const walk = n => !n ? [] : [n, ...(n.$children || []).flatMap(walk)];
  const vp = walk(root.__vue__).find(n => n.$options && n.$options.name === 'VerifyPoints');
  const t0 = performance.now();
  return await new Promise(r => vp.commonMethods.emitAjax({path: '/api/captcha/check', type: 'POST',
    data: {captchaType: 'clickWord', pointJson: a.enc, token: a.token}, notPopUp: true,
    success: d => r({ok: true, d: d, ms: Math.round(performance.now() - t0)}),
    error: e => r({ok: false, e: String(e && e.message || e), ms: Math.round(performance.now() - t0)})})); }
"""

SUBMIT_JS = """
async (a) => { const root = document.querySelector('.fullHeight');
  const walk = n => !n ? [] : [n, ...(n.$children || []).flatMap(walk)];
  const vm = walk(root.__vue__).find(n => n.$options && n.$options.name === 'reservationStepOne');
  const t0 = performance.now();
  return await new Promise(r => vm.commonMethods.emitAjax({path: '/api/reservation/order/submit', type: 'POST',
    data: a.fields, notPopUp: true,
    success: d => r({ok: true, d: d, ms: Math.round(performance.now() - t0)}),
    error: e => r({ok: false, e: String(e && e.message || e), ms: Math.round(performance.now() - t0)})})); }
"""

REFRESH_JS = """
() => { const root = document.querySelector('.fullHeight');
  const walk = n => !n ? [] : [n, ...(n.$children || []).flatMap(walk)];
  const vp = walk(root.__vue__).find(n => n.$options && n.$options.name === 'VerifyPoints');
  if (!vp) return {err: 'no vp'};
  try { vp.getPicture(); } catch (e) { vp.refresh(); }
  return {ok: true}; }
"""

WIRE_JS = """
() => { window.__wire = [];
  if (window.__wire_on) return true; window.__wire_on = 1;
  const rec = o => { try { window.__wire.push(o); if (window.__wire.length > 60) window.__wire.shift(); } catch (e) {} };
  const XO = XMLHttpRequest.prototype.open, XS = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (m, u) { this.__u = u; this.__m = m; return XO.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function (b) {
    const x = this;
    try { rec({ k: 'xhr', t: Date.now(), m: x.__m, u: String(x.__u),
               ct: (x.getRequestHeader && x.getRequestHeader('content-type')) || '',
               b: typeof b === 'string' ? b.slice(0, 3000) : String(b) }); } catch (e) {}
    return XS.apply(this, arguments); };
  const F = window.fetch;
  window.fetch = function (u, o) {
    try { rec({ k: 'fetch', t: Date.now(), m: (o && o.method) || 'GET', u: String(u && u.url || u),
               ct: (o && o.headers && (o.headers['Content-Type'] || o.headers['content-type'])) || '',
               b: (o && typeof o.body === 'string') ? o.body.slice(0, 3000) : '' }); } catch (e) {}
    return F.apply(this, arguments); };
  return true; }
"""

META_JS = """
(a) => { const root = document.querySelector('.fullHeight');
  const walk = n => !n ? [] : [n, ...(n.$children || []).flatMap(walk)];
  const vm = walk(root.__vue__).find(n => n.$options && n.$options.name === 'reservationStepOne');
  if (!vm) return {err: 'no vm'};
  const f = vm.$refs.reservationForm || {};
  const list = f.buddyList || [];
  const pref = (a.pref || []).map(String);
  // 优先用配置里的同伴（生产一直在用、必然有效），其次 roleId==3，最后任意
  const byId = id => list.find(x => String(x.id) === id);
  let buddy = null;
  for (const id of pref) { const hit = byId(id); if (hit) { buddy = hit.id; break; } }
  if (!buddy) { const r3 = list.filter(x => x.userRoleId === 3); if (r3.length) buddy = r3[0].id; }
  if (!buddy && list.length) buddy = list[0].id;
  return {pin: String(vm.commonMethods.keySetPassword('356,428')), buddy: buddy}; }
"""


def norm_coords(matched, iw, ih):
    return [{"x": round(310 * x / iw), "y": round(155 * y / ih)} for _, x, y in matched]


# T0 那次 day/info 已经拿到「12 块场地 × 15 档」的完整状态，首枪不必盲打：
# 队列里的场地若该时段是 status != 1（不可约/已被占），直接换成真正可约的空场。
# 2026-11-13 定案：今早 3号/2号 在 11-15 周日下午 14:00-17:00 全是 status=2（场馆不开放），
# 两号首枪打的就是这两块，服务端却回「已被占用」，导致误判成手速问题。
_PICK_LOCK = threading.Lock()
_PICKED = set()          # 已被某个账号选走的场地，避免两号首枪撞同一块
_STAGGER_IDX = {}        # aid -> 开户顺序（0,1,2...），错峰按此递增，避免多号同毫秒开火被判重复提交
# 2026-11-14：场地表改由一个账号 T-10s 预取，全账号共享。
# 今早 07:00 三账号各自拉 day/info，同一秒 4 个请求互相拖到 16~30 秒，首枪拖到 T0+16s。
_SHARED_DATA = {"data": None, "stale": False}
_SHARED_EVENT = threading.Event()


def _court_free(sp, tids):
    return all(str((sp.get(str(t)) or {}).get("reservationStatus")) == "1" for t in tids)


def _mins(h):
    try:
        a, b = str(h).split(":")[:2]
        return int(a) * 60 + int(b)
    except Exception:
        return 0


# 时段切换阈值（2026-11-26 用户定）：设定时段可用场地 ≤4 块时，
# 改选可用场地 ≥6 块的其他时段。仅在 --retime-after 启用时生效（周末午场用）。
RETIME_SMALL_LE = int(os.environ.get("FAST_RETIME_SMALL_LE", "4"))
RETIME_BIG_GE = int(os.environ.get("FAST_RETIME_BIG_GE", "6"))


def pick_court(data, date, hours, want, exclude, retime_after=None):
    """返回 (场地名, 时段列表, 原因)。

    常规：时段固定，首选不可约就在同档时段里挑别的场地。
    条件切时段（retime_after 非空时）：若设定时段的可用场地 ≤3 块，
    改选 retime_after 之后「可用场地 ≥6 块」且离设定时段最近的一档连场。
    """
    hmap = {str(t["beginTime"])[:5]: str(t["id"]) for t in (data.get("spaceTimeInfo") or [])}
    hours = [str(h) for h in hours]
    spaces = (data.get("reservationDateSpaceInfo") or {}).get(date) or []
    if not spaces or not all(hmap.get(h) for h in hours):
        return want, hours, "场地表缺数据，保持首选"
    by_name = {str(sp.get("spaceName")): sp for sp in spaces}

    def _avail(hs):
        tids = [hmap.get(h) for h in hs]
        if not all(tids):
            return []
        return [c for c in by_name if c not in exclude and _court_free(by_name[c], tids)]

    def _status(court, hs):
        sp = by_name.get(court)
        tids = [hmap.get(h) for h in hs]
        return ",".join(str((sp.get(str(t)) or {}).get("reservationStatus")) if sp else "?"
                        for t in tids)

    cur = _avail(hours)

    # 条件切时段：设定时段可选场地太少
    if retime_after and len(cur) <= RETIME_SMALL_LE:
        order = sorted(hmap, key=lambda h: hmap[h])
        n = len(hours)
        combos = []
        for i in range(len(order) - n + 1):
            hs = order[i:i + n]
            if hs[0] < str(retime_after) or hs == hours:
                continue
            a = _avail(hs)
            if len(a) >= RETIME_BIG_GE:
                combos.append((hs, a))
        if combos:
            combos.sort(key=lambda x: abs(_mins(x[0][0]) - _mins(hours[0])))
            hs, a = combos[0]
            best = want if want in a else sorted(a, key=hb.court_sort_key)[0]
            return (best, hs,
                    f"设定时段空场仅 {len(cur)} 块（≤{RETIME_SMALL_LE}），"
                    f"改选 {'+'.join(hs)}（空场 {len(a)} 块）")

    if want in cur:
        return want, hours, "首选可约"
    if cur:
        best = sorted(cur, key=hb.court_sort_key)[0]
        return best, hours, f"首选不可约(status={_status(want, hours)})"
    return want, hours, (f"首选不可约(status={_status(want, hours)}) 且查不到空场，仍按首选盲打")


def reload_for_new_token(page, dwell_ms, tries=80):
    """整页重开拿全新验证码票。

    服务端按账号缓存票 2 分钟：check 一次就把票消费掉（再用报 6110），
    而换图（getPicture）、换 localStorage.point 都拿不到新票。
    2026-11-21 实测只有「整页 goto」能拿到新票（1.1s，bac2c98b → 8b2abaaf）。
    仅用于 6110（票已消费）场景；6111（识别错）沿用同票更快（0.4s）。
    """
    page.goto(page.url)
    for _ in range(tries):
        if page.evaluate("() => !!document.querySelector('.fullHeight')"):
            break
        time.sleep(0.1)
    time.sleep(0.8)          # 等预约表单组件重新挂载
    return page.evaluate(GRAB_JS, dwell_ms)


def grab_once(page, sevens, cfg, date, hours, court, data, start_ts, dry_run=False, tag="", prev_token=None):
    me = f"[{cfg['label']}]{tag}"
    off = lambda: f"T0+{(time.time() - start_ts) * 1000:.0f}ms"
    hour_map = {str(t["beginTime"])[:5]: t["id"] for t in data["spaceTimeInfo"]}
    tids = [hour_map.get(h) for h in hours]
    want = court if court.endswith("号") else f"{court}号"
    sid = [s["id"] for s in (data.get("reservationDateSpaceInfo") or {}).get(date) or []
           if str(s.get("spaceName")) == want]
    if not all(tids) or not sid:
        msg = f"找不到场地 {court}@{hours}（timeId 缺 {[h for h, t in zip(hours, tids) if not t]}，场地缺 {want}）"
        log(f"{me} {msg}")
        return {"ok": False, "msg": msg}
    sid = sid[0]
    entries = [{"spaceId": str(sid), "timeId": str(t)} for t in tids]
    pref = cfg.get("buddy_ids") or []
    if not isinstance(pref, (list, tuple)):
        pref = [pref]
    meta = page.evaluate(META_JS, {"pref": [str(x) for x in pref]})
    if meta.get("err"):
        return {"ok": False, "msg": f"页面状态异常 {meta['err']}"}

    t_open = time.time()
    log(f"{me} 开始取票 {off()}")
    # 2026-11-13 用户定：取码也走全局闸门（8 次/60s），与提交闸门同一套滑窗。
    # 新链路取图走页面组件，不经过 captcha_solver 的限流器；不加这道闸，三号同时重试
    # 会在 60s 内发十几张图，直接撞服务端「验证码次数超出限制」。
    CAPTCHA_LIMITER.acquire(me)
    # 2026-11-20：原实现是「OPEN_JS + python sleep + 轮询 READ_JS」= 3~5 次跨进程往返，
    # 三浏览器并发时排队会把 400ms 停留拖成 0.7~1.2s，而且不可控。
    # 现在合并成一次 evaluate，停留用 JS 内 setTimeout，精度即毫秒级。
    _t_grab = time.time()
    gr = page.evaluate(GRAB_JS, int(round(DWELL * 1000)))
    if gr.get("err") or not gr.get("img"):
        return {"ok": False, "msg": f"验证码组件未就绪({gr.get('err') or 'no img'})"}
    cap = {"img": gr["img"], "token": gr.get("token"),
           "secret": gr.get("secret"), "words": gr.get("words")}
    t_cap = time.time()
    log(f"{me} 取票就绪 {off()}（JS内停留 {gr.get('ms')}ms / 跨进程 {(t_cap - _t_grab) * 1000:.0f}ms）"
        f" token={str(cap.get('token'))[:8]} secret={str(cap.get('secret'))[:8]}")
    # 6111（识别错）时票没被消费，同票可以立刻重识别，比换票快得多
    # （11-21 实测同票第二次直接 0000 成功，只花 0.4s）。
    # 6110（票已消费）才需要整页重开换票，见下方 rep != "0000" 分支。
    if prev_token and cap.get("token") == prev_token:
        log(f"{me} {court} 沿用同票 {str(prev_token)[:8]}（6111 可复用；6110 会触发整页重开）")

    t_ocr = time.time()
    png = base64.b64decode(cap["img"].split(",")[-1])
    try:
        img, blobs = cs.locate_characters(png)
        matched = cs.classify_blobs(img, blobs, cap["words"])
    except RuntimeError:
        try:
            # 与旧链路一致：同一张图宽松重分割一次，不额外请求验证码接口。
            img, blobs = cs.locate_characters(png, relaxed=True)
            matched = cs.classify_blobs(img, blobs, cap["words"])
        except RuntimeError as e:
            log(f"{me} OCR 求解失败：{str(e)[:100]}")
            return {"ok": False, "msg": "captcha OCR 求解失败", "token": cap["token"]}
    coords = norm_coords(matched, img.width, img.height)
    ocr_ms = (time.time() - t_ocr) * 1000
    log(f"{me} OCR 完成 {off()}（{ocr_ms:.0f}ms，识别 {len(coords)} 个字）")

    again = page.evaluate(READ_JS)
    snapshot_keys = ("token", "img", "secret", "words")
    if not again or any(again.get(k) != cap.get(k) for k in snapshot_keys):
        new_token = (again or {}).get("token")
        log(f"{me} OCR 期间验证码已变化，放弃旧坐标并重新取票："
            f"{str(cap.get('token'))[:8]} → {str(new_token)[:8]}")
        return {"ok": False, "msg": "captcha 票据快照变化", "token": new_token or cap["token"]}
    ptj = json.dumps(coords, separators=(",", ":"))
    enc = cs.aes_ecb_encrypt(ptj, cap["secret"])
    ver = cs.aes_ecb_encrypt(cap["token"] + "---" + ptj, cap["secret"])
    ck = page.evaluate(CHECK_JS, {"enc": enc, "token": cap["token"]})
    rep = (ck.get("d") or {}).get("repCode")
    if ck.get("ok") is False:
        log(f"{me} 校验完成 {off()}（{ck.get('ms')}ms check 请求失败：{str(ck.get('e'))[:80]}）")
    else:
        log(f"{me} 校验完成 {off()}（{ck.get('ms')}ms repCode={rep}）")
    # 限流不是票据问题：重开/换票之后 check 照样被拒，直接标记不可重试让上层换场地
    _ck_err = str(ck.get("e") or "") if ck.get("ok") is False else ""
    if any(k in _ck_err for k in THROTTLE_KEYS):
        log(f"{me} {court} 取码被服务端限流（{_ck_err[:40]}），不再换票重试")
        return {"ok": False, "msg": "throttled " + _ck_err, "token": None, "no_retry": True}
    if rep != "0000":
        # 6111=识别错，票未消费，同票重识别最快（实测 0.4s）。
        # 其余（6110 票已消费 / repCode 缺失 / check 请求本身失败）都表明这张票不可用：
        # 11-21 实测票被用过第二次 check 会返回 repCode=None（不一定报 6110），必须换新票。
        need_reload = (rep != "6111")
        log(f"{me} {court} 识别未通过 repCode={rep}（OCR {ocr_ms:.0f}ms）"
            f"{'，需整页重开换票' if need_reload else '，同票重试'}")
        return {"ok": False, "msg": f"captcha {rep}", "token": cap["token"],
                "need_reload": need_reload}
    cs.collect_last_solution()   # 服务端已确认坐标顺序，回收可信字形提高后续识别率

    # 请求体以「浏览器手动下单」的真实抓包为准（2026-11-06 15:00 记录，129ms/200）：
    #   captchaVerification, captchaToken, reservationOrderJson, reservationDate,
    #   weekStartDate, reservationType=-1, orderPrice, orderPin,
    #   venueSiteId, phone, buddyUids="", buddyIds
    # 不带 token / totalAmt（那是旧版慢路径的字段，不要混用）；orderPrice 服务端不校验
    # （实测提交 15、实际计费 70 仍然 200）。
    fields = {"captchaVerification": ver, "captchaToken": cap["token"],
              "reservationOrderJson": json.dumps(entries, separators=(",", ":")),
              "reservationDate": date, "weekStartDate": date, "reservationType": -1,
              "orderPrice": 15, "orderPin": meta["pin"], "venueSiteId": 38,
              "phone": cfg["phone"], "buddyUids": "", "buddyIds": meta["buddy"]}
    if CHECK_TO_SUBMIT_DWELL > 0:
        # 页面组件取票链必须在 check 成功后停留片刻；只在 doVerify 后等待不够，
        # 2026-11-10 连续三次 check=0000 立即提交均报「验证码非法校验」。
        log(f"{me} 校验成功，停留 {CHECK_TO_SUBMIT_DWELL:.1f}s 后提交")
        time.sleep(CHECK_TO_SUBMIT_DWELL)
    _plat = SUBMIT_PLATEAU.get(str(cfg.get("aid") or ""))
    if _plat:
        _wait = (start_ts + _plat) - time.time()
        if _wait > 0.02:
            log(f"{me} 避峰：等到 T0+{_plat:.1f}s 再提交（当前 {off()}，再等 {_wait * 1000:.0f}ms）")
            time.sleep(_wait)
        else:
            log(f"{me} 已晚于 T0+{_plat:.1f}s（当前 {off()}），立即提交")
    if dry_run:
        log(f"{me} {court} dry-run：参数就绪（OCR {ocr_ms:.0f}ms 校验 {ck.get('ms')}ms）"
            f" 下单体={json.dumps(entries, separators=(',', ':'))} 金额字段={15}，不提交")
        return {"ok": False, "dry": True, "token": cap["token"]}
    SUBMIT_LIMITER.acquire(me)
    t_sub = time.time()
    if os.environ.get("FAST_DUMP"):
        def _brief(v):
            t = str(v)
            return f"{t[:12]}…({len(t)})" if len(t) > 16 else t
        log(f"{me} [DUMP] check={json.dumps({k: v for k, v in (ck.get('d') or {}).items() if k in ('repCode','token')}, ensure_ascii=False)}")
        log(f"{me} [DUMP] body={json.dumps({k: _brief(v) for k, v in fields.items()}, ensure_ascii=False)}")
    sub = page.evaluate(SUBMIT_JS, {"fields": {k: str(v) for k, v in fields.items()}})
    if os.environ.get("FAST_WIRE"):
        try:
            wire = page.evaluate("() => window.__wire || []")
            base = wire[0]["t"] if wire else 0
            for it in wire:
                if any(s in it["u"] for s in ("/captcha/", "/order/submit")):
                    body = it["b"]
                    if len(body) > 700:
                        body = body[:700] + f"…({len(it['b'])})"
                    log(f"{me} [WIRE +{it['t'] - base}ms] {it['k']} {it['m']} {it['u']}"
                        f" ct={it['ct']} body={body}")
        except Exception as e:
            log(f"{me} wiretap 读取失败 {str(e)[:60]}")
    d = sub.get("d") or {}
    log(f"{me} 提交返回 {off()}（{sub.get('ms')}ms code={'200' if d.get('tradeNo') else (sub.get('e') or '')[:24]}）")
    if d.get("tradeNo"):
        log(f"{me} ✅ {court} {date} {'+'.join(hours)} 提交 {sub.get('ms')}ms tradeNo={d['tradeNo']}"
            f"（取票 {(t_cap - t_open) * 1000:.0f}ms OCR {ocr_ms:.0f}ms 校验 {ck.get('ms')}ms "
            f"提交前累计 {(t_sub - t_open) * 1000:.0f}ms）")
        return {"ok": True, "tradeNo": d["tradeNo"], "court": court, "hour": "+".join(hours)}
    err = str(sub.get("e") or "")
    # 提交阶段也可能直接回限流（账号当天验证码次数用尽），同样换票无用
    if any(k in err for k in THROTTLE_KEYS):
        log(f"{me} {court} 提交被服务端限流（{err[:40]}），不再换票重试")
        return {"ok": False, "msg": "throttled " + err, "token": None, "no_retry": True}
    retry_captcha = ("验证码" in err) or ("captcha" in err.lower())
    log(f"{me} {court} 被拒：{err}（提交 {sub.get('ms')}ms，"
        f"取票 {(t_cap - t_open) * 1000:.0f}ms OCR {ocr_ms:.0f}ms 校验 {ck.get('ms')}ms "
        f"提交前累计 {(t_sub - t_open) * 1000:.0f}ms）")
    # 「验证码非法校验 / 验证码没有通过 / 6110」都算验证码类失败，换新票重试；
    # 只有「已被预约 / 每天只能预约2次」这类才换下一块场地
    return {"ok": False, "msg": ("captcha " + err) if retry_captcha else err,
            "token": cap["token"]}


def grab_with_retry(page, sevens, cfg, date, hours, court, data, start_ts, dry_run=False,
                    prefix="", last_tok=None, attempts=None):
    """解票 → 校验 → 提交的重试封装，两种失败分开处理：

    6111（识别错）：票未消费，同票立即重识别，不换票（11-21 实测同票第二次 0.4s 就 0000）。
    6110（票已消费）：组件换图拿不到新票，必须整页重开（1.1s），且不计入识别次数——
                    重开是修复环境，不是一次新的识别尝试。
    """
    attempts = ATTEMPTS if attempts is None else attempts
    me = f"[{cfg['label']}]"
    used, reloads = 0, 0
    r = {"ok": False, "msg": ""}
    while used < attempts:
        # 重开后的那一轮 tag 加 .rN 后缀，日志里能看出是重开换票后的重试
        _sfx = "" if reloads == 0 else f".r{reloads}"
        r = grab_once(page, sevens, cfg, date, hours, court, data, start_ts, dry_run,
                      tag=f"[{court}#{prefix}{used + 1}{_sfx}]", prev_token=last_tok)
        last_tok = r.get("token") or last_tok
        if r.get("ok") or not str(r.get("msg", "")).startswith("captcha"):
            return r, last_tok
        if r.get("need_reload"):
            if reloads >= 2:
                log(f"{me} {court} 已重开 {reloads} 次仍拿不到可用票，放弃此场地")
                return r, None
            log(f"{me} {court} 票据不可用（{r.get('msg')}），整页重开取新票后重试")
            _t_re = time.time()
            try:
                reload_for_new_token(page, int(round(DWELL * 1000)))
            except Exception as e:
                log(f"{me} {court} 整页重开失败：{str(e)[:60]}")
                return r, None
            log(f"{me} {court} 整页重开完成 {(time.time() - _t_re) * 1000:.0f}ms")
            last_tok, reloads = None, reloads + 1
            continue
        used += 1
        if used < attempts:
            time.sleep(0.6)
            log(f"{me} {court} 验证码识别未通过，同票重试")
    return r, last_tok


def account_worker(aid, args, start_ts, plan, results, sevens, plans_all, first_aid=None):
    cfg = hb.ACCOUNTS[aid]
    cfg["aid"] = str(aid)       # 供 grab_once 查 SUBMIT_PLATEAU（避峰提交时刻）
    cs.set_account(aid)
    me = f"[{cfg['label']}]"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            ctx = browser.new_context(user_agent=UA, locale="zh-CN",
                                      viewport={"width": 1440, "height": 900},
                                      timezone_id="Asia/Shanghai")
            page = ctx.new_page()
            ctx.add_init_script(sevens.INIT_SCRIPT)
            try:
                network_probe = install_submit_network_probe(page, me)
            except Exception as e:
                network_probe = None
                log(f"{me} 网络计时监听启动失败（不影响提交）：{str(e)[:60]}")
            t0 = time.time()
            sevens.cas_login(page, cfg["username"], cfg["password"], hb.SITE)
            log(f"{me} 就绪（{time.time() - t0:.0f}s）")
            if os.environ.get("FAST_WIRE"):
                try:
                    page.evaluate(WIRE_JS)
                    log(f"{me} wiretap 已挂载")
                except Exception as e:
                    log(f"{me} wiretap 挂载失败 {str(e)[:60]}")
            # T0+6 全馆占用快照（与原脚本一致）：只让第一个账号做，纯 urllib 线程安全
            if aid == first_aid:
                try:
                    snap_settings = sevens.browser_session(page)
                    hb.g_start_ts = start_ts
                    marks = tuple(sorted(set(HOURS) | {h for hs in HOURS_MAP.values() for h in hs}))
                    def _mine_cells():
                        """我方本轮抢到的 (场地, 时段)，供快照打 ★ 标注"""
                        out = set()
                        for w in list(results.values()):
                            if w and w.get("court"):
                                for h in str(w.get("hour") or "").split("+"):
                                    if h:
                                        out.add((w["court"], h))
                        return out

                    threading.Thread(target=hb.snapshot_worker,
                                     args=(snap_settings, args.date, 6.0, marks),
                                     kwargs={"mine_fn": _mine_cells},
                                     daemon=True).start()
                except Exception as e:
                    log(f"{me} 快照线程启动失败：{str(e)[:60]}")
            # 预热识别链路，避免 T0 当场冷启动（实测首次 OCR 可达 1.1s）
            try:
                img, blobs = cs.locate_characters(base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="))
                cs.classify_blobs(img, blobs, ["一", "二", "三"])
            except Exception:
                pass
            wait = start_ts - time.time()
            log(f"{me} 待命 {wait:.0f}s（静默）")
            # ===== T0 拉取场地表（只首个账号发这一个请求，其余两个直接复用，避免 3 并发）=====
            if aid == first_aid:
                # 2026-11-16 定案：这不是"预取"，只是「一个账号去拉、其余两个复用」，
                # 唯一目的是把 3 个并发请求压成 1 个（2 并发 964ms / 3 并发 6~30s）。
                # 不能提前：7 点前 T+2 的数据还没生成（06:55 实测直接 day/info failed），
                # 所以就在 T0 整点由首个账号发这一个请求（11-13 实测 T0 时刻 964ms）。
                pre_at = start_ts
                while time.time() < pre_at:
                    time.sleep(0.05)
                try:
                    st_pre = sevens.browser_session(page)
                    t_pre = time.time()
                    d_pre = hb.day_info(st_pre, args.date, retries=1, gap=0.2, timeout=8)
                    n_slots = len(d_pre.get("spaceTimeInfo") or [])
                    n_sp = len((d_pre.get("reservationDateSpaceInfo") or {}).get(args.date) or [])
                    _SHARED_DATA["data"] = d_pre if (n_slots and n_sp) else None
                    # 2026-11-16：改到 T0 整点拉之后，这份数据的"场地状态"就是最新的，
                    # 可以放心用于首枪选场（不可约/已被占就自动改场）。早期是提前拉才需要标 stale。
                    _SHARED_DATA["stale"] = False
                    log(f"{me} 场地表拉取（唯一请求）（{n_slots} 档×{n_sp} 块，耗时 "
                        f"{(time.time() - t_pre) * 1000:.0f}ms，T0{(time.time() - start_ts):+.1f}s）"
                        f"{' [数据不完整，T0 再拉]' if not _SHARED_DATA['data'] else ''}")
                except Exception as e:
                    log(f"{me} 场地表预取失败（T0 改为各自拉）：{type(e).__name__}: {str(e)[:120]}")
                finally:
                    _SHARED_EVENT.set()
            while time.time() < start_ts - 0.02:
                time.sleep(0.01)
            # T0：先把场地表拉一次（旧版也是预取一次，不走每轮重取），
            # 两号按 aid 错开 60-180ms，避免同一毫秒被服务端判「重复提交」
            # 2026-11-13：账号改为按顺序递增错峰（账号1 T0+0、2 T0+0.8、3 T0+1.6），
            # 之前只区分首个/其余，第二个和第三个会在同一毫秒开火。
            time.sleep(float(os.environ.get('FAST_STAGGER', '0.8')) * _STAGGER_IDX.get(aid, 0))
            settings0 = sevens.browser_session(page)
            if aid != first_aid:
                # 2026-11-15：原来只等 1.5s，预取慢时（放号瞬间要 15s）后两个账号会各自重拉，
                # 变成 3 个并发请求叠「重复提交」判重，比不预取更糟（实测拖到 T0+18s/33s）。
                _SHARED_EVENT.wait(timeout=15)
            data0 = _SHARED_DATA.get("data")
            if data0:
                log(f"{me} 场地表复用预取（T0+{(time.time() - start_ts) * 1000:.0f}ms，"
                    f"{len(data0.get('spaceTimeInfo') or [])} 档）")
            else:
                try:
                    data0 = hb.day_info(settings0, args.date, retries=2, gap=0.2, timeout=6)
                    log(f"{me} 场地表就绪（T0+{(time.time() - start_ts) * 1000:.0f}ms，"
                        f"{len(data0.get('spaceTimeInfo') or [])} 档）")
                except Exception as e:
                    log(f"{me} 场地表拉取失败：{str(e)[:60]}")
                    data0 = {}
            my_hours = HOURS_MAP.get(aid, HOURS)
            # 首枪不再盲打：用 T0 那次 day/info 的实时状态校验队列场地，
            # 该时段不可约就立刻换成真正可约的空场（并避开另一账号已选的场地）。
            plan = list(plan)
            if data0 and plan and not _SHARED_DATA.get("stale"):
                orig = plan[0]
                others = set()
                for oid, oplan in plans_all.items():
                    if oid != aid:
                        others |= set(oplan)
                with _PICK_LOCK:
                    exclude = set(others) | set(_PICKED)
                chosen, chosen_hours, reason = pick_court(
                    data0, args.date, my_hours, orig, exclude,
                    getattr(args, "retime_after", None) or None)
                chosen_hours = [str(h) for h in chosen_hours]
                with _PICK_LOCK:
                    _PICKED.add(chosen)      # 不管是不是改场，都要登记，避免另一号补位时又打它
                if chosen != orig or chosen_hours != my_hours:
                    # 首选不可约：直接摘掉，别留在队列末尾又打一次（注定失败还烧验证码）
                    plan = [chosen] + [c for c in plan[1:] if c != chosen]
                    log(f"{me} 首枪改场：{orig}({','.join(my_hours)}) → "
                        f"{chosen}({','.join(chosen_hours)})（{reason}）")
                    my_hours = chosen_hours
                else:
                    log(f"{me} 首枪场地 {chosen}（{reason}）")
            tried = []
            last_tok = None
            for court in plan:
                if results.get(aid):
                    break
                tried.append(court)
                r, last_tok = grab_with_retry(page, sevens, cfg, args.date, my_hours, court, data0,
                                              start_ts, args.dry_run)
                if r.get("ok"):
                    results[aid] = r
            # 补位：队列打完还没成，查全馆空场（与 http_battle 的 try_expand 同思路）
            if not results.get(aid) and not args.dry_run:
                try:
                    settings = sevens.browser_session(page)
                    data = hb.day_info(settings, args.date, timeout=8)
                    hours = my_hours
                    hit = hb.find_slot(data, args.date, hours)
                    others = set()
                    for oid, oplan in plans_all.items():
                        if oid != aid:
                            others |= set(oplan)
                    extra = [c for c in sorted(hit, key=hb.court_sort_key)
                             if c not in tried and c not in others]
                    # 2026-11-13：补位也要跟另一号协调。今早两号补位都选了 5号，
                    # 账号2 抢到、账号1 白等到 T0+64s。这里用共享集合把将打的场地占位。
                    with _PICK_LOCK:
                        extra = [c for c in extra if c not in _PICKED]
                        for c in extra[:2]:
                            _PICKED.add(c)
                    if extra:
                        log(f"{me} 补位：目标场地未成，改打空场 {extra[:2]}")
                    for court in extra[:2]:
                        if results.get(aid):
                            break
                        r, last_tok = grab_with_retry(page, sevens, cfg, args.date, hours, court, data,
                                                      start_ts, args.dry_run, prefix="补",
                                                      last_tok=last_tok)
                        if r.get("ok"):
                            results[aid] = r
                    if not extra:
                        log(f"{me} 补位：此刻全馆没有同时段空场")
                except Exception as e:
                    log(f"{me} 补位查询失败：{str(e)[:60]}")
            win = results.get(aid)
            if win and not args.dry_run and not os.environ.get("FAST_NO_NOTIFY"):
                msg = (f"🏸 抢到场地！（账号{aid}·{cfg['label']}）\n"
                       f"{args.date} {win['hour']} {win['court']} 主馆羽毛球\n"
                       f"订单号:{win['tradeNo']}\n⚠️ 60 秒内必须付款，否则自动取消")
                for i in range(3):
                    try:
                        hb.send_daxiang(msg + f" ({i + 1}/3)")
                    except Exception as e:
                        log(f"{me} notify fail: {str(e)[:50]}")
                    if i < 2:
                        time.sleep(20)
                log(f"{me} 支付通知流程结束")
            # 成功通知必须先于浏览器关闭；close 偶发卡死不能阻断支付提醒。
            log(f"{me} 业务处理完成，关闭浏览器")
            try:
                browser.close()
                log(f"{me} 浏览器已关闭")
            except Exception as e:
                log(f"{me} 浏览器关闭异常：{str(e)[:60]}")
    except Exception as e:
        log(f"{me} 异常：{str(e)[:120]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--hour", required=True, help="目标时段，逗号分隔表示连场，如 07:00 或 20:00,21:00")
    ap.add_argument("--hours-acct1", default="", help="账号1 单独时段（留空则用 --hour）")
    ap.add_argument("--hours-acct2", default="", help="账号2 单独时段（留空则用 --hour）")
    ap.add_argument("--hours-acct3", default="", help="账号3 单独时段（留空则用 --hour）")
    ap.add_argument("--hours-acct4", default="", help="账号4 单独时段（留空则用 --hour）")
    ap.add_argument("--accounts", default="1,2")
    ap.add_argument("--courts-acct1", default="")
    ap.add_argument("--courts-acct2", default="")
    ap.add_argument("--courts-acct3", default="")
    ap.add_argument("--courts-acct4", default="")
    ap.add_argument("--at", required=True, help="HH:MM 或 HH:MM:SS")
    ap.add_argument("--retime-after", default="",
                    help="周末模式：设定时段空场 ≤3 块时，改选此刻之后空场 ≥6 块的时段（如 13:00）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    global HOURS, HOURS_MAP
    HOURS = [h.strip() for h in args.hour.split(",") if h.strip()]
    HOURS_MAP = {}
    # 2026-11-13：支持账号3，账号数改为循环解析，不再写死 1/2
    # 2026-11-25：再加账号4
    for _aid in ("1", "2", "3", "4"):
        _h = getattr(args, f"hours_acct{_aid}", "")
        if _h.strip():
            HOURS_MAP[_aid] = [x.strip() for x in _h.split(",") if x.strip()]
    acct_ids = [a.strip() for a in args.accounts.split(",") if a.strip()]
    _STAGGER_IDX.update({a: i for i, a in enumerate(acct_ids)})
    norm = lambda cs: [(c.strip() if c.strip().endswith("号") else c.strip() + "号")
                       for c in cs.split(",") if c.strip()]
    plans = {a: norm(getattr(args, f"courts_acct{a}", "")) for a in ("1", "2", "3", "4")}
    stamp = args.at if args.at.count(":") == 2 else args.at + ":00"
    start_ts = time.mktime(time.strptime(time.strftime("%Y-%m-%d ") + stamp, "%Y-%m-%d %H:%M:%S"))
    log(f"目标 {args.date} 默认时段={','.join(HOURS)} 账号时段={HOURS_MAP or '同默认'} 开抢={time.strftime('%H:%M:%S', time.localtime(start_ts))} "
        f"账号={acct_ids} 队列={ {a: plans.get(a, []) for a in acct_ids} }")
    sevens = load_sevens()
    results = {}
    threads = [threading.Thread(target=account_worker,
                                args=(aid, args, start_ts, plans.get(aid, []), results, sevens, plans, acct_ids[0]))
               for aid in acct_ids]
    for t in threads:
        t.start()
    # 看门狗：无论现场如何，T0+240s 一定自杀，避免 browser.close() 卡死把进程吊住
    def _watchdog():
        # 以“实际开火时刻”为基准；--at 传过去时间时不能用过去的 start_ts
        base = max(start_ts, time.time())
        delay = base + 240 - time.time()
        if delay > 1:
            time.sleep(delay)
        log("看门狗触发，强制退出")
        os._exit(0)
    threading.Thread(target=_watchdog, daemon=True).start()
    for t in threads:
        t.join()
    wins = [f"{hb.ACCOUNTS[a]['label']}({r['court']} {r['hour']} {r['tradeNo']})"
            for a, r in results.items() if r.get("ok")]
    log(f"结束：{'、'.join(wins) if wins else '无'}")
    log("进程结束")
    sys.stdout.flush()
    os._exit(0)      # Playwright 的 browser.close() 在弹窗场景会卡死，直接退出


if __name__ == "__main__":
    main()
