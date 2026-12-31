#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用模拟时钟 + 假飞书客户端验证提醒状态机。"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import attendance_reminder as reminder_mod
from attendance_reminder import (
    FeishuClient,
    ReminderEngine,
    build_events,
    next_slot,
    resolve_tz,
)

TZ = resolve_tz("Asia/Shanghai")

# 2026-12-31 的真实打卡时刻（来自飞书考勤接口）
T_IN1 = 1798676940   # 08:29 上班
T_OUT1 = 1798689600  # 12:00 下班
T_IN2 = 1798694940   # 13:29 上班
T_OUT2 = 1798711200  # 18:00 下班
DAY = 20261231
DAY_END = 1798732800  # 2027-01-01 00:00:00 +08

CFG = {
    "employee_type": "employee_id",
    "employee_id": "user_test_employee",
    "receive_open_id": "ou_test",
    "timezone": "Asia/Shanghai",
    "lead_seconds": 60,
    "overdue_seconds": 60,
    "repeat_every_minutes": 5,
    "max_overdue_minutes": 0,  # 旧测试默认不限制延迟提醒时长
    "catchup_grace_seconds": 600,
    "stop_last_event_at_day_end": True,
    "monitor_check_in": True,
    "monitor_check_out": True,
    "tick_seconds": 10,
    "schedule_refresh_seconds": 1800,
    "query_cache_seconds": 15,
    "retry_backoff_seconds": 20,
}


def default_segments():
    return [
        {"in": T_IN1, "out": T_OUT1},
        {"in": T_IN2, "out": T_OUT2},
    ]


class Clock:
    def __init__(self, t):
        self.t = t


class FakeClient:
    """按假时钟动态计算考勤结果。"""

    def __init__(self, schedule, clock):
        self.schedule = schedule
        self.clock = clock
        self.cards = []
        self.fail_send = 0
        self.fail_query = 0
        self.query_calls = 0

    def query_day(self, day, force=False, now=None):
        now = self.clock.t if now is None else now
        self.query_calls += 1
        if self.fail_query > 0:
            self.fail_query -= 1
            raise RuntimeError("simulated query failure")
        segs = self.schedule.get(int(day))
        if not segs:
            return []
        records = []
        for seg in segs:
            rec = {}
            for kind in ("in", "out"):
                t = seg[kind]
                base = seg.get(kind + "_result", "Todo")
                rec["check_in_shift_time" if kind == "in" else "check_out_shift_time"] = str(t)
                no_need_after = seg.get(kind + "_no_need_after")
                if base == "NoNeedCheck":
                    res = "NoNeedCheck"
                elif no_need_after is not None and now >= no_need_after:
                    res = "NoNeedCheck"
                else:
                    punch = seg.get(kind + "_punch")
                    if punch is not None and now >= punch:
                        res = seg.get(kind + "_punch_result", "Normal")
                    elif now >= t:
                        res = "Lack"
                    else:
                        res = "Todo"
                rec["check_in_result" if kind == "in" else "check_out_result"] = res
            records.append(rec)
        return [{"day": int(day), "records": records}]

    def send_card(self, card, idem):
        if self.fail_send > 0:
            self.fail_send -= 1
            raise RuntimeError("simulated send failure")
        self.cards.append(
            {
                "now": self.clock.t,
                "idem": idem,
                "template": card["header"]["template"],
                "title": card["header"]["title"]["content"],
                "card": card,
            }
        )
        return {"ok": True}


def card_body(entry):
    return "\n".join(
        el.get("text", {}).get("content", "")
        for el in entry["card"].get("elements", [])
        if isinstance(el, dict) and el.get("tag") == "div"
    )


def card_event_time(entry):
    m = re.search(r"打卡时间：\*\* (\d{4}-\d{2}-\d{2} \d{2}:\d{2})", card_body(entry))
    return m.group(1) if m else None


