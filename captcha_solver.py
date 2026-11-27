#!/usr/bin/env python3
"""AJ-Captcha clickWord solver for the BUAA venue site.

Fetches a captcha via /api/captcha/get, locates each wordList character in
the image (color-blob detection + tesseract chi_sim), returns the click
coordinates in wordList order.
"""
import base64
import colorsys
import io
import json
import os
import sys
import time
import threading
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from thursday_watcher import make_sign, API_BASE, APP_KEY, USER_AGENT

import numpy as np
from PIL import Image
import pytesseract


# ---------- 真实字形样本库（模板自举） ----------
# 字体模板只能“猜”字形，真实字形样本能“对上”字形。
# 每次 check 通过 = 一组可信标注（wordList 顺序已服务端验过），把当时切出的
# 真实笔画落盘；下次遇到同字直接用真实样本算 IoU，比系统字体模板稳得多。
# 这不是神经网络训练（每字样本量不够），是“模板自举”：库里每个样本就是一
# 个现成模板，带真实描边/角度/笔画粗细。
GLYPH_DB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "glyph_db")
GLYPH_MAX_PER_CHAR = 10    # 每字最多存 10 个多样性样本（控制匹配成本）
GLYPH_SIZE = 40            # 归一化边长
_GLYPH_CACHE = {}
_GLYPH_LOCK = threading.Lock()
_LAST_INKS = []            # 最近一次 classify 的 [(char, ink)]，check 通过后入库
_LAST_CONF = 0.0          # 最近一次 classify 的置信度（各块 top1-top2 分差的最小值）


def _norm_glyph(ink):
    h, w = ink.shape[:2]
    if h < 4 or w < 4:
        return None
    img = Image.fromarray((ink.astype(np.uint8) * 255))
    return np.asarray(img.resize((GLYPH_SIZE, GLYPH_SIZE))) > 127


def load_glyph_lib(char):
    """返回某字的真实字形样本列表（内存缓存 + 磁盘 npz）。"""
    with _GLYPH_LOCK:
        if char in _GLYPH_CACHE:
            return _GLYPH_CACHE[char]
    arrs = []
    p = os.path.join(GLYPH_DB_DIR, f"{ord(char):05x}.npz")
    try:
        if os.path.exists(p):
            with np.load(p) as z:
                arrs = [z[k] for k in z.files]
    except Exception:
        arrs = []
    with _GLYPH_LOCK:
        _GLYPH_CACHE[char] = arrs
    return arrs


def save_glyph(char, ink):
    """存入一个可信字形样本；去重 + 上限控制。返回是否新增。"""
    g = _norm_glyph(ink)
    if g is None:
        return False
    lib = load_glyph_lib(char)
    for old in lib:
        if old.shape == g.shape:
            inter = int((old & g).sum())
            union = int((old | g).sum())
            if union and inter / union > 0.90:
                return False      # 同一字形换个颜色/位置重复出现，不重复入库
    if len(lib) >= GLYPH_MAX_PER_CHAR:
        return False
    try:
        os.makedirs(GLYPH_DB_DIR, exist_ok=True)
        p = os.path.join(GLYPH_DB_DIR, f"{ord(char):05x}.npz")
        lib = lib + [g]
        tmp = p + ".tmp.npz"
        np.savez_compressed(tmp, **{f"a{i}": a for i, a in enumerate(lib)})
        os.replace(tmp, p)
    except Exception:
        return False
    with _GLYPH_LOCK:
        _GLYPH_CACHE[char] = lib
    return True


def collect_last_solution():
    """check 通过后调用：把本次的三个真实字形存入样本库。"""
    added = 0
    for char, ink in list(_LAST_INKS):
        if ink is not None and save_glyph(char, ink):
            added += 1
    return added


def glyph_db_stats():
    if not os.path.isdir(GLYPH_DB_DIR):
        return []
    rows = []
    for f in sorted(os.listdir(GLYPH_DB_DIR)):
        if not f.endswith(".npz"):
            continue
        try:
            char = chr(int(f.split(".")[0], 16))
            with np.load(os.path.join(GLYPH_DB_DIR, f)) as z:
                rows.append((char, len(z.files)))
        except Exception:
            continue
    return rows


# ---------- 验证码请求主动限速（令牌桶） ----------
# 实测（2026-10-20）：限频约 10 次/分钟即封；封后窗口内任何请求都会继续撞。
# 主动限制到 10 次/65s（2026-10-22 从 8 上调：4 张票的完整链路就要 8 次），
# 超出的自动排队不硬撞，不烧封禁窗口。
class _CaptchaRateLimiter:
    """对 /api/captcha/* 请求做全局滑窗限速；其它接口不限。"""

    def __init__(self, max_calls=10, window=65.0):
        self.max_calls = max_calls
        self.window = window
        self.calls = []
        self.lock = threading.Lock()
        self.total_wait = 0.0

    def acquire(self, path, max_wait=None):
        if "/api/captcha/" not in path:
            return
        while True:
            with self.lock:
                now = time.time()
                self.calls = [t for t in self.calls if now - t < self.window]
                if len(self.calls) < self.max_calls:
                    self.calls.append(now)
                    return
                wait = self.window - (now - self.calls[0])
            # 2026-10-24 07:00：排队 46.8s 才拿到票，等于开枪失败。开抢窗口内
            # 宁可立刻认输换场/停号，也不要挂在这里等（limit 由调用侧适时设定）。
            if max_wait is not None and wait > max_wait:
                raise RuntimeError(
                    f"验证码次数超出限制（本地限频：需等 {wait:.0f}s > {max_wait:.0f}s）")
            time.sleep(max(0.5, wait) if max_wait is None else max(0.2, min(wait, max_wait)))

    def stats(self):
        with self.lock:
            now = time.time()
            self.calls = [t for t in self.calls if now - t < self.window]
            return {"recent": len(self.calls), "max": self.max_calls,
                    "window": self.window}

    def remaining(self):
        """当前滑窗还剩几次 captcha 调用额度（一次解票 = get + check = 2 次）。"""
        return self.max_calls - self.stats()["recent"]


