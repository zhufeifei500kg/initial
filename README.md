# venue-poller

北航羽毛球场预约实验脚本。本仓库只保留当前快速链路及其依赖，不包含真实账号、会话凭据、历史日志、验证码样本、支付截图或订单材料。

## 文件

- `daily_0700_evening.sh`：每日 06:50 登录、07:00 执行的调度入口。
- `fast_battle.py`：多账号快速预约链路，包含验证码、提交限流及网络层 TTFB 监听。
- `http_battle.py`：场地查询、旧提交链路及公共预约函数。
- `captcha_solver.py`：点选文字验证码识别与字形样本管理。
- `早上七点预约抢场.py`：浏览器登录和页面会话工具。
- `thursday_watcher.py`：公共配置、签名及通知工具。
- `docs/07am-submit-analysis.md`：近期日志与真实提交对照实验记录。

## 安全提醒

这些脚本可能创建真实预约。只应在你有权使用的账号和场馆规则允许的范围内运行。先使用 `--dry-run`，不要自动支付，不要在请求仍在途时盲目重复提交。

`accounts.json`、`.env` 和运行产物均被 Git 忽略，不要把真实凭据写入源码或提交到仓库。

## 环境

建议使用 Python 3.9 或更高版本，并安装 Google Chrome、Tesseract 及中文识别数据。

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# macOS
brew install tesseract tesseract-lang
```

准备本地配置：

```bash
cp accounts.example.json accounts.json
cp .env.example .env
```

编辑 `accounts.json`，填入账号 ID、用户名、密码、手机号、同伴 ID 和显示标签。`.env` 用于通知和直接 HTTP 查询所需配置。

## 运行

仅验证登录、场地映射和验证码，不提交订单：

```bash
python3 fast_battle.py \
  --date 2026-01-03 \
  --hour 07:00 \
  --accounts 1 \
  --courts-acct1 1 \
  --at 10:00 \
  --dry-run
```

每日调度入口为 `bash daily_0700_evening.sh`。启动前必须检查其中的参与账号、目标日期规则、时段和场地；该入口会执行真实提交。

提交网络日志以 `[NET]` 标记，记录请求发出、响应头/TTFB、网络完成或失败，不记录请求体。

