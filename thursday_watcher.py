#!/usr/bin/env python3
"""Notify via Daxiang when BUAA badminton evening slots become available.

Pure-HTTP notify-only watcher (no browser needed). It queries the official
reservation API directly with the reverse-engineered request signature and
sends a Daxiang notification to the configured recipient as soon as ANY
watched hour is free (default: Thursday 2026-09-24, slots
19:00/20:00/21:00 at the academy-road main gym, site 38). When several hours are free it prefers
recommending the longest contiguous same-court block (19-22 or 20-22). It
NEVER submits a reservation.

Signature (verified against the live server):
    sign = MD5(salt + path + sorted(key+value pairs) + timestamp + " " + salt)
The salt and app-key are derived from the official frontend bundle; the
cgauthorization token is read from .env (an expired token still works for
availability queries, no login required).

Each distinct hour+court combination is notified at most once.
"""

import argparse
import hashlib
import json
import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SCRIPT_DIR = Path(__file__).resolve().parent
ENV_FILE = SCRIPT_DIR / ".env"
STATE_FILE = SCRIPT_DIR / "thursday_watcher_state.json"


def config_value(name: str) -> str:
    """Read non-hardcoded credentials from the environment or local .env."""
    if os.environ.get(name):
        return os.environ[name]
    if ENV_FILE.exists():
        for raw_line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() == name:
                return value.strip()
    return ""


DAXIANG_USER_ID = config_value("DAXIANG_USER_ID")
API_BASE = "https://cgyy.buaa.edu.cn/venue-server"
VENUES = [
    {"site_id": 38, "name": "学院路主馆"},
]

SALT = config_value("BUAA_REQUEST_SALT")
APP_KEY = config_value("BUAA_APP_KEY")
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)


def log(message: str) -> None:
    print(f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] {message}", flush=True)


def parse_env_file(path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if path.exists():
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    required = ("BUAA_CG_AUTHORIZATION", "BUAA_COOKIE")
    for name in required:
        if os.environ.get(name):
            values[name] = os.environ[name]
    missing = [name for name in required if not values.get(name)]
    if missing:
        raise ValueError(f"Missing configuration setting(s): {', '.join(missing)}")
    return values


def make_sign(timestamp_ms: int, path: str, params: Dict[str, Any]) -> str:
    parts = SALT + path
    for key in sorted(params.keys()):
        value = params[key]
        if value is None or value == "" or isinstance(value, (dict, list)):
            continue
        parts += f"{key}{value}"
    parts += f"{timestamp_ms} {SALT}"
    return hashlib.md5(parts.encode("utf-8")).hexdigest()


def query_day_info(settings: Dict[str, str], venue_site_id: int, search_date: str, timeout: int = 15) -> Dict[str, Any]:
    path = "/api/reservation/day/info"
    timestamp_ms = int(time.time() * 1000)
    params = {"venueSiteId": venue_site_id, "searchDate": search_date, "nocache": timestamp_ms}
    sign = make_sign(timestamp_ms, path, params)
    url = f"{API_BASE}{path}?{urlencode(params)}"
    headers = {
        "app-key": APP_KEY,
        "timestamp": str(timestamp_ms),
        "sign": sign,
        "cgauthorization": settings["BUAA_CG_AUTHORIZATION"],
        "Cookie": settings["BUAA_COOKIE"],
        "User-Agent": USER_AGENT,
    }
    request = Request(url, headers=headers, method="GET")
    try:
        with urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise RuntimeError(f"HTTP {error.code} from day/info") from error
    except (URLError, OSError, json.JSONDecodeError) as error:
        raise RuntimeError(f"day/info request failed: {error}") from error
    code = body.get("code")
    if code != 200:
        raise RuntimeError(f"day/info rejected: code={code} msg={body.get('message')}")
    return body.get("data") or {}


def collect_free_hours(info: Dict[str, Any], search_date: str, times: List[str]) -> Dict[str, List[str]]:
    """Return {hour: [court names free at that hour]}."""
    spaces = (info.get("reservationDateSpaceInfo") or {}).get(search_date) or []
    free: Dict[str, List[str]] = {t: [] for t in times}
    prefix = f"{search_date} "
    for space in spaces:
        if not isinstance(space, dict):
            continue
        court = str(space.get("spaceName") or space.get("enSpaceName") or space.get("id"))
        for key, cell in space.items():
            if not key.isdigit() or not isinstance(cell, dict):
                continue
            if cell.get("reservationStatus") != 1:
                continue
            start = str(cell.get("startDate") or "")
            if not start.startswith(prefix):
                continue
            hour = start[len(prefix):]
            if hour in free:
                free[hour].append(court)
    for hour in free:
        free[hour].sort(key=lambda name: (len(name), name))
    return free


def find_block(free_hours: Dict[str, List[str]], times: List[str]) -> Optional[Dict[str, str]]:
    """Longest contiguous same-court block; prefer the later pair when tied."""
    def common(first: List[str], second: List[str]) -> Optional[str]:
        for court in first:
            if court in second:
                return court
        return None

    if len(times) >= 3 and all(free_hours.get(t) for t in times[:3]):
        court = common(free_hours[times[0]], free_hours[times[1]])
        if court and court in free_hours[times[2]]:
            return {"start": times[0], "end": times[2], "court": court, "note": "同一场地连续三小时（19-22 全场连打）"}
    for index in range(len(times) - 2, -1, -1):
        first, second = free_hours.get(times[index], []), free_hours.get(times[index + 1], [])
        court = common(first, second)
        if court:
            return {"start": times[index], "end": times[index + 1], "court": court, "note": "同一场地连续两小时"}
    return None


def read_state(path: Path) -> Dict[str, Dict[str, Any]]:
    if not path.exists():
        return {"notified": {}}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(state, dict):
            return {"notified": state.get("notified", {})}
    except (OSError, json.JSONDecodeError):
        log(f"State file {path.name} is unreadable; starting a fresh state.")
    return {"notified": {}}


def write_state(path: Path, state: Dict[str, Dict[str, Any]]) -> None:
    import os
    import tempfile

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=str(path.parent), prefix=f".{path.name}.", delete=False
    ) as state_file:
        json.dump(state, state_file, ensure_ascii=False, indent=2)
        state_file.write("\n")
        temp_path = Path(state_file.name)
    os.chmod(temp_path, 0o600)
    os.replace(temp_path, path)
    os.chmod(path, 0o600)