# 限频按【账号】分桶：实测 10 次/分钟是按账号（用户会话）算的。2026-10-24 10:18
# 演练里两个账号共用一个全局桶，一个账号的补救把桶吃光，另一个账号将无法解票。
# 同时保留一个更宽松的全局兜底（14/65s），防止真的按 IP 计数时把两号一起送进黑屋。
_CAP_LIMITERS = {}
_CAP_LIMITERS_LOCK = threading.Lock()
# 2026-11-06 用户拍板：保留 attempts=2（一块场地最多 2 张票），把额度放开——
#   每账号 6 → 10 次/分钟（5 张票），全局兜底 9 → 14 次/分钟（7 张票）。
# 背景：11-06 早上一个账号把 6 次全烧在 2号（6111 + 一张失败 + 一张成功），
#       补位查到 5号/9号 空着却没额度可用，满馆空位空手而归。
# 已知风险（保留记录）：11-03 实测服务端对同一出口 IP 约 10 次/分钟就回
#       「验证码次数超出限制」。本地放到 16 意味着第 11 次起大概率被服务端拒；
#       那种情况会立即 break（CAP_MAX_WAIT 已设，不睡 30s），不会卡住开火窗口。
_CAP_GLOBAL = _CaptchaRateLimiter(max_calls=14, window=65.0)
_CAP_TLS = threading.local()


def set_account(key):
    """设置当前线程所属账号（限频分桶依据）。每个 worker 线程进岗时调一次。"""
    _CAP_TLS.key = str(key)


def _limiter():
    key = getattr(_CAP_TLS, "key", "default")
    with _CAP_LIMITERS_LOCK:
        lim = _CAP_LIMITERS.get(key)
        if lim is None:
            lim = _CAP_LIMITERS[key] = _CaptchaRateLimiter(max_calls=10, window=65.0)  # 5 张票（2026-11-06 用户定：6→10）
        return lim


def cap_remaining():
    """本账号当前滑窗还剩几次 captcha 调用（一次解票 = get + check = 2 次）。"""
    return _limiter().remaining()


def cap_remaining_both():
    """本账号桶与全局兜底桶里更紧的那个剩余额度。

    2026-11-03：服务器实测还有一层「按出口 IP 约 10 次/分钟」的红线，两号共享。
    只按账号余额判断会误判 —— 账号自己还有 6 次，但全局只剩 1 次时照样一解就被拒。
    """
    return min(_limiter().remaining(), _CAP_GLOBAL.remaining())


def _acquire_captcha(path):
    _limiter().acquire(path, CAP_MAX_WAIT)
    _CAP_GLOBAL.acquire(path, CAP_MAX_WAIT)


# 开抢窗口内允许的最长排队秒数（None = 一直等）。http_battle 开火前会设成 12s：
# 用户口径（2026-10-24）：放号后约 **20s** 才抢完，不是 1-2s。所以排十几秒队仍有意义，
# 只要别排到 30s+ 把窗口耗光（原来 3s 太保守，等于自废武功）。
CAP_MAX_WAIT = None
# 2026-10-22 定档 10 次/65s：双账号×双线程（首发+备胎）同时开火需要 4 张票
# = 预解 4 次 get + T0 4 次 check = 8 次；旧值 8 会把最后一张挤进队列（19:47 演练
# 实测备胎排队 32.5s 才拿到票，等于开枪失败）。服务端提示阈值约 10 次/分钟，
# 故取 10 为上限，只为一次开火留 2 次 OCR 重试余量，不含额外探测。


