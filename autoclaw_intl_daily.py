#!/usr/bin/env python3
"""
🐾 AutoClaw 国际版 每日签到 - 青龙脚本
------------------------------------------------------------

📌 功能
   AutoClaw 桌面端 2.6「连续签到卡片」为主（2026-12-18 起旧任务路由已下线）：
   · GET  {userapi}/asset-operation/api/v1/checkin/card          读今日签到卡
   · POST {userapi}/asset-operation/api/v1/checkin/claim         未领则领取（幂等）
   · GET/POST {userapi}/autoclaw-proxy/proxy/autoclaw-task-list|complete  旧任务接口，仅兜底
   token 过期（code 400000 / 410000）时自动用 refresh_token 续期。

🔑 环境变量
   AUTOCLAW_INTL_TOKENS  【必填】多账号用换行或 & 分隔：
       token
       token|refresh_token
       token|refresh_token|device_id
       备注|token|refresh_token|device_id
     token 为国际版 userapi 的登录态（JWT，带不带 Bearer 都行）

   推送通道（均可选）：PUSHPLUS_TOKEN / BARK_URL / WECOM_WEBHOOK / DINGTALK_WEBHOOK / DINGTALK_SECRET

⌨️ 命令
   python autoclaw_intl_daily.py               正常签到
   python autoclaw_intl_daily.py --refresh-only 只续期并保存
   python autoclaw_intl_daily.py --only 2      只跑第 2 个账号
   python autoclaw_intl_daily.py --no-notify   不推送

📄 依赖：requests
"""
import base64
import hashlib
import hmac
import datetime
import json
import os
import platform as host_platform
import sys
import time
import uuid

import requests

import urllib3
urllib3.disable_warnings()

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

USERAPI = "https://autoglm-api.autoglm.ai"
TASK_COMPLETE_PATH = "/autoclaw-proxy/proxy/autoclaw-task-complete"
TASK_LIST_PATH = "/autoclaw-proxy/proxy/autoclaw-task-list"
REFRESH_PATH = "/userapi/v1/refresh"
REFRESH_FALLBACK_PATH = "/userapi/v1/agent-refresh"
TASK_ID = "daily_signin"
# 任务中心：task-list 下发的每日任务 + 桌面端 2.6 的签到卡（与任务奖励叠加）。
# daily_inspiration_center（进入灵感中心）是官方僵尸任务：服务端只把它标成完成、
# task-complete 只回 already_completed，从未发过积分（2026-11-26 多账号流水核实），
# 桌面端/网页也没有入口，因此只识别、不按压。
# 2026-12-18 起上游撤掉 autoclaw-task-list / task-complete 两条任务路由（签到改走 2.6 签到卡），
# 404 是「已下线」而非本次失败，重试也不会有，签到由签到卡完成。
TASKS_GONE = object()
ZOMBIE_TASK_IDS = ("daily_inspiration_center",)
CHECKIN_CARD_PATH = "/asset-operation/api/v1/checkin/card"
CHECKIN_CLAIM_PATH = "/asset-operation/api/v1/checkin/claim"
CHECKIN_CARD_VERSION = "2.6.1"
CHECKIN_CARD_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) zwork/2.6.1 Chrome/152.0.7977.130 Electron/44.7.0 Safari/537.36")
CARD_ALREADY_CLAIMED_CODE = 650304
CARD_PROCESSING_CODE = 650302
CARD_NOT_ELIGIBLE_CODE = 650301
CARD_IDENTITY_UNAVAILABLE_CODE = 650303
CARD_SETTLE_SECONDS = 0.8
# user-info 只在官方桌面端 2.2.0 指纹下才记登录活跃、发活动积分（2026-11-06 实测）
USER_INFO_DESKTOP_UA = "AutoClaw/2.2.0 (win-x64)"
USER_INFO_DESKTOP_VERSION = "2.2.0"
USER_INFO_DESKTOP_TM = "win-x64"
USER_INFO_DESKTOP_CHANNEL = "AutoClaw20"

APP_ID = "100003"
APP_KEY = "38d2391985e2369a5fb8227d8e6cd5e5"
CLIENT_VERSION = "1.18.5"
AUTH_EXPIRED_CODES = (410000, 400000)
STORE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "autoclaw_intl_tokens.json")

ONLY = None
REFRESH_ONLY = False
NO_NOTIFY = False


def log(msg):
    print("%s %s" % (time.strftime("[%H:%M:%S]"), msg), flush=True)


def mask(text, keep=6):
    text = str(text or "")
    if len(text) <= keep + 4:
        return text
    return text[:keep] + "****" + text[-4:]