XOPEN_SEND_URL = "https://xopen.sankuai.com/open-apis/dx-msg/sendChatMsgByRobot"
XM_TOKEN_CACHE: Dict[str, Any] = {"token": "", "expires_at": 0.0}


def get_xm_access_token() -> str:
    """Exchange (and cache ~1h) an xm-xai access token via catdesk auth exchange."""
    now = time.time()
    if XM_TOKEN_CACHE["token"] and now < XM_TOKEN_CACHE["expires_at"] - 120:
        return XM_TOKEN_CACHE["token"]
    process = subprocess.run(
        ["catdesk", "auth", "exchange", "--target-client-id", "xm-xai"],
        check=False, capture_output=True, text=True, timeout=30,
    )
    if process.returncode != 0:
        raise RuntimeError(
            "catdesk auth exchange failed: "
            + (process.stderr or process.stdout or "unknown error").strip()[:200]
        )
    try:
        payload = json.loads(process.stdout)
        token = payload["accessToken"]
        expires_in = float(payload.get("expiresIn") or payload.get("expires_in") or 3600)
    except (ValueError, KeyError, TypeError) as error:
        raise RuntimeError(f"unexpected catdesk auth exchange output: {process.stdout[:200]}") from error
    XM_TOKEN_CACHE["token"] = token
    XM_TOKEN_CACHE["expires_at"] = now + expires_in
    return token