def api_get(path, params, settings, timeout=15):
    # 限频只针对 captcha 接口：day/info 等业务接口走同一个令牌桶会把开火瞬间
    # 的 4 张票 + 4 次订单查询完全串行化（2026-10-23 07:00 实测 day/info 排队 16-33s）
    if path.startswith("/api/captcha/"):
        _acquire_captcha(path)
    ts = int(time.time() * 1000)
    full = dict(params)
    full["nocache"] = ts
    sign = make_sign(ts, path, full)
    url = f"{API_BASE}{path}?{urllib.parse.urlencode(full)}"
    req = urllib.request.Request(url, headers={
        "app-key": APP_KEY, "timestamp": str(ts), "sign": sign,
        "cgauthorization": settings["cgauthorization"], "Cookie": settings["cookie"],
        "User-Agent": USER_AGENT,
    }, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def api_post(path, fields, settings, timeout=15):
    if path.startswith("/api/captcha/"):
        _acquire_captcha(path)
    ts = int(time.time() * 1000)
    sign = make_sign(ts, path, {k: v for k, v in fields.items() if v not in (None, "")})
    url = f"{API_BASE}{path}"
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data, headers={
        "app-key": APP_KEY, "timestamp": str(ts), "sign": sign,
        "cgauthorization": settings["cgauthorization"], "Cookie": settings["cookie"],
        "User-Agent": USER_AGENT,
        "Content-Type": "application/x-www-form-urlencoded",
    }, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


CAP_HTTP_TIMEOUT = 8      # captcha 请求超时。开抢窗口内 http_battle 会收紧到 2.5s：
                          # 2026-10-24 08:57 演练，账号1 开局一张票 get 挂到 8s 才超时，
                          # 整个首发线程死掉、备胎还被 cap_lock 堵在后面 9s —— 窗口全废。


def fetch_captcha(settings, timeout=None):
    timeout = timeout or CAP_HTTP_TIMEOUT
    ts = int(time.time() * 1000)
    body = api_get("/api/captcha/get",
                   {"captchaType": "clickWord", "clientUid": "", "ts": ts}, settings,
                   timeout=timeout)
    fetched_at = time.time()   # 图片抓取时刻：服务端 TTL 从这里起算（不是解出时刻）
    rep = (body.get("data") or {}).get("repData") or {}
    if not rep.get("token"):
        raise RuntimeError(f"captcha/get failed: {body}")
    rep["_fetched_at"] = fetched_at
    return rep


def locate_characters(png_bytes, relaxed=False):
    """Return list of (char, cx, cy) for each saturated text blob.

    relaxed=True: lower saturation threshold + wider size bounds, used as a
    fallback when the strict pass loses a glyph to background overlap.
    """
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    arr = np.asarray(img).astype(float) / 255.0
    h, w = arr.shape[:2]
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1e-6), 0)
    # text glyphs are saturated (blue/red) against a photo background
    if relaxed:
        mask = (sat > 0.42) & (mx > 0.25)
        min_area, min_dim, max_dim, min_pts = 60, 10, 95, 60
    else:
        mask = (sat > 0.55) & (mx > 0.3)
        min_area, min_dim, max_dim, min_pts = 120, 12, 70, 120
    # 按色相分带分别做连通域：字形是单一实色，而背景物体（植物/山）
    # 是另一种颜色，分带可防止字符与贴身的背景连成大块被尺寸过滤丢掉。
    # 用 30° 步进 60° 带宽的重叠分带：字形色相跨边界时完整落入相邻带，
    # 不会拆成两个碎片；重复检出的 blob 靠质心去重。
    # 超大组件（饱和蓝天 v≈0.89 会把贴天字形焊成整片）按亮度二次分割：
    # 字形笔画更暗（v 0.57-0.87），剔掉 v>SKY_V 的天空像素后字形自然分离
    hue_full = _hue(arr)
    v_full = mx
    SKY_V = 0.86
    blobs = []

    def _emit(comp, kind, depth):
        ys, xs = np.where(comp)
        if len(xs) < min_area:
            return
        bw = xs.max() - xs.min() + 1
        bh = ys.max() - ys.min() + 1
        if bw < min_dim or bh < min_dim:
            return
        if bw > max_dim or bh > max_dim:
            if depth == 0:
                sub = comp & (v_full < SKY_V)
                if sub.sum() >= min_area:
                    LABEL(sub, kind, depth + 1)
            return
        blobs.append((xs.mean(), ys.mean(), xs.min(), ys.min(), xs.max(), ys.max(),
                      len(xs), comp))

    def _label_scipy(bm, kind, depth):
        labeled, n = ndimage.label(bm)
        for idx in range(1, n + 1):
            _emit(labeled == idx, kind, depth)

    def _label_bfs(bm, kind, depth):
        visited = np.zeros_like(bm, dtype=bool)
        for yy in range(h):
            for xx in range(w):
                if bm[yy, xx] and not visited[yy, xx]:
                    stack = [(yy, xx)]
                    visited[yy, xx] = True
                    pts = []
                    while stack:
                        cy, cx = stack.pop()
                        pts.append((cy, cx))
                        for dy in (-1, 0, 1):
                            for dx in (-1, 0, 1):
                                ny, nx = cy + dy, cx + dx
                                if 0 <= ny < h and 0 <= nx < w and bm[ny, nx] \
                                        and not visited[ny, nx]:
                                    visited[ny, nx] = True
                                    stack.append((ny, nx))
                    if len(pts) < min_pts:
                        continue
                    comp = np.zeros_like(bm)
                    comp[[p[0] for p in pts], [p[1] for p in pts]] = True
                    _emit(comp, kind, depth)

    LABEL = None
    try:
        from scipy import ndimage
        LABEL = _label_scipy
    except ImportError:
        LABEL = _label_bfs
    for b in range(12):
        lo, hi = b * 30, b * 30 + 60
        bm = mask & (((hue_full >= lo) & (hue_full < hi)) |
                     ((hi > 360) & (hue_full < hi - 360)))
        if bm.sum() >= min_area:
            LABEL(bm, "main", 0)
    # 质心去重（重叠分带会重复检出同一字形）
    dedup = []
    for blb in blobs:
        if all((blb[0] - d[0]) ** 2 + (blb[1] - d[1]) ** 2 > 100 for d in dedup):
            dedup.append(blb)
    blobs = dedup
    return img, blobs


FONT_CANDIDATES = [
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
]

# ---- 字体模板缓存（性能优化）：渲染+旋转结果按 (char, font, angle) 缓存，
# 内存字典 + 磁盘 pickle 持久化，进程重启后秒加载 ----
import os
import pickle

_TEMPLATE_CACHE = {}
_FONT_OBJ_CACHE = {}
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "captcha_glyph_cache.pkl")