def split_accounts(raw):
    out = []
    for chunk in (raw or "").replace("&", "\n").splitlines():
        chunk = chunk.strip().strip('"\'')
        if chunk and not chunk.startswith("#"):
            out.append(chunk)
    return out


def strip_bearer(token):
    token = (token or "").strip()
    if token.lower().startswith("bearer "):
        return token[7:].strip()
    return token


def first_text(*values):
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (int, float)):
            return str(value)
    return ""


def request(method, url, headers=None, body=None, timeout=20, retries=3):
    last = None
    for attempt in range(retries):
        try:
            session = requests.Session()
            session.trust_env = False
            return session.request(method, url, headers=headers or {},
                                   json=body if body is not None else None,
                                   timeout=timeout, verify=False)
        except Exception as error:
            last = error
            if attempt + 1 < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("请求失败: %s" % last)


def json_of(response):
    try:
        return response.json()
    except Exception:
        return {}


def signed_headers(token):
    timestamp = str(int(time.time()))
    sign = hashlib.md5(("%s&%s&%s" % (APP_ID, timestamp, APP_KEY)).encode("utf-8")).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "X-Version": CLIENT_VERSION,
        "X-Product": "autoclaw",
        "X-Client-Type": "pc",
        "X-Harness-Type": "zcode",
        # 平台标识只认官方桌面端的 win / mac；Linux（容器）回落 win，发 linux 会被部分账号 403
        "X-Tm": "mac" if host_platform.system().lower() == "darwin" else "win",
        "X-Lang": "zh-CN",
        "X-Channel": "official",
        "X-Auth-Appid": APP_ID,
        "X-Auth-TimeStamp": timestamp,
        "X-Auth-Sign": sign,
        "X-Trace-Id": uuid.uuid4().hex,
    }
    if token:
        headers["authorization"] = "Bearer %s" % token
    return headers


# ---------- token 存储与续期 ----------