def send_daxiang_via_api(message: str) -> None:
    """Send a robot text message through the xopen API (no browser involved)."""
    token = get_xm_access_token()
    body = json.dumps({
        "receiverIds": [int(DAXIANG_USER_ID)],
        "sendMsgInfo": {"type": "text", "body": json.dumps({"text": message}, ensure_ascii=False)},
    }).encode("utf-8")
    request = Request(
        XOPEN_SEND_URL,
        data=body,
        headers={"Authorization": token, "Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    with urlopen(request, timeout=15) as response:
        result = json.loads(response.read().decode("utf-8"))
    if (result.get("status") or {}).get("code") != 0:
        raise RuntimeError(f"xopen rejected send: {json.dumps(result, ensure_ascii=False)[:200]}")
    fail_map = (result.get("data") or {}).get("failMap") or {}
    if fail_map:
        raise RuntimeError(f"xopen failed for receivers: {json.dumps(fail_map, ensure_ascii=False)[:200]}")


def send_daxiang(message: str) -> None:
    if not DAXIANG_USER_ID:
        raise RuntimeError("DAXIANG_USER_ID is required in the environment or .env")
    # System notification first: works even when every network path is down,
    # so the user always gets an on-screen alert for time-sensitive availability.
    try:
        subprocess.run(
            ["catdesk", "notify", "--title", "北航羽毛球场馆监控", "--message", message[:200]],
            check=False, capture_output=True, text=True, timeout=20,
        )
    except Exception:
        pass
    # Primary path: xopen robot API (verified working, browser-independent).
    try:
        send_daxiang_via_api(message)
        return
    except Exception as error:
        api_error = f"{type(error).__name__}: {error}"
    # Fallback: browser-driven catdesk daxiang CLI (may hang when SSO pages break).
    try:
        process = subprocess.run(
            ["catdesk", "daxiang", "send", "--user-id", DAXIANG_USER_ID, "--message", message],
            check=False, capture_output=True, text=True, timeout=60,
        )
    except FileNotFoundError as error:
        raise RuntimeError(f"catdesk command was not found; xopen API error: {api_error}") from error
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(f"Daxiang CLI timed out; xopen API error: {api_error}") from error
    if process.returncode != 0:
        diagnostic = (process.stderr or process.stdout or "unknown Daxiang error").strip().replace("\n", " ")
        raise RuntimeError(f"Daxiang CLI failed ({diagnostic[:200]}); xopen API error: {api_error}")


def hour_end(hour: str) -> str:
    return (datetime.strptime(hour, "%H:%M") + timedelta(hours=1)).strftime("%H:%M")


def build_recommendation(block: Optional[Dict[str, str]], free_hours: Dict[str, List[str]], search_date: str) -> str:
    if block:
        return f"{block['court']}：{search_date} {block['start']}–{hour_end(block['end'])}（{block['note']}，可连订！）"
    free_times = [t for t, courts in free_hours.items() if courts]
    if len(free_times) > 1:
        parts = "；".join(f"{t}–{hour_end(t)}：{free_hours[t][0]} 等 {len(free_hours[t])} 块场地" for t in free_times)
        return f"无同场连打，但多个时段有空场：{parts}（可分别预约凑连续时间）"
    single = free_times[0]
    courts = free_hours[single]
    suffix = "等" if len(courts) > 5 else ""
    return f"{single}–{hour_end(single)} 有空场（仅此时段）：{'、'.join(courts[:5])}{suffix}"


RETRY_COOLDOWN_SECONDS = 600  # re-attempt Daxiang for failed slots every 10 minutes


def attempt_once(
    search_date: str,
    window_times: List[str],
    single_times: List[str],
    pair_times: List[str],
    state_path: Path,
    dry_run: bool,
) -> bool:
    """Notify when (a) a same-court window opens (e.g. 16:00-18:00), (b) any
    watched single hour (e.g. 19:00) has a free court, or (c) --pair-times
    scanning finds ANY court free at two consecutive hours (e.g. 14:00-22:00
    range on Oct 7)."""
    settings = parse_env_file(ENV_FILE)
    watched = list(dict.fromkeys(list(window_times) + list(single_times) + list(pair_times)))
    venue_free: Dict[int, Dict[str, List[str]]] = {}
    venue_names: Dict[int, str] = {}
    for venue in VENUES:
        try:
            info = query_day_info(settings, venue["site_id"], search_date)
        except RuntimeError as error:
            log(f"Query failed for site {venue['site_id']} ({venue['name']}): {error}")
            continue
        venue_free[venue["site_id"]] = collect_free_hours(info, search_date, watched)
        venue_names[venue["site_id"]] = venue["name"]

    # A multi-hour window is only bookable when ONE court is free the whole time.
    if len(window_times) > 1:
        window_label = f"{window_times[0]}-{hour_end(window_times[-1])}"
    elif window_times:
        window_label = window_times[0]
    else:
        window_label = "-"
    venue_bookable: Dict[int, List[str]] = {}
    for site_id, hours in venue_free.items():
        common: Optional[set] = None
        for hour in window_times:
            courts = set(hours.get(hour) or [])
            common = courts if common is None else (common & courts)
        venue_bookable[site_id] = sorted(common or [], key=lambda name: (len(name), name))

    # Single hours (e.g. 19:00-20:00): any free court is directly bookable.
    venue_single: Dict[int, Dict[str, List[str]]] = {}
    for site_id, hours in venue_free.items():
        for hour in single_times:
            free_now = sorted(hours.get(hour) or [], key=lambda name: (len(name), name))
            if free_now:
                venue_single.setdefault(site_id, {})[hour] = free_now

    # Consecutive-pair scanning (e.g. "any 2 contiguous hours after 14:00"):
    # a court free at both h and h+1 forms a bookable 2-hour window.
    venue_pairs: Dict[int, Dict[str, List[str]]] = {}
    for site_id, hours in venue_free.items():
        for index in range(len(pair_times) - 1):
            first, second = pair_times[index], pair_times[index + 1]
            common = sorted(
                (set(hours.get(first) or []) & set(hours.get(second) or [])),
                key=lambda name: (len(name), name),
            )
            if common:
                pair_label = f"{first}-{hour_end(second)}"
                venue_pairs.setdefault(site_id, {})[pair_label] = common

    if not any(venue_bookable.values()) and not any(venue_single.values()) and not any(venue_pairs.values()):
        summary = " | ".join(
            f"{venue_names.get(site, site)}: "
            + ", ".join(f"{t}={len(hours.get(t) or [])}" for t in watched)
            for site, hours in venue_free.items()
        )
        log(f"No free courts yet (window={window_label}, singles={','.join(single_times) or '-'}): {summary}.")
        return False

    state = read_state(state_path)
    now_ts = time.time()

    def needs_retry(state_key: str) -> bool:
        record = state["notified"].get(state_key)
        if record is None:
            return True
        failed_at = record.get("daxiang_failed_at")
        return bool(failed_at and now_ts - failed_at >= RETRY_COOLDOWN_SECONDS)

    pending: List[tuple] = []
    for site_id, courts in venue_bookable.items():
        for court in courts:
            state_key = f"date={search_date}|site={site_id}|window={window_label}|court={court}"
            if needs_retry(state_key):
                pending.append((state_key, site_id, court))
    for site_id, hours in venue_single.items():
        for hour, courts in hours.items():
            for court in courts:
                state_key = f"date={search_date}|site={site_id}|single={hour}|court={court}"
                if needs_retry(state_key):
                    pending.append((state_key, site_id, court))
    for site_id, pairs in venue_pairs.items():
        for pair_label, courts in pairs.items():
            for court in courts:
                state_key = f"date={search_date}|site={site_id}|pair={pair_label}|court={court}"
                if needs_retry(state_key):
                    pending.append((state_key, site_id, court))
    if not pending:
        log("These site/hour/court combos were already notified; staying quiet.")
        return False

    lines = [f"北航羽毛球场地提醒：{search_date} 有空场！"]
    for site_id, courts in venue_bookable.items():
        if not courts:
            continue
        name = venue_names[site_id]
        lines.append(f"【{name}】{window_label} 同场连订可选：{'、'.join(courts)}")
        for hour in window_times:
            free_now = venue_free[site_id].get(hour) or []
            lines.append(f"  {hour}–{hour_end(hour)} 空闲：{'、'.join(free_now) if free_now else '无'}")
    for site_id, hours in venue_single.items():
        name = venue_names[site_id]
        for hour, courts in hours.items():
            lines.append(f"【{name}】{hour}–{hour_end(hour)} 空场（单小时可订）：{'、'.join(courts)}")
    for site_id, pairs in venue_pairs.items():
        name = venue_names[site_id]
        for pair_label, courts in pairs.items():
            lines.append(f"【{name}】{pair_label} 同场连订可选：{'、'.join(courts)}")
    lines.append("手慢无，请尽快打开 cgyy.buaa.edu.cn 自行预约！")
    message = "\n".join(lines)

    if dry_run:
        log(f"Dry run: would notify {len(pending)} site/hour/court combos.\n{message}")
        return False

    daxiang_error: Optional[str] = None
    try:
        send_daxiang(message)
    except RuntimeError as error:
        daxiang_error = str(error)
        log(f"Daxiang delivery problem: {daxiang_error}")

    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")
    now_ts = time.time()
    for state_key, site_id, court in pending:
        record = {
            "notified_at": now_iso,
            "reservation_date": search_date,
            "venue_site_id": site_id,
            "venue_name": venue_names.get(site_id, ""),
            "court": court,
        }
        if "window=" in state_key:
            record["window"] = window_label
        elif "single=" in state_key:
            record["single_hour"] = state_key.split("single=")[1].split("|")[0]
        else:
            record["pair"] = state_key.split("pair=")[1].split("|")[0]
        if daxiang_error:
            record["daxiang_failed_at"] = now_ts
            record["daxiang_error"] = daxiang_error[:200]
        state["notified"][state_key] = record
    write_state(state_path, state)
    if daxiang_error:
        log(f"ALERTED (system notification only): {len(pending)} combos; will retry Daxiang in {RETRY_COOLDOWN_SECONDS // 60} min")
    else:
        log(f"NOTIFIED via Daxiang: {len(pending)} new site/hour/court combos")
    return True


def parse_local_datetime(value: str, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"{label} must use YYYY-MM-DD HH:MM or ISO-8601 format") from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)
    return parsed.astimezone()


def parse_times(raw: str) -> List[str]:
    times: List[str] = []
    for part in raw.split(","):
        part = part.strip()
        datetime.strptime(part, "%H:%M")
        times.append(part)
    return times


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default="2026-10-06", help="Reservation date, YYYY-MM-DD")
    parser.add_argument(
        "--window-times", default="16:00,17:00",
        help="Comma-separated slots that must be free on the SAME court (bookable window), default: 16:00,17:00",
    )
    parser.add_argument(
        "--single-times", default="19:00",
        help="Comma-separated single-hour slots to watch independently (any free court counts), default: 19:00",
    )
    parser.add_argument(
        "--pair-times", default="",
        help="Comma-separated hour range to scan for ANY court free at two CONSECUTIVE hours (e.g. 14:00,15:00,...,21:00)",
    )
    parser.add_argument("--interval", type=int, default=60, help="Polling interval in seconds, default: 60")
    parser.add_argument("--until", default="2026-10-06 20:00", help="Local stop deadline")
    parser.add_argument("--state-file", type=Path, default=STATE_FILE, help="Notifier state file")
    parser.add_argument("--once", action="store_true", help="Run a single check")
    parser.add_argument("--dry-run", action="store_true", help="Check availability without sending any Daxiang notification")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.interval < 1:
        log("Configuration error: --interval must be at least 1 second")
        return 2
    try:
        datetime.strptime(args.date, "%Y-%m-%d")
        window_times = parse_times(args.window_times) if args.window_times else []
        single_times = parse_times(args.single_times) if args.single_times else []
        pair_times = parse_times(args.pair_times) if args.pair_times else []
        overlap = (set(window_times) & set(single_times)) | (set(window_times) & set(pair_times)) | (set(single_times) & set(pair_times))
        if overlap:
            raise ValueError(f"--window-times / --single-times / --pair-times must not overlap: {sorted(overlap)}")
        if not window_times and not single_times and not pair_times:
            raise ValueError("at least one of --window-times / --single-times / --pair-times must be non-empty")
        deadline = parse_local_datetime(args.until, "--until")
        parse_env_file(ENV_FILE)
    except ValueError as error:
        log(f"Configuration error: {error}")
        return 2
    if deadline <= datetime.now().astimezone():
        log(f"Stop deadline has already passed: {deadline.isoformat(timespec='minutes')}")
        return 0

    window_label = (
        f"{window_times[0]}–{hour_end(window_times[-1])} (same court)"
        if window_times else "-"
    )
    singles_label = ", ".join(f"{t}–{hour_end(t)}" for t in single_times) or "-"
    pairs_label = f"any 2 consecutive hours within {pair_times[0]}–{hour_end(pair_times[-1])}" if pair_times else "-"
    venues_text = " + ".join(v["name"] for v in VENUES)
    log(
        f"WATCHING {venues_text} for {args.date}; window: {window_label}; single hours: {singles_label}; "
        f"pairs: {pairs_label}; interval={args.interval}s; stop={deadline.isoformat(timespec='minutes')}; "
        f"dry_run={args.dry_run}. Notify-only: never books."
    )
    while True:
        try:
            attempt_once(args.date, window_times, single_times, pair_times, args.state_file.expanduser(), args.dry_run)
        except RuntimeError as error:
            log(f"Attempt failed: {error}")
        except Exception as error:
            log(f"Unexpected failure: {type(error).__name__}: {error}")
        if args.once:
            return 0
        remaining_seconds = (deadline - datetime.now().astimezone()).total_seconds()
        if remaining_seconds <= 0:
            log(f"Reached stop deadline {deadline.isoformat(timespec='minutes')}; exiting.")
            return 0
        time.sleep(min(args.interval, remaining_seconds))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        log("Stopped by user.")
        raise SystemExit(0)