def _load_disk_cache():
    global _TEMPLATE_CACHE
    try:
        if os.path.exists(CACHE_FILE):
            with open(CACHE_FILE, "rb") as f:
                _TEMPLATE_CACHE = pickle.load(f)
    except Exception:
        _TEMPLATE_CACHE = {}


def _save_disk_cache():
    try:
        with open(CACHE_FILE, "wb") as f:
            pickle.dump(_TEMPLATE_CACHE, f, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception:
        pass


_load_disk_cache()


def render_glyph(char, px, font_path):
    from PIL import ImageFont, ImageDraw
    key = (font_path, px)
    font = _FONT_OBJ_CACHE.get(key)
    if font is None:
        font = ImageFont.truetype(font_path, px)
        _FONT_OBJ_CACHE[key] = font
    img = Image.new("L", (px * 3, px * 3), 0)
    draw = ImageDraw.Draw(img)
    draw.text((px, px), char, fill=255, font=font)
    bbox = img.getbbox()
    if not bbox:
        return None
    return img.crop(bbox)


def get_rotated_templates(char):
    """Return {(font_idx, angle): PIL binary glyph} for char, cached in memory+disk."""
    entries = []
    for font_idx, font_path in enumerate(FONT_CANDIDATES):
        for angle in range(0, 360, 10):
            ck = (char, font_idx, angle)
            tpl = _TEMPLATE_CACHE.get(ck)
            if tpl is None:
                try:
                    glyph = render_glyph(char, 48, font_path)
                except Exception:
                    glyph = None
                if glyph is None:
                    tpl = False   # negative cache marker
                else:
                    tpl = glyph.rotate(angle, expand=True, resample=Image.BICUBIC)
                _TEMPLATE_CACHE[ck] = tpl
                entries.append(True)
            if tpl:
                yield ck, tpl
    if entries:
        _save_disk_cache()


def merge_blobs(blobs):
    """Merge blobs whose bounding boxes are close (split glyph pieces).

    两条硬约束（2026-10-22 失败样本定位）：
    - 间距收到 8px：相邻两个字间距通常 >10px，12px 会把两个字焊成一块
      （实测出现过 96x36 的合并块，质心落在两字之间，点击必错）。
    - 合并后尺寸上限 58px：单字实测 32-42px，超限即视为焊死，放弃合并。
    """
    MERGE_MAX_DIM = 58
    gap = 8
    changed = True
    boxes = [list(b[2:6]) for b in blobs]
    while changed:
        changed = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if not (a[2] + gap < b[0] or b[2] + gap < a[0]
                        or a[3] + gap < b[1] or b[3] + gap < a[1]):
                    nx0, ny0 = min(a[0], b[0]), min(a[1], b[1])
                    nx1, ny1 = max(a[2], b[2]), max(a[3], b[3])
                    if (nx1 - nx0 + 1) > MERGE_MAX_DIM or (ny1 - ny0 + 1) > MERGE_MAX_DIM:
                        continue
                    boxes[i] = [nx0, ny0, nx1, ny1]
                    boxes.pop(j)
                    changed = True
                    break
            if changed:
                break
    merged = []
    for x0, y0, x1, y1 in boxes:
        merged.append(((x0 + x1) / 2, (y0 + y1) / 2, x0, y0, x1, y1, (x1 - x0) * (y1 - y0)))
    return merged


def _hue(arr):
    """HSV hue (0-360) from RGB array in [0,1]."""
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    delta = mx - mn
    hue = np.zeros_like(mx)
    nz = delta > 1e-9
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    i = (mx == r) & nz
    hue[i] = (60 * ((g[i] - b[i]) / delta[i])) % 360
    i = (mx == g) & nz
    hue[i] = 60 * ((b[i] - r[i]) / delta[i]) + 120
    i = (mx == b) & nz
    hue[i] = 60 * ((r[i] - g[i]) / delta[i]) + 240
    return hue


def _hue_circ_diff(a, b):
    d = abs(a - b) % 360
    return min(d, 360 - d)


def _blob_ink_candidates(img, x0, y0, x1, y1, sat_th=0.5, max_k=3):
    """Return candidate binary ink masks of a blob crop.

    Characters can sit on saturated photo objects (plant/mountain) whose hue
    dominates the crop, so a single dominant-hue filter can keep the background
    and drop the glyph. Instead, take the top-K distinct hue bins and build one
    mask per bin; the caller scores all candidates and keeps the best IoU.
    """
    pad = 2
    crop = img.crop((max(0, x0 - pad), max(0, y0 - pad),
                     min(img.width, x1 + pad), min(img.height, y1 + pad)))
    arr = np.asarray(crop).astype(float) / 255.0
    mx = arr.max(axis=2)
    mn = arr.min(axis=2)
    sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1e-6), 0)
    ink = (sat > sat_th) & (mx > 0.3)
    if ink.sum() < 30:
        return []
    hue = _hue(arr)
    hv = hue[ink]
    hist, _ = np.histogram(hv, bins=36, range=(0, 360))
    order = hist.argsort()[::-1]
    top = order[0]
    bins = [top]
    for bidx in order[1:]:
        if len(bins) >= max_k:
            break
        if hist[bidx] < max(60, 0.2 * hist[top]):
            break
        # 相邻 bin 视为同一色团，跳过
        if min(abs(int(bidx) - t) for t in bins) <= 1 or \
           min(abs(int(bidx) - t) for t in bins) >= 35:
            continue
        bins.append(bidx)
    ys, xs = np.where(ink)
    cands = []
    for bidx in bins:
        lo, hi = bidx * 10, bidx * 10 + 10
        # 圆周距离窗口 ±45°
        centers = (np.floor(hv / 10).astype(int) * 10 + 5)
        d = np.abs(centers - (lo + 5)) % 360
        d = np.minimum(d, 360 - d)
        keep = d < 45
        if keep.sum() < 30:
            continue
        m = np.zeros_like(ink)
        m[ys[keep], xs[keep]] = True
        yy, xx = np.where(m)
        if len(xx) < 30:
            continue
        cands.append(m[yy.min():yy.max() + 1, xx.min():xx.max() + 1])
    return cands