def token_fp(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def load_store():
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_store(store):
    try:
        with open(STORE_FILE, "w", encoding="utf-8") as handle:
            json.dump(store, handle, ensure_ascii=False, indent=2)
    except Exception as error:
        log("⚠️ token 存储写入失败: %s" % error)


def apply_store(account):
    store = load_store()
    keys = [token_fp(account["refresh"])] if account.get("refresh") else []
    keys.append(token_fp(account["access"]))
    for key in keys:
        saved = store.get(key)
        if isinstance(saved, dict) and saved.get("access"):
            account["access"] = saved["access"]
            account["refresh"] = saved.get("refresh") or account.get("refresh", "")
            account["device_id"] = saved.get("device_id") or account.get("device_id", "")
            return True
    return False


def persist(account):
    store = load_store()
    store[token_fp(account.get("refresh") or account["access"])] = {
        "access": account["access"],
        "refresh": account.get("refresh", ""),
        "device_id": account.get("device_id", ""),
        "note": account.get("note", ""),
        "at": int(time.time()),
    }
    save_store(store)


def refresh_account(account):
    refresh = account.get("refresh", "")
    if not refresh:
        raise RuntimeError("账号没有 refresh_token，无法续期")
    for path in (REFRESH_PATH, REFRESH_FALLBACK_PATH):
        body = {"refresh_token": refresh, "source_id": "autoclaw"}
        if account.get("device_id"):
            body["device_id"] = account["device_id"]
        response = request("POST", USERAPI + path, headers=signed_headers(account["access"]), body=body)
        payload = json_of(response)
        code = payload.get("code")
        if code == 400002 and path == REFRESH_PATH:
            continue                     # 签名校验失败 → 降级 agent-refresh
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        access = strip_bearer(first_text(data.get("access_token"), data.get("accessToken"),
                                         data.get("token")))
        if response.status_code == 200 and code == 0 and access:
            account["access"] = access
            new_refresh = strip_bearer(first_text(data.get("refresh_token"), data.get("refreshToken")))
            if new_refresh:
                account["refresh"] = new_refresh
            persist(account)
            log("   🔄 token 已续期并保存")
            return True
        message = first_text(payload.get("msg"), payload.get("message")) or ("HTTP %s" % response.status_code)
        raise RuntimeError("续期失败 code=%s msg=%s" % (code, message))
    raise RuntimeError("续期失败：refresh 与 agent-refresh 均未通过")


# ---------- 上游协议 ----------

def call_task_complete(account, task_id=TASK_ID):
    return request("POST", USERAPI + TASK_COMPLETE_PATH,
                   headers=signed_headers(account["access"]),
                   body={"task_id": task_id})


def list_tasks(account):
    """GET task-list：返回任务行列表；404 返回 TASKS_GONE（路由已撤）；其余不可用返回 None。"""
    try:
        response = request("GET", USERAPI + TASK_LIST_PATH, headers=signed_headers(account["access"]))
        payload = json_of(response)
    except Exception:
        return None
    if response.status_code == 404:
        return TASKS_GONE
    if response.status_code != 200:
        return None
    if isinstance(payload, list):
        return payload
    if payload.get("code") not in (0, None):
        return None
    rows = payload.get("data")
    return rows if isinstance(rows, list) else None


def task_row_done(row):
    if not isinstance(row, dict):
        return False
    return row.get("completed") is True or str(row.get("status") or "").lower() == "completed"


def complete_task(account, task_id):
    """按压一个任务（task-complete 幂等），token 过期时续期重试一次。"""
    response = call_task_complete(account, task_id)
    payload = json_of(response)
    code = payload.get("code")

    if code in AUTH_EXPIRED_CODES or response.status_code == 401:
        if account.get("refresh"):
            try:
                refresh_account(account)
            except Exception as error:
                return {"kind": "failed", "reward": 0, "reason": "续期失败：%s" % error}
            response = call_task_complete(account, task_id)
            payload = json_of(response)
            code = payload.get("code")
        if code in AUTH_EXPIRED_CODES or response.status_code == 401:
            return {"kind": "failed", "reward": 0, "reason": "登录态已过期，请重新登录该账号"}

    if response.status_code == 404:
        return {"kind": "gone", "reward": 0, "reason": "任务接口已下线（HTTP 404）"}
    if response.status_code != 200:
        return {"kind": "failed", "reward": 0, "reason": "任务接口返回 HTTP %s" % response.status_code}
    if code == 410004:
        return {"kind": "ineligible", "reward": 0, "reason": "账号已被封禁（410004）"}
    if code == 810002:
        return {"kind": "failed", "reward": 0, "reason": "上游容量限流（810002），稍后再试"}
    if code == 810000:
        return {"kind": "failed", "reward": 0, "reason": "积分/免费额度已用尽（810000）"}
    if code not in (0, None):
        message = first_text(payload.get("msg"), payload.get("message")) or "任务失败"
        return {"kind": "failed", "reward": 0, "reason": "任务失败 code=%s %s" % (code, message)}

    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    already = data.get("already_completed") is True
    reported = data.get("success") is True
    try:
        reward = int(data.get("reward_points") or 0)
    except Exception:
        reward = 0
    if reward > 0 or (reported and not already):
        return {"kind": "claimed", "reward": reward}
    if already:
        return {"kind": "done", "reward": 0}
    return {"kind": "failed", "reward": 0, "reason": "上游未返回成功标记"}


# ---------- 桌面端 2.6 签到卡（与任务奖励叠加，+300/日） ----------

def valid_iso_day(value):
    return (isinstance(value, str) and len(value) == 10 and value[4] == "-" and value[7] == "-"
            and value.replace("-", "").isdigit())


def card_headers(token, request_id=None):
    timestamp = str(int(time.time()))
    sign = hashlib.md5(("%s&%s&%s" % (APP_ID, timestamp, APP_KEY)).encode("utf-8")).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": CHECKIN_CARD_UA,
        "X-Version": CHECKIN_CARD_VERSION,
        "X-Product": "autoclaw",
        "X-Tm": "win",
        "X-Lang": "zh-CN",
        "X-Channel": "official",
        "X-Auth-Appid": APP_ID,
        "X-Auth-TimeStamp": timestamp,
        "X-Auth-Sign": sign,
        "X-Request-ID": request_id or str(uuid.uuid4()),
        "x-trace-id": str(uuid.uuid4()),
    }
    if token:
        headers["authorization"] = "Bearer %s" % strip_bearer(token)
    return headers


def checkin_request_id(account, biz_date):
    """同一账号同一北京日稳定：sha256(account|biz_date) → UUID v4 形态（幂等键）。"""
    seed = "%s|%s" % (strip_bearer(account.get("access") or account.get("token") or ""), biz_date)
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
    variant = "%02x" % ((int(digest[16:18], 16) & 0x3F) | 0x80)
    return "%s-%s-4%s-%s%s-%s" % (
        digest[0:8], digest[8:12], digest[13:16], variant, digest[18:20], digest[20:32])


def _positive_days(*values):
    for value in values:
        try:
            number = int(value)
        except Exception:
            continue
        if number > 0:
            return number
    return 0


