#!/usr/bin/env python3
"""早上七点预约抢场（复制自 auto_grabber.py，原脚本保持不动）。

每天早上 07:00 场馆系统放出"两天后"的可预约场地。本脚本：
  1. 启动后先等待到当天 07:00（提前 5 分钟开始热身轮询）；
  2. 目标日期 = 启动当天 + 2 天，抢当晚 20:00-22:00 两小时：
     - 优先 20:00+21:00 同一场地连续两小时（一单）；
     - 抢不到同场连订时分别下两单凑满两小时（singles 配额 2）；
  3. 下单不支付，成功后立即大象通知（含订单号），由用户自行支付；
  4. 抢到后自动退出；全天未抢到则 22:10 自动退出。

用法（账号信息通过环境变量或命令行参数提供）：
  nohup python3 早上七点预约抢场.py > morning_grabber.log 2>&1 &
"""

import argparse
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent

# 真实账号信息只通过本地环境变量或命令行参数提供。
USERNAME = os.environ.get("BUAA_USERNAME", "")
PASSWORD = os.environ.get("BUAA_PASSWORD", "")
PHONE = os.environ.get("BUAA_PHONE", "")
BUDDY_IDS = os.environ.get("BUAA_BUDDY_IDS", "")
ACCOUNT_LABEL = os.environ.get("BUAA_ACCOUNT_LABEL", "")
SITE = 38