def _blob_ink(img, x0, y0, x1, y1, sat_th=0.5):
    """Dominant-hue ink mask (first candidate); kept for debugging/compat."""
    cands = _blob_ink_candidates(img, x0, y0, x1, y1, sat_th=sat_th, max_k=1)
    return cands[0] if cands else None


def _local_ink(img, x0, y0, x1, y1, sat_th=0.45):
    """在 bbox 内用局部饱和度二值化重提笔画（剔除贴边的描边框线）。

    背景：部分素材在字形外套一圈高亮描边框，连通域只会拿到“空框”
    （像素数≈周长，fill≈0.1），拿空框比模板 IoU 全是噪声。
    """
    arr = np.asarray(img.convert("RGB")).astype(float) / 255.0
    reg = arr[max(0, y0):y1 + 1, max(0, x0):x1 + 1]
    if reg.size == 0:
        return None
    mx = reg.max(axis=2)
    mn = reg.min(axis=2)
    sat = np.where(mx > 0, (mx - mn) / np.maximum(mx, 1e-6), 0)
    m = (sat > sat_th) & (mx > 0.30)
    m[:2, :] = False
    m[-2:, :] = False
    m[:, :2] = False
    m[:, -2:] = False
    if m.sum() < 40:
        return None
    ys, xs = np.where(m)
    return m[ys.min():ys.max() + 1, xs.min():xs.max() + 1]