def read_checkin_card(account):
    """GET checkin/card；不可用（非 0 / 无合法 biz_date / 请求失败）返回 None。"""
    try:
        response = request("GET", USERAPI + CHECKIN_CARD_PATH, headers=card_headers(account["access"]))
        payload = json_of(response)
    except Exception:
        return None
    if response.status_code != 200 or payload.get("code") not in (0, None):
        return None
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    biz_date = str(data.get("biz_date") or "").strip()
    if not valid_iso_day(biz_date):
        return None
    daily = data.get("daily") if isinstance(data.get("daily"), dict) else {}
    streak = daily.get("streak") if isinstance(daily.get("streak"), dict) else {}
    try:
        claimable_amount = float(data.get("total_claimable_amount") or 0)
    except Exception:
        claimable_amount = 0.0
    try:
        claimed_amount = float(data.get("claimed_amount") or 0)
    except Exception:
        claimed_amount = 0.0
    try:
        daily_amount = float(daily.get("amount") or 0)
    except Exception:
        daily_amount = 0.0
    return {
        "biz_date": biz_date,
        "day_not_turned": biz_date < today_key(),
        "visible": data.get("card_visible") is True,
        "status": str(data.get("claim_status") or "").strip().lower(),
        "claimable_amount": claimable_amount,
        "claimed_amount": claimed_amount,
        "daily_amount": daily_amount,
        "streak_days": _positive_days(
            streak.get("current_streak_days"), streak.get("projected_current_streak_days"),
            streak.get("days"), streak.get("count"), streak.get("streak_days")),
    }


def _card_readable_status(card):
    if not card or card.get("day_not_turned"):
        return ""
    status = str(card.get("status") or "").lower()
    # 今日已领就是已签到：上游部分卡片正文没有 card_visible 字段，不能因此读成「无活动」。
    if status == "claimed":
        return "claimed"
    if not card.get("visible"):
        return ""
    return status


def _card_claimed_amount(data):
    try:
        explicit = data.get("claimed_amount")
        if explicit is not None:
            return float(explicit)
    except Exception:
        pass
    total = 0.0
    items = data.get("items") if isinstance(data.get("items"), list) else []
    for item in items:
        if isinstance(item, dict) and item.get("replayed") is not True:
            try:
                total += float(item.get("amount") or 0)
            except Exception:
                continue
    return total


def _verify_card_claim(account, amount, all_replayed):
    after = read_checkin_card(account)
    if _card_readable_status(after) == "unclaimed":
        time.sleep(CARD_SETTLE_SECONDS)
        after = read_checkin_card(account)
    status = _card_readable_status(after)
    if status == "claimed":
        final_amount = after.get("claimed_amount") or 0
        if final_amount <= 0:
            final_amount = amount
        if all_replayed or final_amount <= 0:
            return {"kind": "done", "amount": 0, "streak_days": after.get("streak_days", 0)}
        return {"kind": "claimed", "amount": final_amount, "streak_days": after.get("streak_days", 0)}
    if status == "processing":
        return {"kind": "processing", "reason": "连续签到已提交，奖励发放中，稍后再查"}
    if status == "unclaimed":
        return {"kind": "failed", "reason": "连续签到提交后复核卡片仍为未领取，请稍后重试"}
    if all_replayed or amount <= 0:
        return {"kind": "done", "amount": 0}
    return {"kind": "claimed", "amount": amount}


def _reconcile_card_claim(account, reason):
    after = read_checkin_card(account)
    status = _card_readable_status(after)
    if status == "claimed":
        amount = after.get("claimed_amount") or 0
        if amount > 0:
            return {"kind": "claimed", "amount": amount}
        return {"kind": "done", "amount": 0}
    if status == "processing":
        return {"kind": "processing", "reason": "连续签到奖励发放中，稍后再查"}
    return {"kind": "failed", "reason": "%s，请稍后重试" % reason}


