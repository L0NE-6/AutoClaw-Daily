import json
import unittest
from unittest import mock

import autoclaw_cn_daily as daily


class FakeResponse:
    def __init__(self, payload=None, status_code=200):
        self.payload = payload if payload is not None else {}
        self.status_code = status_code
        self.text = json.dumps(self.payload, ensure_ascii=False)

    def json(self):
        return self.payload


def account():
    return {"note": "主号", "access": "tok-1", "refresh": "ref-1", "device_id": "dev-1"}


def today():
    return daily.today_key()


def card_payload(over=None):
    data = {
        "biz_date": today(),
        "card_visible": True,
        "claim_status": "unclaimed",
        "total_claimable_amount": 300,
        "claimed_amount": 0,
        "daily": {
            "amount": 300,
            "validity_seconds": 86400,
            "streak": {"current_streak_days": 3},
        },
    }
    if over:
        data.update(over)
    return {"code": 0, "data": data}


class AutoClawTaskCenterTests(unittest.TestCase):
    def test_task_list_presses_all_tasks_and_skips_zombie(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=20, retries=3):
            calls.append((method, url, body))
            if url.endswith(daily.TASK_LIST_PATH):
                return FakeResponse({"code": 0, "data": [
                    {"task_id": "daily_signin", "status": "available"},
                    {"task_id": "daily_inspiration_center", "status": "available"},
                    {"task_id": "new_task", "status": "available"},
                    {"task_id": "done_task", "status": "completed"},
                ]})
            if url.endswith(daily.TASK_COMPLETE_PATH):
                task_id = (body or {}).get("task_id")
                return FakeResponse({"code": 0, "data": {
                    "success": True, "already_completed": False, "reward_points": 200 if task_id == "daily_signin" else 50,
                }})
            if url.endswith(daily.CHECKIN_CARD_PATH):
                return FakeResponse({"code": 0, "data": {"biz_date": today(), "card_visible": False}})
            raise AssertionError("unexpected request %s %s" % (method, url))

        with mock.patch.object(daily, "request", side_effect=fake_request):
            result = daily.run_task_center(account())

        self.assertEqual("claimed", result["outcome"])
        self.assertEqual(250, result["credit"])
        completed = [body["task_id"] for method, url, body in calls if url.endswith(daily.TASK_COMPLETE_PATH)]
        self.assertEqual(["daily_signin", "new_task"], completed)
        self.assertNotIn("daily_inspiration_center", completed)
        self.assertIn("灵感中心任务已跳过", result["message"])
        self.assertEqual(4, len(result["tasks"]))

    def test_completed_task_skips_press_and_card_claim_merges(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=20, retries=3):
            calls.append((method, url, headers, body))
            if url.endswith(daily.TASK_LIST_PATH):
                return FakeResponse({"code": 0, "data": [{"task_id": "daily_signin", "completed": True}]})
            if url.endswith(daily.CHECKIN_CARD_PATH):
                return FakeResponse(card_payload())
            if url.endswith(daily.CHECKIN_CLAIM_PATH):
                self.assertTrue(body["client_request_id"])
                self.assertRegex(
                    body["client_request_id"],
                    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
                )
                return FakeResponse({"code": 0, "data": {"result": "success", "claimed_amount": 300}})
            raise AssertionError("unexpected request %s %s" % (method, url))

        # 第一次读卡 unclaimed，第二次读卡 claimed（领取回读）
        state = {"card_reads": 0}
        original = fake_request

        def routed(method, url, headers=None, body=None, timeout=20, retries=3):
            if url.endswith(daily.CHECKIN_CARD_PATH):
                state["card_reads"] += 1
                if state["card_reads"] >= 2:
                    return FakeResponse(card_payload({
                        "claim_status": "claimed", "claimed_amount": 300, "total_claimable_amount": 0,
                    }))
            return original(method, url, headers=headers, body=body)

        with mock.patch.object(daily, "request", side_effect=routed):
            result = daily.run_task_center(account())

        self.assertEqual("claimed", result["outcome"])
        self.assertEqual(300, result["credit"])
        self.assertIn("今天已签到", result["message"])
        self.assertIn("签到卡 +300", result["message"])
        # 验证签到卡请求头是桌面端 2.6 指纹，且不带 magpie 的 X-Harness-Type
        card_call = next(call for call in calls if call[1].endswith(daily.CHECKIN_CARD_PATH))
        headers = card_call[2]
        self.assertEqual(daily.CHECKIN_CARD_UA, headers["User-Agent"])
        self.assertEqual("2.6.0", headers["X-Version"])
        self.assertEqual("win", headers["X-Tm"])
        self.assertNotIn("X-Harness-Type", headers)
        self.assertNotIn("X-Client-Type", headers)

    def test_card_day_not_turned_skips_claim(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=20, retries=3):
            calls.append((method, url))
            if url.endswith(daily.TASK_LIST_PATH):
                return FakeResponse({"code": 0, "data": [{"task_id": "daily_signin", "status": "completed"}]})
            if url.endswith(daily.CHECKIN_CARD_PATH):
                return FakeResponse({"code": 0, "data": {
                    "biz_date": "2020-01-01", "card_visible": True, "claim_status": "unclaimed",
                    "daily": {"amount": 300},
                }})
            raise AssertionError("unexpected request %s %s" % (method, url))

        with mock.patch.object(daily, "request", side_effect=fake_request):
            result = daily.run_task_center(account())
        self.assertEqual("done", result["outcome"])
        self.assertFalse(any(url.endswith(daily.CHECKIN_CLAIM_PATH) for _, url in calls))
        self.assertIn("尚未跨日", result["message"])

    def test_card_already_claimed_code_is_done(self):
        def fake_request(method, url, headers=None, body=None, timeout=20, retries=3):
            if url.endswith(daily.TASK_LIST_PATH):
                return FakeResponse({"code": 0, "data": [{"task_id": "daily_signin", "status": "completed"}]})
            if url.endswith(daily.CHECKIN_CARD_PATH):
                return FakeResponse(card_payload())
            if url.endswith(daily.CHECKIN_CLAIM_PATH):
                return FakeResponse({"code": daily.CARD_ALREADY_CLAIMED_CODE, "msg": "今日已领取"})
            raise AssertionError("unexpected request %s %s" % (method, url))

        with mock.patch.object(daily, "request", side_effect=fake_request):
            result = daily.run_task_center(account())
        self.assertEqual("done", result["outcome"])
        self.assertEqual(0, result["credit"])
        self.assertIn("签到卡今日已领", result["message"])

    def test_task_list_failure_falls_back_to_daily_signin(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=20, retries=3):
            calls.append((method, url, body))
            if url.endswith(daily.TASK_LIST_PATH):
                return FakeResponse({}, status_code=500)
            if url.endswith(daily.TASK_COMPLETE_PATH):
                return FakeResponse({"code": 0, "data": {"success": True, "reward_points": 200}})
            if url.endswith(daily.CHECKIN_CARD_PATH):
                return FakeResponse({"code": 0, "data": {}})
            raise AssertionError("unexpected request %s %s" % (method, url))

        with mock.patch.object(daily, "request", side_effect=fake_request):
            result = daily.run_task_center(account())
        self.assertEqual("claimed", result["outcome"])
        self.assertEqual(200, result["credit"])
        self.assertEqual(["daily_signin"], [body["task_id"] for m, u, body in calls if u.endswith(daily.TASK_COMPLETE_PATH)])

    def test_user_info_headers_use_official_desktop_fingerprint(self):
        headers = daily.user_info_headers("tok-1")
        self.assertEqual("AutoClaw/2.2.0 (win-x64)", headers["User-Agent"])
        self.assertEqual("2.2.0", headers["X-Version"])
        self.assertEqual("win-x64", headers["X-Tm"])
        self.assertEqual("AutoClaw20", headers["X-Channel"])
        self.assertEqual("Bearer tok-1", headers["Authorization"])


