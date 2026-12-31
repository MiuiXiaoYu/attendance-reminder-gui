#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GUI 配置收集/保存逻辑测试（不启动真实提醒服务、不发送消息）。"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import tkinter as tk
import unittest
import uuid
from pathlib import Path
from unittest import mock

import attendance_gui as gui


class GuiConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self.tmp.name)
        cfg_source = gui.BASE_DIR / "config.json"
        if not cfg_source.exists():
            cfg_source = gui.BASE_DIR / "config.example.json"
        cfg = json.loads(cfg_source.read_text(encoding="utf-8"))
        cfg["employee_id"] = "e593ebee"
        cfg["send_profile"] = ""
        cfg["send_app_id"] = ""
        cfg["send_app_secret"] = ""
        cfg["attendance_profile"] = ""
        cfg["receive_open_id"] = "ou_c013cd10c4e3d7265d55e444cc93c59f"
        cfg["receive_name"] = ""
        cfg["reminder_dates"] = []
        cfg["excluded_dates"] = []
        cfg["reminder_weekdays"] = []
        cfg.update({
            "lead_seconds": 60,
            "overdue_seconds": 60,
            "repeat_every_minutes": 5,
            "max_overdue_minutes": 180,
            "catchup_grace_seconds": 600,
            "tick_seconds": 10,
            "schedule_refresh_seconds": 1800,
            "retry_backoff_seconds": 20,
            "monitor_check_in": True,
            "monitor_check_out": True,
            "stop_last_event_at_day_end": True,
        })
        self.cfg_path = self.tmpdir / "config.json"
        self.cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        self.patches = [
            mock.patch.object(gui, "CONFIG_PATH", self.cfg_path),
            mock.patch.object(gui, "STATE_FILE", self.tmpdir / "state.json"),
            mock.patch.object(gui, "LOG_FILE", self.tmpdir / "reminder.log"),
            mock.patch.object(gui, "CONSOLE_FILE", self.tmpdir / "console.log"),
            mock.patch.object(gui, "pystray", None),
        ]
        for p in self.patches:
            p.start()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = gui.AttendanceReminderApp(self.root)
        self.root.update_idletasks()

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_defaults_collect_roundtrip(self):
        cfg = self.app._collect_config()
        self.assertEqual(cfg["lead_seconds"], 60)
        self.assertEqual(cfg["overdue_seconds"], 60)
        self.assertEqual(cfg["repeat_every_minutes"], 5)
        self.assertEqual(cfg["catchup_grace_seconds"], 600)
        self.assertEqual(cfg["max_overdue_minutes"], 180)
        self.assertEqual(cfg["reminder_dates"], [])
        self.assertEqual(cfg["excluded_dates"], [])
        self.assertEqual(cfg["reminder_weekdays"], [])
        self.assertEqual(cfg["send_app_id"], "")
        self.assertEqual(cfg["send_app_secret"], "")
        self.assertEqual(cfg["receive_name"], "")
        self.assertEqual(cfg["receive_open_id"], "ou_c013cd10c4e3d7265d55e444cc93c59f")
        self.assertTrue(cfg["stop_last_event_at_day_end"])
        self.assertTrue(self.app._save_settings(show_message=False, restart=False))
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["lead_seconds"], 60)
        self.assertEqual(saved["reminder_dates"], [])
        self.assertEqual(saved["excluded_dates"], [])

    def test_edit_dates_weekdays_rules_and_recipient(self):
        self.app._set_date_state("2027-01-01", "on")
        self.app._set_date_state("2027-01-02", "on")
        self.app._set_date_state("2027-01-01", "default")
        self.assertEqual(self.app.selected_dates, {"2027-01-02"})
        self.app.weekday_vars[1].set(True)
        self.app.weekday_vars[5].set(True)
        self.app.lead_var.set("2")
        self.app.overdue_var.set("3")
        self.app.repeat_var.set("7")
        self.app.max_overdue_var.set("120")
        self.app.grace_var.set("15")
        self.app.tick_var.set("12")
        self.app.refresh_var.set("45")
        self.app.retry_var.set("25")
        self.app.monitor_out_var.set(False)
        self.app.overnight_var.set(True)
        self.app.app_id_var.set("cli_test_sender")
        self.app.app_secret_var.set("test-secret-value")
        self.app.recipient_openid_var.set("ou_test_recipient")
        self.app.recipient_name_var.set("测试提醒人")

        cfg = self.app._collect_config()
        self.assertEqual(cfg["reminder_dates"], ["2027-01-02"])
        self.assertEqual(cfg["excluded_dates"], [])
        self.assertEqual(cfg["reminder_weekdays"], [1, 5])
        self.assertEqual(cfg["lead_seconds"], 120)
        self.assertEqual(cfg["overdue_seconds"], 180)
        self.assertEqual(cfg["repeat_every_minutes"], 7)
        self.assertEqual(cfg["catchup_grace_seconds"], 900)
        self.assertEqual(cfg["max_overdue_minutes"], 120)
        self.assertEqual(cfg["tick_seconds"], 12)
        self.assertEqual(cfg["schedule_refresh_seconds"], 2700)
        self.assertEqual(cfg["retry_backoff_seconds"], 25)
        self.assertFalse(cfg["monitor_check_out"])
        self.assertFalse(cfg["stop_last_event_at_day_end"])
        self.assertEqual(cfg["send_app_id"], "cli_test_sender")
        self.assertEqual(cfg["send_app_secret"], "test-secret-value")
        self.assertEqual(cfg["receive_open_id"], "ou_test_recipient")
        self.assertEqual(cfg["receive_name"], "测试提醒人")

        self.assertTrue(self.app._save_settings(show_message=False, restart=False))
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        for key in (
            "reminder_dates", "excluded_dates", "reminder_weekdays", "lead_seconds", "overdue_seconds",
            "repeat_every_minutes", "max_overdue_minutes", "catchup_grace_seconds", "tick_seconds",
            "schedule_refresh_seconds", "retry_backoff_seconds", "monitor_check_out",
            "stop_last_event_at_day_end", "send_app_id", "send_app_secret",
            "receive_open_id", "receive_name",
        ):
            self.assertEqual(saved[key], cfg[key], key)
        # 其他配置项保留
        self.assertEqual(saved["employee_id"], "e593ebee")
        self.assertEqual(saved["timezone"], "Asia/Shanghai")

    def test_day_allowed_intersection_in_gui(self):
        self.app._set_date_state("2027-01-01", "on")  # 周五
        self.app.weekday_vars[1].set(True)
        self.app.weekday_vars[5].set(True)
        self.assertTrue(self.app._save_settings(show_message=False, restart=False))
        self.assertTrue(self.app._gui_day_allowed(20270101))   # 指定日期 + 周五
        self.assertFalse(self.app._gui_day_allowed(20270102))  # 未指定日期

    def test_date_off_state_saved_and_blocks_reminder(self):
        self.app._set_date_state("2027-01-01", "on")  # 开启（淡绿）
        self.app._set_date_state("2027-01-03", "on")  # 开启（淡绿）
        self.app._set_date_state("2027-01-02", "off")  # 右键设为不提醒（淡红）
        self.assertEqual(self.app.selected_dates, {"2027-01-01", "2027-01-03"})
        self.assertEqual(self.app.excluded_dates, {"2027-01-02"})

        cfg = self.app._collect_config()
        self.assertEqual(cfg["reminder_dates"], ["2027-01-01", "2027-01-03"])
        self.assertEqual(cfg["excluded_dates"], ["2027-01-02"])
        self.assertTrue(self.app._save_settings(show_message=False, restart=False))
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["excluded_dates"], ["2027-01-02"])

        self.assertTrue(self.app._gui_day_allowed(20270101))
        self.assertFalse(self.app._gui_day_allowed(20270102))  # 淡红日期不提醒
        self.assertTrue(self.app._gui_day_allowed(20270103))
        self.assertFalse(self.app._gui_day_allowed(20270104))  # 未开启的日期不提醒

    def test_left_click_does_nothing_and_right_click_states_auto_save(self):
        self.app.cal_year, self.app.cal_month = 2027, 1
        self.app._refresh_date_widgets()
        self.app._set_date_state("2027-01-02", "off")
        self.assertIn("2027-01-02", self.app.excluded_dates)
        # 不需要点“保存设置”，右键设为不提醒后已写入配置文件
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["excluded_dates"], ["2027-01-02"])
        self.assertEqual(saved["reminder_dates"], [])

        # 左键点击日历格子（invoke 按钮）不执行任何操作
        buttons = {
            w.cget("text"): w
            for w in self.app.cal_frame.winfo_children()
            if isinstance(w, tk.Button)
        }
        self.assertEqual(buttons["2"].cget("command"), "")
        buttons["2"].invoke()
        self.assertIn("2027-01-02", self.app.excluded_dates)
        self.assertNotIn("2027-01-02", self.app.selected_dates)

        # 右键菜单“开启提醒”后自动保存
        self.app._set_date_state("2027-01-02", "on")
        self.assertIn("2027-01-02", self.app.selected_dates)
        self.assertNotIn("2027-01-02", self.app.excluded_dates)
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["reminder_dates"], ["2027-01-02"])
        self.assertEqual(saved["excluded_dates"], [])

        self.app._set_date_state("2027-01-02", "default")
        self.assertNotIn("2027-01-02", self.app.selected_dates)
        self.assertNotIn("2027-01-02", self.app.excluded_dates)
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["reminder_dates"], [])
        self.assertEqual(saved["excluded_dates"], [])

        # 手动输入日期也视为开启提醒，并清除该日的不提醒标记
        self.app._set_date_state("2027-01-05", "off")
        self.app.date_entry_var.set("2027-01-05")
        self.app._add_date_from_entry()
        self.assertIn("2027-01-05", self.app.selected_dates)
        self.assertNotIn("2027-01-05", self.app.excluded_dates)
        # 清空全部标记
        self.app._clear_dates()
        self.assertEqual(self.app.selected_dates, set())
        self.assertEqual(self.app.excluded_dates, set())
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["reminder_dates"], [])
        self.assertEqual(saved["excluded_dates"], [])

    def test_calendar_renders_green_and_red_cells(self):
        self.app.cal_year, self.app.cal_month = 2027, 1
        self.app._set_date_state("2027-01-01", "on")
        self.app._set_date_state("2027-01-02", "off")
        buttons = {
            w.cget("text"): w
            for w in self.app.cal_frame.winfo_children()
            if isinstance(w, tk.Button)
        }
        self.assertEqual(buttons["1"].cget("bg").lower(), gui.DATE_ON_BG.lower())
        self.assertEqual(buttons["2"].cget("bg").lower(), gui.DATE_OFF_BG.lower())
        self.assertEqual(buttons["3"].cget("bg").lower(), gui.CARD_BG.lower())
        self.assertTrue(buttons["1"].bind("<Button-3>"))  # 已绑定右键菜单
        self.assertTrue(buttons["2"].bind("<Button-3>"))

    def test_auto_saved_date_settings_reload_in_new_app_instance(self):
        self.app._set_date_state("2027-01-02", "on")
        self.app._set_date_state("2027-01-03", "off")
        self.app.weekday_vars[1].set(True)
        self.app._on_weekday_changed()
        self.root.destroy()

        root2 = tk.Tk()
        root2.withdraw()
        app2 = gui.AttendanceReminderApp(root2)
        root2.update_idletasks()
        try:
            self.assertEqual(app2.selected_dates, {"2027-01-02"})
            self.assertEqual(app2.excluded_dates, {"2027-01-03"})
            self.assertEqual(
                [iso for iso, var in app2.weekday_vars.items() if var.get()], [1]
            )
        finally:
            root2.destroy()

    def _calendar_colors(self):
        return {
            w.cget("text"): w.cget("bg").lower()
            for w in self.app.cal_frame.winfo_children()
            if isinstance(w, tk.Button)
        }

    def test_weekday_checks_refresh_calendar_colors_immediately(self):
        self.app.cal_year, self.app.cal_month = 2027, 1
        self.app._refresh_date_widgets()
        self.assertEqual(self._calendar_colors()["1"], gui.CARD_BG.lower())

        # 勾选“周五”：1 号（周五）立即变淡绿，其他日期保持默认
        self.app.weekday_vars[5].set(True)
        self.app._on_weekday_changed()
        colors = self._calendar_colors()
        self.assertEqual(colors["1"], gui.DATE_ON_BG.lower())
        self.assertEqual(colors["2"], gui.CARD_BG.lower())   # 周六
        self.assertEqual(colors["4"], gui.CARD_BG.lower())   # 周一
        self.assertIn("仅 周五", self.app.dates_preview_var.get())

        # 再勾选“周一”：4 号（周一）也立即变淡绿
        self.app.weekday_vars[1].set(True)
        self.app._on_weekday_changed()
        colors = self._calendar_colors()
        self.assertEqual(colors["4"], gui.DATE_ON_BG.lower())
        self.assertEqual(colors["2"], gui.CARD_BG.lower())
        # 星期勾选也会自动保存
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["reminder_weekdays"], [1, 5])

        # 不提醒日期优先级最高：周五被右键设为不提醒后变淡红
        self.app._set_date_state("2027-01-01", "off")
        colors = self._calendar_colors()
        self.assertEqual(colors["1"], gui.DATE_OFF_BG.lower())

        # 左键点击明确开启一个周六日期：覆盖星期勾选，立即显示淡绿（无需勾选周六）
        self.app._set_date_state("2027-01-02", "on")
        colors = self._calendar_colors()
        self.assertEqual(colors["2"], gui.DATE_ON_BG.lower())
        self.assertTrue(self.app._effective_date_enabled("2027-01-02"))
        self.assertIn("2027-01-02", self.app.selected_dates)
        self.assertFalse(self.app.weekday_vars[6].get())

        # 快捷键“选择周一至周五”也要实时刷新日历
        self.app._set_date_state("2027-01-02", "default")
        self.app._set_date_state("2027-01-01", "default")
        self.app._select_workdays()
        colors = self._calendar_colors()
        self.assertEqual(colors["1"], gui.DATE_ON_BG.lower())  # 周五
        self.assertEqual(colors["4"], gui.DATE_ON_BG.lower())  # 周一
        self.assertEqual(colors["2"], gui.CARD_BG.lower())     # 周六

        # 清空星期后，仅保留明确开启的日期（这里没有）
        self.app._clear_weekdays()
        colors = self._calendar_colors()
        self.assertEqual(colors["1"], gui.CARD_BG.lower())
        self.assertEqual(colors["4"], gui.CARD_BG.lower())
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["reminder_weekdays"], [])

    def test_invalid_inputs_raise(self):
        self.app.lead_var.set("-1")
        with self.assertRaises(ValueError):
            self.app._collect_config()
        self.app.lead_var.set("abc")
        with self.assertRaises(ValueError):
            self.app._collect_config()
        self.app.lead_var.set("1")
        self.app.repeat_var.set("0")
        with self.assertRaises(ValueError):
            self.app._collect_config()
        self.app.repeat_var.set("5")
        self.app.max_overdue_var.set("-1")
        with self.assertRaises(ValueError):
            self.app._collect_config()
        self.app.max_overdue_var.set("180")
        self.app.recipient_openid_var.set("")
        with self.assertRaises(ValueError):
            self.app._collect_config()

    def test_invalid_save_shows_error_and_keeps_file(self):
        before = self.cfg_path.read_text(encoding="utf-8")
        self.app.tick_var.set("0")
        with mock.patch.object(gui.messagebox, "showerror") as err:
            ok = self.app._save_settings(show_message=False, restart=False)
        self.assertFalse(ok)
        self.assertTrue(err.called)
        self.assertEqual(self.cfg_path.read_text(encoding="utf-8"), before)

    def test_weekday_quick_buttons(self):
        self.app._select_workdays()
        self.assertEqual(
            [iso for iso, v in self.app.weekday_vars.items() if v.get()], [1, 2, 3, 4, 5]
        )
        self.app._clear_weekdays()
        self.assertEqual([iso for iso, v in self.app.weekday_vars.items() if v.get()], [])

    def test_app_secret_is_masked_and_copy_disabled(self):
        entry = self.app.app_secret_entry
        self.assertTrue(entry.cget("show"))
        self.assertEqual(self.app._block_secret_copy(), "break")
        for sequence in (
            "<<Copy>>", "<Control-c>", "<Control-C>", "<Control-x>", "<Control-X>",
            "<<Cut>>", "<Control-Insert>", "<Shift-Delete>", "<Button-3>",
        ):
            self.assertTrue(entry.bind(sequence), sequence)

        secret = "super-secret-value"
        self.app.app_id_var.set("cli_test_sender")
        self.app.app_secret_var.set(secret)
        self.assertTrue(self.app._save_settings(show_message=False, restart=False))
        self.assertIn("cli_test_sender", self.app.summary_vars["app"].get())
        self.assertIn("App Secret 已配置", self.app.summary_vars["app"].get())
        self.assertNotIn(secret, self.app.summary_vars["app"].get())
        self.assertNotIn(secret, str(self.app.test_status_var.get()))

    def test_app_id_and_secret_must_be_both_filled_or_both_empty(self):
        self.app.app_id_var.set("cli_only")
        self.app.app_secret_var.set("")
        with self.assertRaises(ValueError):
            self.app._collect_config()
        self.app.app_id_var.set("")
        self.app.app_secret_var.set("secret_only")
        with self.assertRaises(ValueError):
            self.app._collect_config()
        self.app.app_secret_var.set("")
        cfg = self.app._collect_config()
        self.assertEqual(cfg["send_app_id"], "")
        self.assertEqual(cfg["send_app_secret"], "")

    def test_name_search_ui_and_same_app_result_fill(self):
        self.assertTrue(self.app.search_entry.bind("<Return>"))
        self.assertIsNotNone(self.app.search_listbox)
        self.app.app_id_var.set("cli_default_app")
        self.app.app_secret_var.set("secret")
        self.app.search_default_app = "cli_default_app"
        self.app.search_results = [
            {"name": "张三", "user_id": "employee-1", "default_open_id": "ou_default_app"}
        ]
        self.app._use_search_result(0)
        self.assertEqual(self.app.recipient_openid_var.get(), "ou_default_app")
        self.assertIn("张三", self.app.recipient_status_var.get())
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["receive_open_id"], "ou_default_app")
        self.assertEqual(saved["receive_name"], "张三")

    def test_name_search_legacy_mode_uses_default_open_id(self):
        self.app.app_id_var.set("")
        self.app.app_secret_var.set("")
        self.app.search_results = [
            {"name": "李四", "user_id": "employee-2", "default_open_id": "ou_legacy"}
        ]
        self.app._use_search_result(0)
        self.assertEqual(self.app.recipient_openid_var.get(), "ou_legacy")
        self.assertIn("lark-cli profile", self.app.search_status_var.get())

    def test_app_and_recipient_autosave_and_reload(self):
        self.assertTrue(self.app.app_id_entry.bind("<FocusOut>"))
        self.assertTrue(self.app.app_secret_entry.bind("<FocusOut>"))
        self.assertTrue(self.app.recipient_entry.bind("<FocusOut>"))
        self.app.app_id_var.set("cli_auto_app")
        self.app.app_secret_var.set("auto-secret")
        self.app._updating_recipient = True
        self.app.recipient_name_var.set("李四")
        self.app.recipient_openid_var.set("ou_auto_user")
        self.app._updating_recipient = False
        self.assertTrue(self.app._persist_app_settings(restart=False))
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["send_app_id"], "cli_auto_app")
        self.assertEqual(saved["send_app_secret"], "auto-secret")
        self.assertEqual(saved["receive_open_id"], "ou_auto_user")
        self.assertEqual(saved["receive_name"], "李四")
        self.assertIn("已自动保存", self.app.app_save_var.get())

        # 手动修改 open_id 会清掉旧姓名
        self.app.recipient_openid_var.set("ou_auto_user_2")
        self.assertEqual(self.app.recipient_name_var.get(), "")
        self.app._persist_app_settings(restart=False)
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["receive_open_id"], "ou_auto_user_2")
        self.assertEqual(saved["receive_name"], "")

        # 重新创建界面实例，配置能恢复
        self.root.destroy()
        root2 = tk.Tk()
        root2.withdraw()
        app2 = gui.AttendanceReminderApp(root2)
        root2.update_idletasks()
        try:
            self.assertEqual(app2.app_id_var.get(), "cli_auto_app")
            self.assertEqual(app2.app_secret_var.get(), "auto-secret")
            self.assertEqual(app2.recipient_openid_var.get(), "ou_auto_user_2")
            self.assertEqual(app2.recipient_name_var.get(), "")
        finally:
            root2.destroy()

    def test_contact_permission_error_message_is_actionable(self):
        err = (
            "HTTP 400: 99991672 Access denied. One of the following scopes is required: "
            "[contact:contact.base:readonly, contact:contact.access_as_app, contact:contact.readonly, contact:contact.readonly_as_app]."
            "应用尚未开通所需的应用身份权限：https://open.feishu.cn/app/cli_test/auth?q=contact&token_type=tenant"
        )
        msg = self.app._contact_permission_message(err)
        self.assertIsNotNone(msg)
        self.assertIn("contact:contact.base:readonly", msg)
        self.assertIn("https://open.feishu.cn/app/cli_test/auth?q=contact&token_type=tenant", msg)
        self.assertIn("发送测试卡片", msg)
        self.assertIsNone(self.app._contact_permission_message("HTTP 500: internal error"))

    def test_cross_app_and_employee_scope_error_messages(self):
        cross = self.app._contact_permission_message("HTTP 400: 99992361 open_id cross app")
        self.assertIn("不属于当前发送应用", cross)
        self.assertIn("按姓名查找", cross)
        self.app.app_id_var.set("cli_test_app")
        emp = self.app._contact_permission_message(
            "HTTP 400: 99991672 Access denied. One of the following scopes is required: "
            "[contact:user.employee_id:readonly]"
        )
        self.assertIn("contact:user.employee_id:readonly", emp)
        self.assertNotIn("contact:contact.base:readonly", emp)
        self.assertIn("https://open.feishu.cn/app/cli_test_app/auth?q=contact:user.employee_id:readonly", emp)


class SingleInstanceGuardTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows named mutex")
    def test_second_acquire_rejected(self):
        name = "Local\\DshReminderGuiTest_" + uuid.uuid4().hex
        first = gui.SingleInstanceGuard(mutex_name=name, port=0)
        second = gui.SingleInstanceGuard(mutex_name=name, port=0)
        try:
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
        finally:
            first.release()
            second.release()
        # 释放后可以再次获取
        third = gui.SingleInstanceGuard(mutex_name=name, port=0)
        try:
            self.assertTrue(third.acquire())
        finally:
            third.release()

    @unittest.skipUnless(os.name == "nt", "Windows named mutex")
    def test_notify_existing_shows_window(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        name = "Local\\DshReminderGuiSignalTest_" + uuid.uuid4().hex
        guard = gui.SingleInstanceGuard(mutex_name=name, port=port)
        shown = threading.Event()
        try:
            self.assertTrue(guard.acquire())
            self.assertTrue(guard.start_signal_server(shown.set))
            self.assertTrue(guard.notify_existing())
            self.assertTrue(shown.wait(2.0))
        finally:
            guard.release()


if __name__ == "__main__":
    unittest.main(verbosity=2)