def claim_checkin_card(account):
    card = read_checkin_card(account)
    if not card:
        return {"kind": "skipped"}
    status = str(card.get("status") or "").lower()
    # 今日已领 → done，不论卡片是否带 card_visible（任务接口已下线，卡片是唯一凭据）。
    if status == "claimed":
        return {"kind": "done", "amount": 0, "streak_days": card.get("streak_days", 0)}
    if not card.get("visible"):
        return {"kind": "skipped"}
    if card.get("day_not_turned"):
        return {"kind": "day_not_turned", "biz_date": card.get("biz_date")}
    if status == "processing":
        return {"kind": "processing", "reason": "连续签到奖励发放中，稍后再查"}

    body = {"client_request_id": checkin_request_id(account, card.get("biz_date") or today_key())}
    try:
        response = request("POST", USERAPI + CHECKIN_CLAIM_PATH,
                           headers=card_headers(account["access"]), body=body)
        payload = json_of(response)
    except Exception as error:
        return _reconcile_card_claim(account, str(error))

    if response.status_code == 401:
        return {"kind": "failed", "reason": "登录态已失效，请重新登录"}
    if response.status_code < 200 or response.status_code >= 300:
        message = first_text(payload.get("msg"), payload.get("message")) or ("HTTP %s" % response.status_code)
        return _reconcile_card_claim(account, message)

    code = payload.get("code")
    if code in AUTH_EXPIRED_CODES:
        return {"kind": "failed", "reason": "登录态已失效，请重新登录"}
    message = first_text(payload.get("msg"), payload.get("message")) or ("code=%s" % code)
    if code == CARD_ALREADY_CLAIMED_CODE:
        return {"kind": "done", "amount": 0}
    if code == CARD_PROCESSING_CODE:
        return {"kind": "processing", "reason": "连续签到奖励发放中，稍后再查"}
    if code == CARD_NOT_ELIGIBLE_CODE:
        return {"kind": "ineligible", "reason": message}
    if code == CARD_IDENTITY_UNAVAILABLE_CODE:
        return {"kind": "failed", "reason": message}
    if code not in (0, None):
        return _reconcile_card_claim(account, message)

    data = payload.get("data") if isinstance(payload.get("data"), dict) else None
    if not data:
        return _reconcile_card_claim(account, "领取响应格式异常")
    result = str(data.get("result") or "").strip()
    if result == "partial_success":
        amount = _card_claimed_amount(data)
        return {"kind": "failed", "reason": "部分到账%s，其余稍后重试" % (
            " +%g" % amount if amount > 0 else "")}
    if result != "success":
        return _reconcile_card_claim(account, "领取结果异常（%s）" % (result or "无 result"))
    amount = _card_claimed_amount(data)
    items = data.get("items") if isinstance(data.get("items"), list) else []
    all_replayed = bool(items) and all(isinstance(item, dict) and item.get("replayed") is True for item in items)
    return _verify_card_claim(account, amount, all_replayed)


# ---------- 任务中心汇总（任务清单 + 签到卡） ----------

_OUTCOME_RANK = {"failed": 0, "processing": 1, "claimed": 2, "done": 3, "ineligible": 4, "inactive": 5, "skipped": 6}


def _task_message(task_id, result):
    kind = result.get("kind")
    reward = result.get("reward") or 0
    label = "签到" if task_id == TASK_ID else ("任务 %s" % task_id)
    if kind == "claimed":
        return ("%s成功，获得 %d 积分" % (label, reward)) if reward > 0 else ("%s成功" % label)
    if kind == "done":
        return "今天已签到" if task_id == TASK_ID else ("%s 已完成" % label)
    if kind == "ineligible":
        return "%s 不符合条件：%s" % (label, result.get("reason") or "")
    if kind == "failed":
        return "%s 失败：%s" % (label, result.get("reason") or "未知原因")
    return ""


def _card_message(card):
    kind = card.get("kind")
    streak = card.get("streak_days") or 0
    streak_text = ("，连签 %d 天" % streak) if streak > 0 else ""
    if kind == "claimed":
        amount = card.get("amount") or 0
        return "签到卡 +%g%s" % (amount, streak_text)
    if kind == "done":
        return "签到卡今日已领%s" % streak_text
    if kind == "day_not_turned":
        return "官方签到尚未跨日（服务端日期 %s），稍后自动重试" % card.get("biz_date")
    if kind == "ineligible":
        return "签到卡不可领（%s）" % (card.get("reason") or "")
    if kind in ("processing", "failed"):
        return "签到卡：%s" % (card.get("reason") or "")
    return ""