def _score_blob(img, box, word_list, sat_th=0.5):
    """Return (scores_dict, cx, cy, mass) for one blob box, or None.

    Prefer the blob's own component mask (hue-banded segmentation already
    isolated the glyph); fall back to hue-candidate filtering on the crop for
    merged blobs that carry no mask.
    """
    cx, cy, x0, y0, x1, y1, npix = box[:7]
    if len(box) >= 8 and box[7] is not None:
        comp = box[7]
        sub = comp[max(0, y0):y1 + 1, max(0, x0):x1 + 1]
        ys, xs = np.where(sub)
        if len(xs) < 30:
            return None
        ink = sub[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
        # 空框/稀疏碎片（描边框、被色相带切碎的残边）：改用局部重提的笔画
        if ink.sum() / max(ink.size, 1) < 0.18:
            alt = _local_ink(img, x0, y0, x1, y1)
            if alt is not None and alt.sum() > ink.sum():
                ink = alt
        cands = [ink]
    else:
        # 无 mask 的合并 blob：用主导色相单一候选（多色相残缺 mask 会被简单字
        # 模板虚高命中，见"等/一"调包案例）
        cands = _blob_ink_candidates(img, x0, y0, x1, y1, sat_th=sat_th, max_k=1)
    if not cands:
        return None
    ink = cands[0]
    mass = int(ink.sum())
    metrics = (int(ink.shape[1]), int(ink.shape[0]),
               round(float(ink.mean()), 3))
    scores = {}
    for char in set(word_list):
        best = 0.0
        for ck, tpl in get_rotated_templates(char):
            g = np.asarray(tpl) > 128
            gy, gx = np.where(g)
            if len(gx) < 20:
                continue
            g = g[gy.min():gy.max() + 1, gx.min():gx.max() + 1]
            for ink in cands:
                bh, bw = ink.shape[0], ink.shape[1]
                gimg = Image.fromarray((g * 255).astype(np.uint8)).resize((bw, bh))
                gm = np.asarray(gimg) > 128
                inter = (gm & ink).sum()
                union = (gm | ink).sum()
                if union:
                    v = inter / union
                    if v > best:
                        best = v
        scores[char] = best
        # 真实字形样本（自举模板）：和字体模板取 max。真实样本带真实描边/
        # 笔画粗细/角度，IoU 天然比系统字体高，会自然接管主导权
        for cand in load_glyph_lib(char):
            for ink in cands:
                bh, bw = ink.shape[0], ink.shape[1]
                gm = np.asarray(Image.fromarray((cand.astype(np.uint8)) * 255)
                                .resize((bw, bh))) > 127
                inter = int((gm & ink).sum())
                union = int((gm | ink).sum())
                if union and inter / union > scores[char]:
                    scores[char] = inter / union
    return scores, cx, cy, mass, metrics, ink


def _greedy_assign(scored, word_list, med_w=None, med_h=None):
    """Greedy strongest-pair assignment. Returns (assigned dict, used blob idx).

    加权：分数 × 尺寸一致性 × 填充率合理性。实测噪声块的特征是
    “尺寸明显偏小（花蕊 19x22）或偏大（焊死的 96x36 合并块）”、“填充率过高
    （实心花/山 >0.64）”，字形则集中在 fill 0.2-0.55、尺寸与同伴一致。
    """
    pairs = []
    for i, item in enumerate(scored):
        if item is None:
            continue
        scores, cx, cy, mass = item[:4]
        metrics = item[4] if len(item) > 4 else None
        pen = 1.0
        if metrics:
            w, h, fill = metrics
            if med_w and med_h:
                rw, rh = w / med_w, h / med_h
                if rw < 0.72 or rw > 1.42 or rh < 0.72 or rh > 1.42:
                    pen *= 0.45
            # 2026-11-03 19:53 真实失败样本取证定案：fill 上限 0.64 会把**密笔画的
            # 真字**当噪声压掉（“跟”33x33 fill=0.68 → 分数被乘 0.55 从 0.716 掉到
            # 0.394，输给 fill=0.35 的诱饵块 0.486），6111 由此产生。改 0.72 后：
            # 9 张已判通过的样本坐标零变化，该失败样本的“跟”回到真字。
            if fill > 0.72 or fill < 0.10:
                pen *= 0.55
        for char, sc in scores.items():
            pairs.append((sc * pen, i, char, cx, cy))
    pairs.sort(reverse=True)
    assigned = {}
    used_blobs, used_chars = set(), set()
    used_pts = []
    char_idx = {}
    for sc, i, char, cx, cy in pairs:
        if i in used_blobs or char in used_chars:
            continue
        # 同一处字形被两个字符抢到：原始块与合并块在 pool 里是两个 index，
        # 光靠 used_blobs 挡不住，必须按坐标去重（实测因此产生重复点 → 6111）
        if any((cx - px) ** 2 + (cy - py) ** 2 < 16 for px, py in used_pts):
            continue
        used_blobs.add(i)
        used_chars.add(char)
        used_pts.append((cx, cy))
        assigned[char] = (cx, cy)
        char_idx[char] = i
    return assigned, used_blobs, char_idx


def classify_blobs(img, blobs, word_list, debug_path=None, sat_th=0.5):
    """Match each blob to a wordList char via rotated-glyph IoU. Return [(char, cx, cy)].

    Strategy: candidates = raw blobs + merged blobs (字形可能被割裂成口+刂两片，
    合并后才能整体匹配；原始 blob 保留以防合并把相邻两个不同字焊死)。
    所有候选统一贪心分配最强对。
    """
    merged = merge_blobs(blobs)
    # 候选池去重（2026-10-27 失败样本 105523 定位）：
    #   merge_blobs 对没合并不的单块也返回一份「无 mask 的纯框」副本，直接
    #   blobs + merged 会让同一处字形进池两次；更坑的是被合并进整字的**碎片**
    #   仍留在池里，贪心分配会把碎片当成另一个字：当时「刚」的下半截被当成「坚」、
    #   顶部干扰字被当成「刚」，两个点的位置全偏、必得 6111。
    #   规则：碎块（被合并框包含 75% 以上）丢掉，与原始块几乎重合的合并副本也丢掉。
    def _box_ov(a, b):
        ix = max(0, min(a[4], b[4]) - max(a[2], b[2]))
        iy = max(0, min(a[5], b[5]) - max(a[3], b[3]))
        amin = min((a[4] - a[2]) * (a[5] - a[3]), (b[4] - b[2]) * (b[5] - b[3]))
        return (ix * iy) / amin if amin else 0.0

    def _box_area(b):
        return (b[4] - b[2]) * (b[5] - b[3])

    pool = []
    for b in blobs:
        if any(_box_ov(b, m) > 0.75 and _box_area(m) > _box_area(b) * 1.2 for m in merged):
            continue      # 已被某个合并整字吞掉的碎片
        pool.append(b)
    for m in merged:
        if any(_box_ov(m, b) > 0.9 and 0.85 < _box_area(m) / max(_box_area(b), 1) < 1.18
               for b in blobs):
            continue      # 未合并不的单块副本（尺寸也必须接近，否则会把合并整字误删）
        pool.append(m)
    scored = [_score_blob(img, b, word_list, sat_th=sat_th) for b in pool]
    # 本图字号的鲁棒估计（取各候选中位，抗噪声孤立块影响）
    dims = [s[4][:2] for s in scored if s]
    med_w = med_h = None
    if dims:
        med_w = float(np.median([d[0] for d in dims]))
        med_h = float(np.median([d[1] for d in dims]))
    assigned, _, char_idx = _greedy_assign(scored, word_list, med_w, med_h)
    if debug_path:
        dbg = img.copy()
        from PIL import ImageDraw
        draw = ImageDraw.Draw(dbg)
        # blob 是 8 元组（末尾带 component mask），不能按 7 个位置解包
        for b in blobs:
            draw.rectangle([b[2], b[3], b[4], b[5]], outline=(0, 255, 0), width=2)
        dbg.save(debug_path)
    out = []
    for char in word_list:
        if char not in assigned:
            raise RuntimeError(
                f"no blob matched {char}; blobs={[(round(b[0],1), round(b[1],1), b[6]) for b in blobs]}"[:400])
        out.append((char, assigned[char][0], assigned[char][1]))
    # 记录本次真的笔画掩码（check 通过后由 collect_last_solution 入库）
    global _LAST_INKS, _LAST_CONF
    try:
        _LAST_INKS = [(c, scored[i][5]) for c, i in char_idx.items()
                      if i < len(scored) and scored[i] is not None]
    except Exception:
        _LAST_INKS = []
    # 置信度：每个候选块 top1 与 top2 的分差，取最小值。分差越小说明“选这个字”
    # 越勉强；失败的 6111 样本可以拿这个数看是不是全卡在低置信上。
    margins = []
    for s in scored:
        if not s:
            continue
        vals = sorted(s[0].values(), reverse=True)
        if len(vals) >= 2:
            margins.append(vals[0] - vals[1])
    _LAST_CONF = round(float(min(margins)), 3) if margins else 0.0
    return out


def dump_evidence(prefix, png, rep, coords, extra=None):
    """把一次解票的原始证据落盘，供失败后复盘（2026-11-03 起生产路径默认开启）。

    产出三份：
      {prefix}_boxed.png  框选图（classify_blobs 画 blob 框）
      {prefix}_raw.png    原图（含干扰背景，最能看清干扰字）
      {prefix}.json       wordList / 提交坐标 / 置信度 / blob 数
    落盘失败不影响抢场（异常全部吞掉）。
    """
    try:
        with open(f"{prefix}_raw.png", "wb") as f:
            f.write(png)
        meta = {
            "ts": time.strftime("%F %T"),
            "wordList": list(rep.get("wordList") or []),
            "coords": coords,
            "conf": float(_LAST_CONF),
            "blobs": len(rep.get("_blob_count") or []),
        }
        if extra:
            meta.update(extra)
        with open(f"{prefix}.json", "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False)
    except Exception:
        pass


def solve(settings, verbose=True, attempts=5, debug_prefix=None):
    last_err = None
    for attempt in range(attempts):
        try:
            rep = fetch_captcha(settings)
            png = base64.b64decode(rep["originalImageBase64"])
            img, blobs = locate_characters(png)
            if verbose:
                print(f"blobs found: {len(blobs)}")
            word_list = rep.get("wordList") or []
            dbg = f"{debug_prefix}_{attempt}.png" if debug_prefix else None
            try:
                matched = classify_blobs(img, blobs, word_list, debug_path=dbg)
            except RuntimeError:
                # 宽松重分割兜底：同一张图不浪费，低阈值+宽尺寸再试一次
                img2, blobs2 = locate_characters(png, relaxed=True)
                if verbose:
                    print(f"relaxed retry: {len(blobs2)} blobs")
                matched = classify_blobs(img2, blobs2, word_list, debug_path=dbg)
            if verbose:
                print("matched:", matched)
            coords = [{"x": round(cx, 1), "y": round(cy, 1)} for (char, cx, cy) in matched]
            if debug_prefix:
                dump_evidence(f"{debug_prefix}_{attempt}", png, rep, coords)
            return rep, coords
        except RuntimeError as error:
            last_err = error
            if verbose:
                print(f"attempt {attempt + 1} failed: {error}")
            time.sleep(0.5)
    raise RuntimeError(f"captcha solve failed after {attempts} attempts: {last_err}")


def decode_variants(img, blobs, png, word_list):
    """同一张图用多组预处理参数各解一次，返回 [(matched, conf, name)]。

    同一张图可以本地反复解、不额外消耗接口调用，所以这是零额度的准确率手段。
    三组参数针对不同的失误类型：
      strict  —— 默认参数，标注干净、笔画完整时最准
      relaxed —— 低饱和度阈值+宽尺寸，笔画被背景压住或字号偏小时能抢回来
      sat62   —— 更高的笔画提取阈值，抑制贴身彩色背景的干扰
    """
    out = []
    for name, relaxed, sat_th in (("strict", False, 0.5),
                                  ("relaxed", True, 0.5),
                                  ("sat62", False, 0.62)):
        try:
            if relaxed:
                im2, b2 = locate_characters(png, relaxed=True)
            else:
                im2, b2 = img, blobs
            m = classify_blobs(im2, b2, word_list, sat_th=sat_th)
            out.append((m, _LAST_CONF, name))
        except RuntimeError:
            continue
    return out


def pick_variant(results):
    """多解结果里选一个：有 >=2 个变体给出相同字序且坐标相近就取它（投票），
    否则取置信度最高的那个。"""
    if not results:
        raise RuntimeError("all decode variants failed")
    if len(results) == 1:
        return results[0]

    def same(a, b):
        if [x[0] for x in a] != [x[0] for x in b]:
            return False
        return all(abs(x[1] - y[1]) < 6 and abs(x[2] - y[2]) < 6
                   for x, y in zip(a, b))

    for _m, _c, _n in results:
        group = [r for r in results if same(_m, r[0])]
        if len(group) >= 2:
            return max(group, key=lambda r: r[1])
    return max(results, key=lambda r: r[1])


def prepare(settings, debug_prefix=None, variants=False):
    """抓图 + 本地解码，但【不 check】，返回 (rep, coords)。

    抢场预解专用：把模板冷启动（服务端来新字时首次渲染 4 字体×36 角度，实测
    最长 8.9s）和 OCR 全部挪到 T0 之前，T0 时刻只剩 check(0.1s) + submit。

    为什么不预解时就 check：实测 token 一旦 check 成功，再次 check 立刻 6111
    （2026-10-22 probe_captcha_ttl.py Q1），说明 check 会改变 token 状态。
    把 check 压到发射前最后一刻，票的可用窗口才最长。
    时效依据：同一张票 get 后 40s 仍能 check 通过（同脚本 Q2，40s 为测试上限）。

    debug_prefix 不为空时保存三份证据，用于分析失败样本：
      *_raw.png 原图（还能看到干扰背景）
      *_boxed.png 检出的 blob 矩形
      *.json wordList / coords / 置信度 / 每个 blob 的框与像素数
    """
    rep = fetch_captcha(settings)
    png = base64.b64decode(rep["originalImageBase64"])
    img, blobs = locate_characters(png)
    word_list = rep.get("wordList") or []
    dbg_path = f"{debug_prefix}_boxed.png" if debug_prefix else None
    if variants:
        # 同一张图多解几次投票，比单次解码更能抵抗参数敏感型失误
        results = decode_variants(img, blobs, png, word_list)
        matched, _conf, _name = pick_variant(results)
        global _LAST_CONF
        _LAST_CONF = _conf
    else:
        try:
            matched = classify_blobs(img, blobs, word_list, debug_path=dbg_path)
        except RuntimeError:
            img2, blobs2 = locate_characters(png, relaxed=True)
            matched = classify_blobs(img2, blobs2, word_list, debug_path=dbg_path)
    coords = [{"x": round(cx, 1), "y": round(cy, 1)} for (char, cx, cy) in matched]
    if debug_prefix:
        try:
            with open(f"{debug_prefix}_raw.png", "wb") as f:
                f.write(png)
            meta = {
                "ts": time.strftime("%F %T"),
                "wordList": list(word_list),
                "coords": coords,
                "conf": float(_LAST_CONF),
                # 必须逐项转成原生类型：blob 里的坐标/像素数是 numpy 标量，
                # json.dump 遇到会抛 TypeError，并把文件写成半截（已踩过一次）
                "blobs": [[float(round(float(b[0]), 1)), float(round(float(b[1]), 1)),
                           int(b[2]), int(b[3]), int(b[4]), int(b[5]), int(b[6])]
                          for b in blobs],
                "token": rep.get("token"),
            }
            with open(f"{debug_prefix}.json", "w") as f:
                json.dump(meta, f, ensure_ascii=False, indent=1)
        except Exception as e:
            print(f"debug save failed: {e}")
    return rep, coords


def check(settings, rep, coords, verbose=True):
    secret = rep["secretKey"]
    token = rep["token"]
    arr_json = json.dumps(coords, separators=(",", ":"))
    encrypted = aes_ecb_encrypt(arr_json, secret)
    body = api_post("/api/captcha/check", {
        "captchaType": "clickWord",
        "pointJson": encrypted,
        "token": token,
    }, settings, timeout=CAP_HTTP_TIMEOUT or 8)
    if verbose:
        print("check:", json.dumps(body, ensure_ascii=False)[:300])
    repcode = (body.get("data") or {}).get("repCode") if isinstance(body.get("data"), dict) else None
    repcode = repcode or body.get("repCode")
    if repcode != "0000":
        raise RuntimeError(f"captcha check failed: {body}")
    verification = aes_ecb_encrypt(f"{token}---{arr_json}", secret)
    return verification


def aes_ecb_encrypt(plain, key):
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad
    raw = key.encode()
    cipher = AES.new(raw, AES.MODE_ECB)
    data = pad(plain.encode(), AES.block_size)
    return base64.b64encode(cipher.encrypt(data)).decode()


def solve_and_check(settings, verbose=True, attempts=8, debug_prefix=None):
    """Fetch -> solve -> check; refetch a fresh captcha whenever any step fails.

    错误分类重试（2026-10-20 优化）：
    - 限频（次数超出限制）：长冷却 30s（等窗口滑过）
    - 识别错（check 6111/验证失败）：快速重取（换一张题，不浪费冷却）
    - 漏检（no blob matched）：快速重取
    """
    last_err = None
    for attempt in range(attempts):
        try:
            rep, coords = solve(settings, verbose=verbose, attempts=1,
                                debug_prefix=f"{debug_prefix}_{attempt}" if debug_prefix else None)
            verification = check(settings, rep, coords, verbose=verbose)
            collect_last_solution()   # 服务端已验过顺序：本次三个字形可信，入库
            return rep, coords, verification
        except Exception as error:
            last_err = error
            msg = str(error)
            if verbose:
                print(f"solve_and_check attempt {attempt + 1} failed: {error}")
            if "本地限频" in msg:
                # 调用侧主动设了 CAP_MAX_WAIT（开抢窗口）：立刻认输，不许睡
                raise RuntimeError(msg) from None
            if "次数超出限制" in msg:
                # 开火窗口（调用侧设了 CAP_MAX_WAIT）里绝不能白睡 30s：
                # 2026-11-03 起 attempts=2，第一张票被拒后若还睡 30s，3 分钟的窗口直接废掉。
                if attempt >= attempts - 1 or CAP_MAX_WAIT is not None:
                    break
                time.sleep(30)      # 限频：等窗口滑过，不再继续烧配额
            elif "重复提交" in msg:
                # 同一账号刚做完 captcha/check，紧接着的 get 会被服务端的
                # 重复提交保护拒掉（data 为空，解出来必然是 6111）。
                # 2026-10-22 19:52 / 21:00 两次演练各撞一次，故退避 1.2s 再取图。
                time.sleep(1.2)
            elif "check failed" in msg:
                time.sleep(0.3)     # 识别错：换一张题快速重试
            else:
                time.sleep(0.5)     # 漏检/其它：稍等重取
    raise RuntimeError(f"solve_and_check failed after {attempts} attempts: {last_err}")


def main():
    settings = {
        "cgauthorization": json.load(open("/tmp/buaa2_state.json"))["access_token"],
        "cookie": json.load(open("/tmp/buaa2_state.json"))["cookie"],
    }
    rep, coords = solve(settings)
    print("coords:", coords)
    verification = check(settings, rep, coords)
    print("VERIFICATION:", verification)
    json.dump({"coords": coords, "verification": verification,
               "token": rep["token"]}, open("/tmp/captcha_solved.json", "w"))


if __name__ == "__main__":
    main()