class RetiredTaskRouteTests(unittest.TestCase):
    def test_task_list_404_falls_back_to_claimed_card_without_card_visible(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=20, retries=3):
            calls.append((method, url, body))
            if url.endswith(daily.TASK_LIST_PATH):
                return FakeResponse({"message": "404 page not found"}, status_code=404)
            if url.endswith(daily.CHECKIN_CARD_PATH):
                # 上游卡片正文可能没有 card_visible 字段
                return FakeResponse({"code": 0, "data": {
                    "biz_date": today(),
                    "claim_status": "claimed",
                    "claimed_amount": 300,
                    "daily": {"amount": 300, "streak": {"current_streak_days": 5}},
                }})
            raise AssertionError("unexpected request %s %s" % (method, url))

        with mock.patch.object(daily, "request", side_effect=fake_request):
            result = daily.run_task_center(account())

        self.assertEqual("done", result["outcome"])
        self.assertEqual(0, result["credit"])
        self.assertIn("每日签到任务接口已下线，改用签到卡", result["message"])
        self.assertIn("签到卡今日已领", result["message"])
        self.assertFalse([u for m, u, b in calls if u.endswith(daily.TASK_COMPLETE_PATH)])

    def test_task_complete_404_is_gone_not_failed(self):
        def fake_request(method, url, headers=None, body=None, timeout=20, retries=3):
            if url.endswith(daily.TASK_LIST_PATH):
                return FakeResponse({"code": 0, "data": [
                    {"task_id": "daily_signin", "status": "available"}]})
            if url.endswith(daily.TASK_COMPLETE_PATH):
                return FakeResponse({"message": "404 page not found"}, status_code=404)
            if url.endswith(daily.CHECKIN_CARD_PATH):
                return FakeResponse({"code": 0, "data": {
                    "biz_date": today(), "claim_status": "claimed", "claimed_amount": 300}})
            raise AssertionError("unexpected request %s %s" % (method, url))

        with mock.patch.object(daily, "request", side_effect=fake_request):
            result = daily.run_task_center(account())

        self.assertEqual("done", result["outcome"])
        self.assertIn("每日签到任务接口已下线，改用签到卡", result["message"])
        self.assertEqual("gone", result["tasks"][0]["kind"])

    def test_unclaimed_card_without_card_visible_is_skipped(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=20, retries=3):
            calls.append((method, url, body))
            if url.endswith(daily.TASK_LIST_PATH):
                return FakeResponse({"message": "404 page not found"}, status_code=404)
            if url.endswith(daily.CHECKIN_CARD_PATH):
                return FakeResponse({"code": 0, "data": {
                    "biz_date": today(), "claim_status": "unclaimed", "total_claimable_amount": 300}})
            raise AssertionError("unexpected request %s %s" % (method, url))

        with mock.patch.object(daily, "request", side_effect=fake_request):
            result = daily.run_task_center(account())

        self.assertEqual("inactive", result["outcome"])
        self.assertFalse([u for m, u, b in calls if u.endswith(daily.CHECKIN_CLAIM_PATH)])


class AutoClawIntlRetiredRouteTests(unittest.TestCase):
    def test_intl_task_404_and_claimed_card_without_visible(self):
        import autoclaw_intl_daily as intl

        def fake_request(method, url, headers=None, body=None, timeout=20, retries=3):
            if url.endswith(intl.TASK_LIST_PATH):
                return FakeResponse({"message": "404 page not found"}, status_code=404)
            if url.endswith(intl.CHECKIN_CARD_PATH):
                return FakeResponse({"code": 0, "data": {
                    "biz_date": intl.today_key(), "claim_status": "claimed", "claimed_amount": 300}})
            raise AssertionError("unexpected request %s %s" % (method, url))

        with mock.patch.object(intl, "request", side_effect=fake_request):
            result = intl.run_task_center({"note": "intl", "access": "tok-1"})
        self.assertEqual("done", result["outcome"])
        self.assertIn("每日签到任务接口已下线，改用签到卡", result["message"])


if __name__ == "__main__":
    unittest.main()