def run_task_center(account):
    """任务清单（按压全部可做任务，跳过官方僵尸任务）+ 桌面端 2.6 签到卡。"""
    rows = list_tasks(account)
    task_results = []
    daily_seen = False
    gone_seen = rows is TASKS_GONE
    if rows is TASKS_GONE:
        # 任务路由已撤：直接走 2.6 签到卡，不把 404 当成签到失败。
        pass
    elif isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            task_id = first_text(row.get("task_id"))
            if not task_id:
                continue
            if task_id == TASK_ID:
                daily_seen = True
            if task_id in ZOMBIE_TASK_IDS:
                task_results.append({"task_id": task_id, "kind": "skipped",
                                     "reason": "官方僵尸任务（服务端只标完成，不发积分）"})
                continue
            if task_row_done(row):
                task_results.append({"task_id": task_id, "kind": "done", "reward": 0})
                continue
            result = complete_task(account, task_id)
            result["task_id"] = task_id
            task_results.append(result)
        # 任务清单为空 / 未下发 daily_signin：仍按旧行为按压每日签到（幂等）
        if not daily_seen:
            result = complete_task(account, TASK_ID)
            result["task_id"] = TASK_ID
            task_results.append(result)
    else:
        result = complete_task(account, TASK_ID)
        result["task_id"] = TASK_ID
        task_results.append(result)

    card = claim_checkin_card(account)

    parts = []
    for result in task_results:
        if result.get("kind") == "skipped":
            if result.get("task_id") in ZOMBIE_TASK_IDS:
                parts.append("灵感中心任务已跳过（官方僵尸任务，不发积分）")
            continue
        if result.get("kind") == "gone":
            gone_seen = True
            continue
        message = _task_message(result.get("task_id") or "", result)
        if message:
            parts.append(message)
    if gone_seen:
        parts.append("每日签到任务接口已下线，改用签到卡")
    card_text = _card_message(card)
    if card_text:
        parts.append(card_text)

    kinds = [result.get("kind") for result in task_results
             if result.get("kind") not in ("skipped", "gone")]
    if card.get("kind") not in (None, "skipped"):
        kinds.append(card.get("kind"))
    outcome = "inactive"
    if kinds:
        outcome = min(kinds, key=lambda kind: _OUTCOME_RANK.get(kind, 5))

    credit = sum(int(result.get("reward") or 0) for result in task_results if result.get("kind") == "claimed")
    if card.get("kind") == "claimed":
        credit += int(round(float(card.get("amount") or 0)))

    return {
        "outcome": outcome,
        "credit": credit,
        "message": "；".join(parts) if parts else "当前没有可做的任务",
        "tasks": task_results,
        "card": card,
    }


def do_checkin(account):
    result = run_task_center(account)
    ok = result["outcome"] in ("claimed", "done")
    return ok, result["message"]


# ---------- 活动福利（Weekly Perks / 登录奖励这类「活跃即发」活动） ----------
# 这类活动没有领取接口：服务端在账号「登录活跃」时自动入账。2026-10-15 实测：
# 签到本身、refresh 刷新、home-fetch 都不触发放发，只有客户端启动同款的
# POST /userapi/v1/user-info 会让当天奖励立刻入账（幂等，重复调用不重复发）。
# 所以签到后读一次积分流水，今天没到账就打一发 user-info 触发，再复核一次。
# 触发只带 access token，不轮换 refresh token；失败不影响签到结论（活动福利是附加收益）。

LEDGERS_PATH = ("/agent-assetmgr/api/v1/ledgers_std?asset_type=point&wallet_type=all"
                "&cursor=&page_size=50&flow_direction=income")
USER_INFO_PATH = "/userapi/v1/user-info"
# 判据以流水 metadata.event_type 前缀为主（活动换期换后缀也不受影响），
# activity_id 前缀只作 event_type 缺失时的兜底。
ACTIVE_EVENT_TYPE_PREFIXES = ("autoclaw_user_active", "autoclaw_user_signup_day")
ACTIVE_ACTIVITY_PREFIXES = ("autoclaw_user_active_reward", "autoclaw_user_active_bonus",
                            "autoclaw_new_user_day_1_to_7_bonus")
PROMOTION_SETTLE_SECONDS = 1.5


def today_key():
    """北京日期键（与签到、「今天」口径一致）。"""
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d")


def _promotion_entry(entry, today):
    """这条流水是不是今天的「活跃即发」入账；命中返回 (points, description, activity_id)。"""
    if not isinstance(entry, dict):
        return None
    meta = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
    if str(meta.get("grant_date") or "") != today:
        return None
    event_type = str(meta.get("event_type") or "")
    activity_id = str(meta.get("activity_id") or "")
    if not (event_type.startswith(ACTIVE_EVENT_TYPE_PREFIXES)
            or activity_id.startswith(ACTIVE_ACTIVITY_PREFIXES)):
        return None
    try:
        points = int(entry.get("amount") or 0)
    except Exception:
        points = 0
    return points, str(entry.get("description") or ""), activity_id


def promotion_status(account):
    """读积分流水，判断今天的活动福利到没到账（含逐笔明细与合计）。失败返回 None（不阻断签到）。"""
    try:
        response = request("GET", USERAPI + LEDGERS_PATH, headers=signed_headers(account["access"]))
        payload = json_of(response)
    except Exception:
        return None
    if response.status_code != 200 or payload.get("code") not in (0, None):
        return None
    entries = ((payload.get("data") or {}).get("entries") or []) if isinstance(payload.get("data"), dict) else []
    today = today_key()
    matched = [item for item in (_promotion_entry(entry, today) for entry in entries) if item]
    if not matched:
        return {"granted": False}
    total = sum(item[0] for item in matched)
    return {
        "granted": True,
        "points": total,
        "description": matched[0][1],
        "entries": [{"points": p, "description": d, "activityId": a} for p, d, a in matched],
    }