INIT_SCRIPT = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.chrome = window.chrome || {runtime: {}};
Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
// 记录最近一次 day/info 响应码：408=访问频繁限流（2026-10-10 晨战教训：
// 六路 0.5s 连发引爆限流，表格全程加载不出来且封禁持续数小时）
(function () {
  const XOpen = XMLHttpRequest.prototype.open;
  const XSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (m, u) {
    this.__url = String(u || ''); return XOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function () {
    this.addEventListener('load', function () {
      try {
        if (this.__url && this.__url.indexOf('day/info') !== -1 && this.responseText) {
          const b = JSON.parse(this.responseText);
          window.__lastDayInfo = {t: Date.now(), code: b.code, msg: b.message};
        }
      } catch (e) {}
    });
    return XSend.apply(this, arguments);
  };
})();
"""


def log(message):
    print(f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] {message}", flush=True)



def _wait_cas_redirect(page, tries=3, per_try_s=20):
    """反复打 manageLogin，直到真的跳到 sso.buaa.edu.cn；返回 CAS URL，失败返回 None。

    站点在后端抖动时会回 502/200 错误页而不跳转（2026-10-28 00:18 实测），
    单次 goto 就判断「有没有会话」会误判，所以这里重试到拿到真实跳转为止。
    """
    for i in range(tries):
        try:
            page.goto("https://cgyy.buaa.edu.cn/venue-server/sso/manageLogin",
                      wait_until="domcontentloaded", timeout=60000)
        except Exception as e:
            log(f"manageLogin 打开失败（{i+1}/{tries}）：{str(e)[:60]}")
            time.sleep(2)
            continue
        for _ in range(per_try_s * 2):
            if "sso.buaa.edu.cn" in page.url:
                return page.url
            time.sleep(0.5)
        try:
            body = (page.content() or "")[:120].replace("\n", " ")
        except Exception:
            body = ""
        log(f"manageLogin 未跳转（{i+1}/{tries}）：{body[:70]!r}")
        time.sleep(2)
    return None


def _has_session(page):
    """到 /venue/login 看前端有没有种出 dataSix —— 比 URL 判断可靠。"""
    try:
        page.goto("https://cgyy.buaa.edu.cn/venue/login",
                  wait_until="domcontentloaded", timeout=60000)
        for _ in range(20):
            if page.evaluate("() => !!localStorage.getItem('dataSix')"):
                return True
            time.sleep(0.5)
    except Exception:
        pass
    return False


def cas_login(page, username, password, site):
    """CAS 登录（唯一必须走浏览器的环节）。

    实验结论（2026-10-09）：SSO + ZTE WAF 只接受真实的表单导航请求 ——
    无论 APIRequestContext 还是页面内同源 fetch，POST /login 一律被静默
    拒绝并重新下发登录页。所以登录保留浏览器表单提交，其余环节（切日期、
    表格轮询、候选项扫描、下单）全部走页面 XHR 接口。

    弱密码警告页："忽略一次"按钮带 4~5 秒倒计时，期间 disabled 且 DOM
    不停重渲染，Playwright 的 page.click() 动作性检查会超时 —— 必须
    等待解锁后用 DOM 原生 click()。
    """
    url = _wait_cas_redirect(page)
    if url is None:
        # 2026-10-28 00:18 实测踩坑：后端瞬时 502 / 200 错误页时，manageLogin 的 URL
        # 停在自身，旧逻辑直接当「已有会话」跳过登录 —— 实际是没登录，dataSix 永远不种，
        # 整场静默挂掉。现在改成按结果判定：/venue/login 页面真的种出 dataSix 才算有会话。
        if _has_session(page):
            log("已有会话（dataSix 已在），跳过 CAS 登录")
        else:
            raise RuntimeError("无法进入 CAS 登录页（manageLogin 无跳转且无有效会话）")
    else:
        if "dev=1" not in url:
            sep = "&" if "?" in url else "?"
            page.goto(url + sep + "dev=1", wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector('input[name="username"]', timeout=15000)
        page.fill('input[name="username"]', username, timeout=10000)
        page.fill('input[name="password"]', password, timeout=10000)
        # 用原生表单导航提交（绕过 jQuery 对 form.submit 的覆盖；两个账号均验证可用）
        page.evaluate(
            "() => { const f = document.querySelector('form');"
            " HTMLFormElement.prototype.submit.call(f); }")
        # 弱密码警告页处理：等 "忽略一次" 解锁后 DOM 原生点击
        try:
            page.wait_for_selector("#btnSkip", timeout=8000)
            for _ in range(30):
                if page.locator("#btnSkip").is_enabled():
                    break
                time.sleep(0.5)
            page.evaluate(
                "() => document.querySelector('#btnSkip') && document.querySelector('#btnSkip').click()")
            log("weak-password warning skipped via #btnSkip")
        except Exception as e:
            log(f"无 #btnSkip（可能无警告页）: {str(e)[:60]}")
        # 等 CAS 票据跳转离开 SSO（最多 30s）
        for _ in range(30):
            time.sleep(1)
            if "sso.buaa.edu.cn" not in page.url:
                break
        log("cas login done")
    # venue/login：前端 JS 种 dataSix（账号2实测需 ~15s 且会自动跳转 home）
    page.goto("https://cgyy.buaa.edu.cn/venue/login",
              wait_until="domcontentloaded", timeout=60000)
    seeded = False
    for _ in range(60):
        try:
            if page.evaluate("() => !!localStorage.getItem('dataSix')"):
                seeded = True
                break
        except Exception:
            pass  # 页面自动跳转销毁执行上下文属正常
        time.sleep(0.5)
    log(f"dataSix seeded: {seeded} (url={page.url[:50]})")
    # 角色选择（部分账号渲染 .list-button；出现则点第一个）
    try:
        page.wait_for_selector(".list-button button", timeout=3000)
        page.evaluate(
            "() => { const b = document.querySelector('.list-button button');"
            " b && b.click(); }")
        page.wait_for_timeout(1500)
        log("role chosen")
    except Exception:
        pass
    # 预订页（SPA 自身可能并发跳转导致 ERR_ABORTED，重试兜底）
    for _ in range(3):
        try:
            page.goto(f"https://cgyy.buaa.edu.cn/venue/venue-reservation/{site}",
                      wait_until="domcontentloaded", timeout=60000)
            break
        except Exception as e:
            log(f"goto 预订页被中断（{str(e)[:60]}），重试")
            time.sleep(1)
    page.wait_for_selector(".fullHeight", timeout=30000)
    # 等 Vue 预订组件挂载（day/info 等接口都挂在它的 commonMethods 上）
    for _ in range(30):
        if page.evaluate(
                "() => { const r = document.querySelector('.fullHeight');"
                " if (!r || !r.__vue__) return false;"
                " const walk = n => !n ? [] : [n, ...[].concat(...(n.$children || []).map(walk))];"
                " return walk(r.__vue__).some(v => v.$options &&"
                " v.$options.name === 'reservationStepOne'); }"):
            break
        time.sleep(0.5)
    log("reservation page ready")


POLL_JS = """
async (args) => {
  const root = document.querySelector('.fullHeight');
  if (!root || !root.__vue__) throw new Error('vue app not ready');
  const walk = node => !node ? [] : [node, ...(node.$children || []).flatMap(walk)];
  const vm = walk(root.__vue__).find(n => n.$options && n.$options.name === 'reservationStepOne');
  if (!vm) throw new Error('reservationStepOne not found');
  const cm = vm.commonMethods;
  const call = (path, data, type) => new Promise((resolve) => {
    cm.emitAjax({ path, data, type: type || 'POST', notPopUp: true,
      success: d => resolve({ok: true, data: d || {}}),
      error: e => resolve({ok: false, error: e}) });
  });
  const day = await call('/api/reservation/day/info', {
    venueSiteId: args.site, searchDate: args.date, reservationType: null, nocache: Date.now() }, 'GET');
  if (!day.ok) return {ok: false, error: String(day.error && (day.error.message || day.error)).slice(0, 200)};
  const info = day.data || {};
  const timeIds = {};
  (info.spaceTimeInfo || []).forEach(t => {
    const m = String(t.beginTime || '').match(/(\\d{1,2}):(\\d{2})/);
    if (m) timeIds[String(Number(m[1])).padStart(2, '0') + ':' + m[2]] = t.id;
  });
  const spaces = (info.reservationDateSpaceInfo || {})[args.date] || [];
  const free = {};
  args.hours.forEach(h => { free[h] = []; });
  for (const space of spaces) {
    if (!space || typeof space !== 'object') continue;
    const name = String(space.spaceName || space.id);
    for (const [hour, tid] of Object.entries(timeIds)) {
      if (!Object.prototype.hasOwnProperty.call(free, hour)) continue;
      const cell = space[String(tid)];
      if (cell && typeof cell === 'object' && String(cell.reservationStatus) === '1') {
        free[hour].push({spaceId: space.id, spaceName: name, timeId: tid});
      }
    }
  }
  return {ok: true, free: free};
}
"""

# 预订功能已按用户要求禁用：只检测空场并发送大象提醒，不再提交任何订单。


def browser_session(page):
    state = page.evaluate("() => ({dataSix: localStorage.getItem('dataSix'), cookies: document.cookie})")
    cookies = page.context.cookies()
    return {
        "cgauthorization": state.get("dataSix"),
        "cookie": "; ".join(f"{c['name']}={c['value']}" for c in cookies),
    }


def court_sort_key(slot):
    digits = "".join(ch for ch in str(slot.get("spaceName", "")) if ch.isdigit())
    return (int(digits) if digits else 10**6, slot.get("spaceId") or 0)


def pick_window(free, hours):
    """Same court free at ALL window hours -> one multi-hour order."""
    hours = [h for h in hours if free.get(h)]
    if len(hours) < 2:
        return None
    maps = [{s["spaceId"]: s for s in free[h]} for h in hours]
    common_ids = set(maps[0])
    for m in maps[1:]:
        common_ids &= set(m)
    if not common_ids:
        return None
    sid = sorted(common_ids, key=lambda i: court_sort_key(maps[0][i]))[0]
    entries = [{"spaceId": sid, "timeId": m[sid]["timeId"]} for m in maps]
    return {"entries": entries, "hours": hours,
            "desc": f"{maps[0][sid]['spaceName']} {hours[0]}-{hours[-1]} 连续{len(hours)}小时"}


def pick_single(free, hours):
    for h in hours:
        slots = sorted(free.get(h) or [], key=court_sort_key)
        if slots:
            s = slots[0]
            return {"entries": [{"spaceId": s["spaceId"], "timeId": s["timeId"]}],
                    "hours": [h], "desc": f"{s['spaceName']} {h} 单小时"}
    return None


def send_daxiang(message):
    try:
        from thursday_watcher import send_daxiang as _send
        _send(message)
        log("daxiang sent")
    except Exception as error:
        log(f"daxiang failed: {error}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--username", default=USERNAME)
    parser.add_argument("--password", default=PASSWORD)
    parser.add_argument("--phone", default=PHONE)
    parser.add_argument("--buddy-ids", default=BUDDY_IDS)
    parser.add_argument("--account-label", default=ACCOUNT_LABEL or None)
    parser.add_argument("--release-hour", type=int, default=7, help="hour when D+2 courts are released")
    parser.add_argument("--days-ahead", type=int, default=2, help="how many days ahead to grab")
    parser.add_argument("--hours", default="20:00,21:00", help="target evening hours")
    parser.add_argument("--target-date", default=None,
                        help="explicit target date YYYY-MM-DD (skip waiting, cruise immediately)")
    parser.add_argument("--rush-interval", type=float, default=4.0, help="poll interval right after release")
    parser.add_argument("--cruise-interval", type=float, default=40.0, help="poll interval afterwards")
    args = parser.parse_args()

    username, password = args.username, args.password
    phone, buddy_ids = args.phone, args.buddy_ids
    if not all((username, password, phone, buddy_ids)):
        parser.error("请通过环境变量或命令行提供 username、password、phone、buddy-ids")
    account_label = args.account_label or username
    hours = args.hours.split(",")

    now = datetime.now()
    if args.target_date:
        target_date = args.target_date
        release_dt = datetime.strptime(target_date, "%Y-%m-%d") - timedelta(days=args.days_ahead)
        release_dt = release_dt.replace(hour=args.release_hour)
    else:
        release_dt = now.replace(hour=args.release_hour, minute=0, second=0, microsecond=0)
        if now >= release_dt:
            # already past today's release -> next run is tomorrow's release
            release_dt += timedelta(days=1)
        target_date = (release_dt + timedelta(days=args.days_ahead)).strftime("%Y-%m-%d")
    state_file = SCRIPT_DIR / f"morning_grabber_state_{target_date}.json"

    log(f"morning grabber: release={release_dt:%Y-%m-%d %H:%M} target={target_date} "
        f"hours={hours} account={account_label}")

    # wait until 5 minutes before release, then start browser + login
    warmup_dt = release_dt - timedelta(minutes=5)
    while datetime.now() < warmup_dt:
        remaining = (warmup_dt - datetime.now()).total_seconds()
        log(f"waiting for warmup, {remaining/60:.1f} min left")
        time.sleep(min(remaining, 300))

    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
            viewport={"width": 1440, "height": 900}, locale="zh-CN",
        )
        context.add_init_script(INIT_SCRIPT)
        page = context.new_page()
        cas_login(page, username, password, SITE)
        log("login complete, standing by for release...")

        done = []
        stop_dt = datetime.strptime(target_date, "%Y-%m-%d").replace(hour=22, minute=10)
        had_free = False   # 纯检测模式：空场从无到有时通知一次，消失后重新武装
        while datetime.now() < stop_dt:
            # interval: rush right after release, cruise later
            since_release = (datetime.now() - release_dt).total_seconds()
            interval = args.rush_interval if since_release < 600 else args.cruise_interval

            try:
                poll = page.evaluate(POLL_JS, {"site": SITE, "date": target_date,
                                               "hours": hours})
            except Exception as error:
                log(f"poll error: {str(error)[:150]}")
                poll = {"ok": False}
            if not poll.get("ok"):
                log(f"poll failed (data may not be released yet): {poll.get('error')}")
                time.sleep(interval)
                continue
            free = {h: v for h, v in (poll["free"] or {}).items() if v}
            if free:
                detail = "，".join(
                    f"{h}时段 {len(v)}块场({'、'.join(sorted(str(s['spaceName']) for s in v))}"
                    for h, v in sorted(free.items()))
                log(f"{target_date}: FREE -> {detail}")
                if not had_free:
                    send_daxiang(
                        f"📣 北航场地空位提醒！\n"
                        f"日期：{target_date}\n"
                        f"空场：{detail}\n"
                        f"手快去 cgyy.buaa.edu.cn -> 预约！")
                    log("daxiang free-slot notice sent")
                    had_free = True
            else:
                summary = ", ".join(f"{h}={len(v)}" for h, v in sorted((poll["free"] or {}).items()))
                log(f"{target_date}: no availability ({summary})")
                had_free = False
            time.sleep(interval)
        log("done, exiting")


if __name__ == "__main__":
    main()