class EngineTestCase(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "state.json"
        self.clock = Clock(T_IN1 - 3600)
        self.logger = logging.getLogger("reminder.test")

    def tearDown(self):
        logging.disable(logging.NOTSET)
        self.tmp.cleanup()

    def new_engine(self, schedule, cfg=None):
        client = FakeClient(schedule, self.clock)
        engine = ReminderEngine(
            cfg or CFG,
            client,
            self.state_path,
            now_fn=lambda: self.clock.t,
            logger=self.logger,
        )
        return engine, client

    def run_range(self, engine, start, end, step=10):
        t = start
        while t <= end:
            self.clock.t = t
            engine.tick(t)
            t += step

    def cards_by_time(self, client, hm):
        return [c for c in client.cards if card_event_time(c) and card_event_time(c).endswith(hm)]


class TestScheduleParsing(EngineTestCase):
    def test_build_events_skips_no_need_check(self):
        raw = [
            {
                "day": DAY,
                "records": [
                    {
                        "check_in_shift_time": str(T_IN1),
                        "check_out_shift_time": str(T_OUT1),
                        "check_in_result": "Todo",
                        "check_out_result": "NoNeedCheck",
                    },
                    {
                        "check_in_shift_time": str(T_IN2),
                        "check_out_shift_time": str(T_OUT2),
                        "check_in_result": "Todo",
                        "check_out_result": "Todo",
                    },
                ],
            }
        ]
        events = build_events(raw)
        self.assertEqual(
            [(e["time"], e["kind"]) for e in events],
            [(T_IN1, "in"), (T_IN2, "in"), (T_OUT2, "out")],
        )

    def test_build_events_monitor_flags(self):
        raw = [
            {
                "day": DAY,
                "records": [
                    {
                        "check_in_shift_time": str(T_IN1),
                        "check_out_shift_time": str(T_OUT1),
                        "check_in_result": "Todo",
                        "check_out_result": "Todo",
                    }
                ],
            }
        ]
        self.assertEqual([e["kind"] for e in build_events(raw, True, False)], ["in"])
        self.assertEqual([e["kind"] for e in build_events(raw, False, True)], ["out"])
        self.assertEqual(build_events(raw, False, False), [])


class TestDateFiltering(EngineTestCase):
    def test_day_allowed_dates(self):
        cfg = dict(CFG, reminder_dates=["2026-12-31"], reminder_weekdays=[])
        engine, _ = self.new_engine({DAY: default_segments()}, cfg)
        self.assertTrue(engine._day_allowed(DAY))
        self.assertFalse(engine._day_allowed(20270101))

    def test_day_allowed_weekdays(self):
        cfg = dict(CFG, reminder_dates=[], reminder_weekdays=[1, 2, 3, 4, 5])
        engine, _ = self.new_engine({DAY: default_segments()}, cfg)
        self.assertTrue(engine._day_allowed(20261231))  # 周四
        self.assertTrue(engine._day_allowed(20270101))  # 周五
        self.assertFalse(engine._day_allowed(20270102))  # 周六

    def test_day_allowed_dates_and_weekdays_union_with_explicit_date_override(self):
        cfg = dict(CFG, reminder_dates=["2026-12-31"], reminder_weekdays=[1, 2, 3, 4, 5])
        engine, _ = self.new_engine({DAY: default_segments()}, cfg)
        self.assertTrue(engine._day_allowed(20261231))
        self.assertTrue(engine._day_allowed(20270101))  # 周五，由星期规则开启
        self.assertFalse(engine._day_allowed(20270102))  # 周六，未被指定

        # 明确点击开启的周六日期覆盖星期规则
        cfg2 = dict(CFG, reminder_dates=["2027-01-02"], reminder_weekdays=[1, 2, 3, 4, 5])
        engine2, _ = self.new_engine({DAY: default_segments()}, cfg2)
        self.assertTrue(engine2._day_allowed(20270102))  # 周六被指定 -> 开启
        self.assertTrue(engine2._day_allowed(20270101))  # 周五由星期规则开启
        self.assertTrue(engine2._day_allowed(20270104))  # 周一由星期规则开启
        self.assertFalse(engine2._day_allowed(20270103))  # 周日未指定且不在星期规则

        # 两者都为空 = 所有日期
        cfg3 = dict(CFG, reminder_dates=[], reminder_weekdays=[])
        engine3, _ = self.new_engine({DAY: default_segments()}, cfg3)
        self.assertTrue(engine3._day_allowed(20270102))

    def test_disallowed_day_produces_no_events_or_cards(self):
        cfg = dict(CFG, reminder_dates=["2027-01-01"], reminder_weekdays=[])
        engine, client = self.new_engine({DAY: default_segments()}, cfg)
        self.run_range(engine, T_IN1 - 300, T_IN1 + 600)
        self.assertEqual(client.cards, [])
        self.assertEqual(engine.events_today, [])
        self.assertNotIn(f"{DAY}-{T_IN1}-in", engine.state["events"])

    def test_excluded_date_overrides_dates_and_weekdays(self):
        cfg = dict(
            CFG,
            reminder_dates=["2026-12-31", "2027-01-01"],
            reminder_weekdays=[1, 2, 3, 4, 5],
            excluded_dates=["2026-12-31"],
        )
        engine, _ = self.new_engine({DAY: default_segments()}, cfg)
        self.assertFalse(engine._day_allowed(DAY))
        self.assertTrue(engine._day_allowed(20270101))
        # 不指定日期/星期时，excluded_dates 仍然生效
        cfg2 = dict(CFG, reminder_dates=[], reminder_weekdays=[], excluded_dates=["2027-01-02"])
        engine2, _ = self.new_engine({DAY: default_segments()}, cfg2)
        self.assertFalse(engine2._day_allowed(20270102))
        self.assertTrue(engine2._day_allowed(20270101))

    def test_excluded_day_produces_no_events_or_cards(self):
        cfg = dict(CFG, reminder_dates=[], reminder_weekdays=[], excluded_dates=["2026-12-31"])
        engine, client = self.new_engine({DAY: default_segments()}, cfg)
        self.run_range(engine, T_IN1 - 300, T_IN1 + 600)
        self.assertEqual(client.cards, [])
        self.assertEqual(engine.events_today, [])


class TestServiceSingleInstance(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows named mutex")
    def test_second_service_lock_rejected(self):
        from attendance_reminder import acquire_service_instance_lock

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            self.assertTrue(acquire_service_instance_lock(state_path))
            self.assertFalse(acquire_service_instance_lock(state_path))
            self.assertTrue(acquire_service_instance_lock(Path(tmp) / "other-state.json"))


class TestCliProfileArguments(EngineTestCase):
    def _fake_proc(self, payload):
        proc = mock.Mock()
        proc.stdout = __import__("json").dumps(payload, ensure_ascii=False)
        proc.stderr = ""
        proc.returncode = 0
        return proc

    def test_send_uses_send_profile(self):
        cfg = dict(CFG, send_profile="xs2026")
        client = FeishuClient(cfg, self.logger)
        fake = self._fake_proc({"ok": True, "data": {"message_id": "om_x"}})
        with mock.patch("attendance_reminder.subprocess.run", return_value=fake) as patched:
            client.send_card({"a": 1}, "idem-1")
        argv = patched.call_args[0][0]
        self.assertEqual(argv[:3], [client.cli, "--profile", "xs2026"])
        self.assertIn("interactive", argv)
        self.assertIn("--content", argv)

    def test_attendance_query_uses_attendance_profile(self):
        cfg = dict(CFG, attendance_profile="feishu-ask")
        client = FeishuClient(cfg, self.logger)
        fake = self._fake_proc({"ok": True, "data": {"user_task_results": []}})
        with mock.patch("attendance_reminder.subprocess.run", return_value=fake) as patched:
            client.query_day(DAY, force=True)
        argv = patched.call_args[0][0]
        self.assertEqual(argv[:3], [client.cli, "--profile", "feishu-ask"])
        self.assertEqual(argv[3], "attendance")


class _FakeHttpResponse:
    def __init__(self, payload):
        self._data = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._data


class TestDirectAppCredentialsApi(EngineTestCase):
    def _client(self):
        cfg = dict(
            CFG,
            send_app_id="cli_test_sender",
            send_app_secret="test-secret",
            receive_open_id="ou_test_recipient",
        )
        return FeishuClient(cfg, self.logger)

    def test_send_card_uses_tenant_token_and_messages_api(self):
        client = self._client()
        assert client.use_direct_send()
        responses = [
            _FakeHttpResponse({"code": 0, "msg": "ok", "tenant_access_token": "t-token", "expire": 7200}),
            _FakeHttpResponse({"code": 0, "msg": "success", "data": {"message_id": "om_1"}}),
            _FakeHttpResponse({"code": 0, "msg": "success", "data": {"message_id": "om_2"}}),
        ]
        card = {"header": {"template": "green"}}
        with mock.patch(
            "attendance_reminder.urllib.request.urlopen", side_effect=responses
        ) as patched:
            res1 = client.send_card(card, "idem-1")
            res2 = client.send_card(card, "idem-2")
        self.assertEqual(res1["data"]["message_id"], "om_1")
        self.assertEqual(res2["data"]["message_id"], "om_2")
        # 两次发送只请求一次 tenant_access_token（有缓存）
        self.assertEqual(patched.call_count, 3)
        token_req = patched.call_args_list[0].args[0]
        self.assertEqual(
            token_req.full_url,
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        )
        token_body = json.loads(token_req.data.decode("utf-8"))
        self.assertEqual(token_body, {"app_id": "cli_test_sender", "app_secret": "test-secret"})
        msg_req = patched.call_args_list[1].args[0]
        self.assertEqual(
            msg_req.full_url,
            "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id",
        )
        self.assertEqual(msg_req.get_header("Authorization"), "Bearer t-token")
        msg_body = json.loads(msg_req.data.decode("utf-8"))
        self.assertEqual(msg_body["receive_id"], "ou_test_recipient")
        self.assertEqual(msg_body["msg_type"], "interactive")
        self.assertEqual(msg_body["uuid"], "idem-1")
        self.assertEqual(json.loads(msg_body["content"]), card)

    def test_verify_user_uses_tenant_token_and_contact_api(self):
        client = self._client()
        with mock.patch.object(client, "_get_tenant_access_token", return_value="t-token"):
            with mock.patch.object(
                client, "_http_json", return_value={"code": 0, "data": {"user": {"name": "测试用户"}}}
            ) as patched:
                name = client.verify_user("ou_test_recipient")
        self.assertEqual(name, "测试用户")
        args, kwargs = patched.call_args
        self.assertEqual(args[0], "GET")
        self.assertIn("/open-apis/contact/v3/users/ou_test_recipient?user_id_type=open_id", args[1])
        self.assertEqual(kwargs.get("token"), "t-token")

    def test_resolve_user_by_user_id_returns_app_scoped_open_id(self):
        client = self._client()
        with mock.patch.object(client, "_get_tenant_access_token", return_value="t-token"):
            with mock.patch.object(
                client,
                "_http_json",
                return_value={"code": 0, "data": {"user": {"open_id": "ou_x", "name": "张三"}}},
            ) as patched:
                result = client.resolve_user_by_user_id("employee-1")
        self.assertEqual(result, {"open_id": "ou_x", "name": "张三"})
        args, kwargs = patched.call_args
        self.assertEqual(args[0], "GET")
        self.assertIn("/open-apis/contact/v3/users/employee-1?user_id_type=user_id", args[1])
        self.assertEqual(kwargs.get("token"), "t-token")


class TestReminderBehaviour(EngineTestCase):
    def test_never_punched_full_window(self):
        schedule = {DAY: default_segments()}
        engine, client = self.new_engine(schedule)
        self.run_range(engine, T_IN1 - 1800, T_OUT1 + 360)  # 08:00 -> 12:06

        in_cards = self.cards_by_time(client, "08:29")
        self.assertTrue(in_cards, "应有 08:29 上班提醒")
        self.assertEqual(in_cards[0]["template"], "green")
        self.assertEqual(in_cards[0]["now"], T_IN1 - 60)
        self.assertIn("上班打卡", in_cards[0]["title"])

        reds = [c for c in in_cards if c["template"] == "red"]
        self.assertTrue(all(c["template"] == "red" for c in in_cards[1:]))
        self.assertEqual(reds[0]["now"], T_IN1 + 60)
        self.assertIn("上班打卡未打卡", reds[0]["title"])
        self.assertIn("第 1 次", card_body(reds[0]))
        self.assertIn("第 2 次", card_body(reds[1]))

        expected = [T_IN1 + 60]
        n = 1
        while T_IN1 + 300 * n < T_OUT1:
            expected.append(T_IN1 + 300 * n)
            n += 1
        self.assertEqual([c["now"] for c in reds], expected)
        # 到达下一个打卡时刻（12:00）后不再为 08:29 发送任何卡片
        self.assertTrue(all(c["now"] < T_OUT1 for c in in_cards))

        out_cards = self.cards_by_time(client, "12:00")
        self.assertEqual(out_cards[0]["template"], "green")
        self.assertEqual(out_cards[0]["now"], T_OUT1 - 60)
        self.assertIn("下班打卡", out_cards[0]["title"])
        self.assertEqual(out_cards[1]["template"], "red")
        self.assertEqual(out_cards[1]["now"], T_OUT1 + 60)
        self.assertEqual(out_cards[2]["now"], T_OUT1 + 300)

        state = engine.state["events"]
        st_in = state[f"{DAY}-{T_IN1}-in"]
        self.assertEqual(st_in["phase"], "stopped")
        self.assertEqual(st_in["green_count"], 1)
        self.assertEqual(st_in["red_count"], len(reds))

    def test_max_overdue_minutes_caps_repeat_reminders(self):
        cfg = dict(CFG, max_overdue_minutes=180)  # 只在 T+180 分钟内重复提醒
        schedule = {DAY: default_segments()}
        engine, client = self.new_engine(schedule, cfg)
        limit = T_IN1 + 180 * 60
        self.run_range(engine, T_IN1 - 300, limit + 600)

        cards = self.cards_by_time(client, "08:29")
        self.assertEqual(cards[0]["template"], "green")
        self.assertEqual(cards[0]["now"], T_IN1 - 60)
        reds = [c for c in cards if c["template"] == "red"]
        expected = [T_IN1 + 60]
        n = 1
        while T_IN1 + 300 * n < limit:
            expected.append(T_IN1 + 300 * n)
            n += 1
        self.assertEqual([c["now"] for c in reds], expected)
        self.assertTrue(all(c["now"] < limit for c in cards))
        self.assertEqual(reds[-1]["now"], limit - 300)
        st = engine.state["events"][f"{DAY}-{T_IN1}-in"]
        self.assertEqual(st["phase"], "stopped")
        self.assertEqual(st["red_count"], len(reds))

    def test_tiny_overdue_limit_still_sends_first_red_then_stops(self):
        cfg = dict(CFG, max_overdue_minutes=0.5)  # 30 秒上限，小于首次超时 60 秒
        engine, client = self.new_engine({DAY: default_segments()}, cfg)
        self.run_range(engine, T_IN1 - 300, T_IN1 + 600)
        cards = self.cards_by_time(client, "08:29")
        self.assertEqual([c["template"] for c in cards], ["green", "red"])
        self.assertEqual([c["now"] for c in cards], [T_IN1 - 60, T_IN1 + 60])
        st = engine.state["events"][f"{DAY}-{T_IN1}-in"]
        self.assertEqual(st["phase"], "stopped")
        self.assertEqual(st["red_count"], 1)

    def test_already_punched_before_lead_no_cards(self):
        segs = default_segments()
        segs[0]["in_punch"] = T_IN1 - 300  # 08:24 已打卡
        engine, client = self.new_engine({DAY: segs})
        self.run_range(engine, T_IN1 - 1800, T_IN1 + 1200)  # 08:00 -> 08:49

        self.assertEqual(client.cards, [])
        st = engine.state["events"][f"{DAY}-{T_IN1}-in"]
        self.assertEqual(st["phase"], "done")
        self.assertEqual(st["green_count"], 0)
        self.assertEqual(st["red_count"], 0)

    def test_punched_late_just_after_punch_time_no_red(self):
        segs = default_segments()
        segs[0]["in_punch"] = T_IN1 + 20
        segs[0]["in_punch_result"] = "Late"
        engine, client = self.new_engine({DAY: segs})
        self.run_range(engine, T_IN1 - 1800, T_IN1 + 1800)  # 08:00 -> 08:58

        self.assertEqual([c["template"] for c in client.cards], ["green"])
        self.assertEqual(client.cards[0]["now"], T_IN1 - 60)
        st = engine.state["events"][f"{DAY}-{T_IN1}-in"]
        self.assertEqual(st["phase"], "done")
        self.assertEqual(st["last_result"], "Late")

    def test_punched_after_first_red_stops_followups(self):
        segs = default_segments()
        segs[0]["in_punch"] = T_IN1 + 240  # 08:33 打卡
        segs[0]["in_punch_result"] = "Late"
        engine, client = self.new_engine({DAY: segs})
        self.run_range(engine, T_IN1 - 1800, T_IN1 + 1800)  # 08:00 -> 08:58

        self.assertEqual([c["template"] for c in client.cards], ["green", "red"])
        self.assertEqual([c["now"] for c in client.cards], [T_IN1 - 60, T_IN1 + 60])
        st = engine.state["events"][f"{DAY}-{T_IN1}-in"]
        self.assertEqual(st["phase"], "done")
        self.assertEqual(st["red_count"], 1)

    def test_no_need_check_appearing_after_start_stops_reminder(self):
        segs = default_segments()
        # 真实遇到过的情况：11:59 查还是 Todo，12:01 再查变成了 NoNeedCheck
        segs[0]["out_no_need_after"] = T_OUT1 + 30
        engine, client = self.new_engine({DAY: segs})
        self.run_range(engine, T_OUT1 - 300, T_OUT1 + 600)  # 11:55 -> 12:10

        cards = self.cards_by_time(client, "12:00")
        self.assertEqual([c["template"] for c in cards], ["green"])
        self.assertEqual(cards[0]["now"], T_OUT1 - 60)
        st = engine.state["events"][f"{DAY}-{T_OUT1}-out"]
        self.assertEqual(st["phase"], "done")
        self.assertEqual(st["last_action"], "no_need_check")
        self.assertEqual(st["red_count"], 0)

    def test_no_need_check_before_lead_sends_no_green(self):
        segs = default_segments()
        segs[0]["out_no_need_after"] = T_OUT1 - 120
        engine, client = self.new_engine({DAY: segs})
        self.run_range(engine, T_OUT1 - 300, T_OUT1 + 600)  # 11:55 -> 12:10
        self.assertEqual(client.cards, [])
        st = engine.state["events"][f"{DAY}-{T_OUT1}-out"]
        self.assertEqual(st["phase"], "done")
        self.assertEqual(st["last_action"], "no_need_check")

    def test_restart_continues_state_without_duplicates(self):
        segs = default_segments()
        segs[0]["in_punch"] = T_IN1 + 240
        engine1, client1 = self.new_engine({DAY: segs})
        self.run_range(engine1, T_IN1 - 1800, T_IN1 + 180)  # 08:00 -> 08:32
        self.assertEqual([c["now"] for c in client1.cards], [T_IN1 - 60, T_IN1 + 60])

        # 模拟进程重启：新引擎、同一状态文件、同一时钟
        engine2, client2 = self.new_engine({DAY: segs})
        engine2.now_fn = lambda: self.clock.t
        self.run_range(engine2, T_IN1 + 190, T_IN1 + 1800)  # 08:32:10 -> 08:59
        self.assertEqual(client2.cards, [])
        st = engine2.state["events"][f"{DAY}-{T_IN1}-in"]
        self.assertEqual(st["phase"], "done")

    def test_late_start_skips_expired_window(self):
        schedule = {DAY: default_segments()}
        engine, client = self.new_engine(schedule)
        start = T_IN1 + 5400  # 10:00，早已超过 08:29 的宽限窗口
        self.run_range(engine, start, start + 600)  # 10:00 -> 10:10
        self.assertEqual(client.cards, [])
        st = engine.state["events"][f"{DAY}-{T_IN1}-in"]
        self.assertEqual(st["phase"], "skipped")

    def test_last_event_stops_at_day_end(self):
        schedule = {DAY: default_segments()}
        engine, client = self.new_engine(schedule)
        self.run_range(engine, T_OUT2 - 600, DAY_END - 10, step=10)  # 17:50 -> 23:59:50
        cards = self.cards_by_time(client, "18:00")
        self.assertTrue(cards)
        self.assertEqual(cards[0]["template"], "green")
        self.assertEqual(cards[0]["now"], T_OUT2 - 60)
        reds = cards[1:]
        self.assertEqual(reds[0]["now"], T_OUT2 + 60)
        expected = [T_OUT2 + 60]
        n = 1
        while T_OUT2 + 300 * n < DAY_END:
            expected.append(T_OUT2 + 300 * n)
            n += 1
        self.assertEqual([c["now"] for c in reds], expected)
        self.assertTrue(all(c["now"] < DAY_END for c in cards))
        st = engine.state["events"][f"{DAY}-{T_OUT2}-out"]
        self.assertEqual(st["phase"], "stopped")
        self.assertEqual(st["red_count"], len(reds))

    def test_overnight_can_be_enabled(self):
        cfg = dict(CFG, stop_last_event_at_day_end=False)
        schedule = {
            DAY: [{"in": T_IN1, "out": T_OUT1}],
            20270101: [{"in": 1798763340, "out": 1798776000}],  # 次日 08:29 / 12:00
        }
        engine, client = self.new_engine(schedule, cfg)
        self.run_range(engine, T_OUT1 - 300, T_OUT1 + 900, step=30)  # 11:55 -> 12:15
        cards = self.cards_by_time(client, "12:00")
        reds = [c for c in cards if c["template"] == "red"]
        self.assertTrue(reds)
        st = engine.state["events"][f"{DAY}-{T_OUT1}-out"]
        self.assertEqual(st["phase"], "tracking")
        # 次日第一次打卡时间 08:29 为停止点
        self.assertEqual(engine._cutoff(next(e for e in engine.events_today if e["time"] == T_OUT1)),
                         1798763340)
        # 手动推进到次日 08:28 应触发次日上班的绿色提醒，且 12:00 事件被收尾
        self.clock.t = 1798763340 - 60
        engine.tick(self.clock.t)
        st = engine.state["events"][f"{DAY}-{T_OUT1}-out"]
        self.assertEqual(st["phase"], "stopped")
        self.assertTrue(any(c["template"] == "green" and "08:29" in (card_event_time(c) or "")
                            for c in client.cards))

    def test_send_failure_retries_without_duplicate(self):
        segs = default_segments()
        engine, client = self.new_engine({DAY: segs})
        client.fail_send = 1
        # 08:28:00 发送第一次失败 -> retry_after 20s
        self.clock.t = T_IN1 - 60
        engine.tick(self.clock.t)
        self.assertEqual(client.cards, [])
        self.clock.t = T_IN1 - 40
        engine.tick(self.clock.t)
        self.assertEqual(len(client.cards), 1)
        self.assertEqual(client.cards[0]["now"], T_IN1 - 40)
        self.assertEqual(client.cards[0]["idem"], f"{DAY}-{T_IN1}-in-pre")

    def test_query_failure_retries(self):
        segs = default_segments()
        engine, client = self.new_engine({DAY: segs})
        # 先加载好当天安排
        self.clock.t = T_IN1 - 300
        engine.tick(self.clock.t)
        # 到点时考勤查询失败，不应误发卡片
        self.clock.t = T_IN1 - 60
        client.fail_query = 1
        engine.tick(self.clock.t)
        self.assertEqual(client.cards, [])
        # 退避 20 秒后重试成功
        self.clock.t = T_IN1 - 40
        engine.tick(self.clock.t)
        self.assertEqual(len(client.cards), 1)
        self.assertEqual(client.cards[0]["now"], T_IN1 - 40)

    def test_next_slot_helpers(self):
        self.assertEqual(next_slot(T_IN1, 300, T_IN1 + 60), T_IN1 + 300)
        self.assertEqual(next_slot(T_IN1, 300, T_IN1 + 300), T_IN1 + 600)
        self.assertEqual(next_slot(T_IN1, 300, T_IN1 + 301), T_IN1 + 600)


class ReminderMainConfigErrorTests(unittest.TestCase):
    def test_missing_employee_id_is_logged_and_returns_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            cfg = dict(CFG)
            cfg["employee_id"] = ""
            config_path = tmpdir / "config.json"
            config_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            logger = logging.getLogger("reminder")
            old_handlers = list(logger.handlers)
            try:
                with mock.patch.object(reminder_mod, "BASE_DIR", tmpdir):
                    code = reminder_mod.main(
                        ["--config", str(config_path), "--once", "--dry-run"]
                    )
                self.assertEqual(code, 2)
                log_path = tmpdir / "logs" / "attendance_reminder.log"
                log_text = log_path.read_text(encoding="utf-8")
                self.assertIn("缺少 employee_id", log_text)
            finally:
                for handler in list(logger.handlers):
                    if handler not in old_handlers:
                        logger.removeHandler(handler)
                        handler.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