def user_info_headers(token):
    """官方桌面端 2.2.0 指纹：只有这套头才会被记为登录活跃并发放活动积分。"""
    timestamp = str(int(time.time()))
    sign = hashlib.md5(("%s&%s&%s" % (APP_ID, timestamp, APP_KEY)).encode("utf-8")).hexdigest()
    return {
        "Content-Type": "application/json",
        "Accept": "*/*",
        "User-Agent": USER_INFO_DESKTOP_UA,
        "X-Version": USER_INFO_DESKTOP_VERSION,
        "X-Tm": USER_INFO_DESKTOP_TM,
        "X-Product": "autoclaw",
        "X-Auth-Appid": APP_ID,
        "X-Auth-TimeStamp": timestamp,
        "X-Auth-Sign": sign,
        "X-Trace-Id": uuid.uuid4().hex[:16],
        "X-Lang": "zh-CN",
        "X-Channel": USER_INFO_DESKTOP_CHANNEL,
        "Authorization": "Bearer %s" % strip_bearer(token),
    }


def trigger_login_active(account):
    """打一发客户端启动同款的「登录」user-info，触发活动福利发放；失败只记日志。"""
    if not account.get("access"):
        log("   ℹ️ 账号没有 access token，跳过活动福利触发")
        return False
    body = {"source_id": "autoclaw", "device_id": account.get("device_id", "")}
    try:
        response = request("POST", USERAPI + USER_INFO_PATH,
                           headers=user_info_headers(account["access"]), body=body)
        payload = json_of(response)
        code = payload.get("code")
        if response.status_code == 200 and code in (0, None):
            return True
        message = first_text(payload.get("msg"), payload.get("message")) or ("HTTP %s" % response.status_code)
        log("   ⚠️ 触发活动福利失败（不影响签到）：code=%s msg=%s" % (code, message))
        return False
    except Exception as error:
        log("   ⚠️ 触发活动福利失败（不影响签到）：%s" % error)
        return False


def with_promotion(account, success, message):
    """在签到结果后附加活动福利状态；未到账则先打一发登录触发。"""
    status = promotion_status(account)
    if status is None:
        return success, message
    if not status.get("granted"):
        if trigger_login_active(account):
            time.sleep(PROMOTION_SETTLE_SECONDS)
            retry = promotion_status(account)
            if retry is not None:
                status = retry
    if status.get("granted"):
        return success, "%s；活动福利 +%s 已到账" % (message, status.get("points") or 0)
    return success, "%s；活动福利今天尚未到账（多为跨零点的发放延迟，明天再看即可）" % message

# ---------- 推送 ----------

def post_json(url, payload, timeout=20):
    session = requests.Session()
    session.trust_env = False
    return session.post(url, json=payload, timeout=timeout, verify=False)


def _env(name):
    return os.environ.get(name, "").strip()


def notify_pushplus(title, content):
    token = _env("PUSHPLUS_TOKEN")
    if not token:
        return False
    try:
        text = (content[:18000] + "\n...(已截断)") if len(content) > 18000 else content
        answer = post_json("https://www.pushplus.plus/send",
                           {"token": token, "title": title, "content": text, "template": "txt"})
        return str(json_of(answer).get("code")) == "200"
    except Exception:
        return False


def notify_bark(title, content):
    endpoint = _env("BARK_URL").rstrip("/")
    if not endpoint:
        return False
    try:
        answer = post_json(endpoint, {"title": title, "body": content, "group": "AutoClaw"})
        return json_of(answer).get("code") == 200
    except Exception:
        return False


def notify_wecom(title, content):
    hook = _env("WECOM_WEBHOOK")
    if not hook:
        return False
    if not hook.startswith("http"):
        hook = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + hook
    try:
        answer = post_json(hook, {"msgtype": "text",
                                  "text": {"content": ("%s\n%s" % (title, content))[:2000]}})
        return json_of(answer).get("errcode") == 0
    except Exception:
        return False


def notify_dingtalk(title, content):
    hook = _env("DINGTALK_WEBHOOK")
    if not hook:
        return False
    try:
        secret = _env("DINGTALK_SECRET")
        if secret:
            stamp = str(int(time.time() * 1000))
            digest = hmac.new(secret.encode(), ("%s\n%s" % (stamp, secret)).encode(),
                              hashlib.sha256).digest()
            hook += ("&" if "?" in hook else "?") + "timestamp=%s&sign=%s" % (
                stamp, requests.utils.quote(base64.b64encode(digest)))
        answer = post_json(hook, {"msgtype": "text",
                                  "text": {"content": "%s\n%s" % (title, content)}})
        return json_of(answer).get("errcode") == 0
    except Exception:
        return False


def notify_ql(title, content):
    try:
        from notify import send as panel_send
        panel_send(title, content)
        return True
    except Exception:
        pass
    endpoint = _env("QL_URL").rstrip("/")
    token = _env("QL_TOKEN")
    if not endpoint or not token:
        return False
    try:
        session = requests.Session()
        session.trust_env = False
        answer = session.post(endpoint + "/api/system/notify?token=" + token,
                              json={"title": title, "content": content}, timeout=15, verify=False)
        return str(json_of(answer).get("code")) in ("0", "200")
    except Exception:
        return False


def notify_all(title, content):
    handlers = (notify_pushplus, notify_bark, notify_wecom, notify_dingtalk, notify_ql)
    if not any(handler(title, content) for handler in handlers):
        log("（未配置推送渠道，本次只记录日志）")


# ---------- 账号解析与主流程 ----------

def looks_like_token(value):
    value = (value or "").strip()
    return (value.startswith(("eyJ", "Bearer "))
            or value.count(".") >= 2 or len(value) > 80)


def parse_accounts(raw):
    accounts = []
    for index, line in enumerate(split_accounts(raw), 1):
        parts = [part.strip() for part in line.split("|")]
        note = "账号%d" % index
        token = refresh = device = ""
        if len(parts) >= 4:
            note, token, refresh, device = parts[0], parts[1], parts[2], parts[3]
        elif len(parts) == 3:
            first, second, third = parts
            if looks_like_token(first):
                token, refresh, device = first, second, third
            else:
                note, token, refresh = first, second, third
        elif len(parts) == 2:
            first, second = parts
            if looks_like_token(first) and looks_like_token(second):
                token, refresh = first, second
            elif looks_like_token(second):
                note, token = first, second
            else:
                token, refresh = first, second
        else:
            token = parts[0]
        token = strip_bearer(token)
        if token:
            accounts.append({"note": note, "access": token, "refresh": strip_bearer(refresh),
                             "device_id": device})
    return accounts


def main():
    global ONLY, REFRESH_ONLY, NO_NOTIFY
    args = sys.argv[1:]
    if "--refresh-only" in args:
        REFRESH_ONLY = True
    if "--no-notify" in args:
        NO_NOTIFY = True
    if "--only" in args:
        try:
            ONLY = int(args[args.index("--only") + 1])
        except Exception:
            ONLY = None

    accounts = parse_accounts(os.environ.get("AUTOCLAW_INTL_TOKENS", ""))
    if not accounts:
        log("❌ 未配置 AUTOCLAW_INTL_TOKENS（多条用换行或 & 分隔；每条: token 或 token|refresh_token|device_id）")
        return

    log("╔════════════════════════════════════╗")
    log("║ 🐾 AutoClaw 国际版 每日签到        ║")
    log("╚════════════════════════════════════╝")
    log("👥 账号数: %d  userapi: %s" % (len(accounts), USERAPI))

    report = []
    for index, account in enumerate(accounts, 1):
        if ONLY and index != ONLY:
            continue
        apply_store(account)
        log("👤 [%d] %s  token=%s" % (index, account["note"], mask(account["access"])))
        if REFRESH_ONLY:
            try:
                refresh_account(account)
                report.append("账号%d %s: ✅ token 续期成功" % (index, account["note"]))
            except Exception as error:
                report.append("账号%d %s: ❌ token 续期失败: %s" % (index, account["note"], error))
            continue
        try:
            success, message = with_promotion(account, *do_checkin(account))
            log("   %s %s" % ("✅" if success else "ℹ️", message))
            report.append("账号%d %s: %s %s" % (index, account["note"], "✅" if success else "ℹ️", message))
        except Exception as error:
            log("   ❌ 异常: %s" % error)
            report.append("账号%d %s: ❌ %s" % (index, account["note"], error))
        time.sleep(1.5)

    summary = "🐾 AutoClaw 国际版签到报告\n" + "\n".join(report) + "\n🕐 " + time.strftime("%Y-%m-%d %H:%M")
    log(summary)
    if not NO_NOTIFY and not REFRESH_ONLY:
        notify_all("🐾 AutoClaw 国际版签到报告", summary)


if __name__ == "__main__":
    main()
