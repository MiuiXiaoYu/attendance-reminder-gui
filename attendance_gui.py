#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书考勤打卡提醒 - 图形界面。

功能：
  * 概览：服务启停、今日打卡安排、实时日志
  * 提醒日期：指定日期 / 每周重复过滤
  * 时间规则：提前/超时/重复间隔、轮询间隔、监控上下班等
  * 应用与提醒人：选择发送用的 lark-cli profile（应用）、设置/查找提醒人
  * 最小化/关闭窗口时隐藏到系统托盘
"""
from __future__ import annotations

import calendar
import ctypes
import json
import logging
import math
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

import tkinter as tk
from tkinter import messagebox, ttk

from PIL import Image, ImageDraw, ImageTk

try:
    import pystray
except Exception as exc:  # pragma: no cover
    pystray = None
    _PYSTRAY_IMPORT_ERROR = exc
else:
    _PYSTRAY_IMPORT_ERROR = None

from attendance_reminder import (
    BASE_DIR,
    FeishuClient,
    KIND_LABEL,
    RESULT_LABEL,
    day_int_from_epoch,
    day_int_to_date,
    fmt_dt,
    fmt_hm,
    resolve_tz,
)

CONFIG_PATH = BASE_DIR / "config.json"
EXAMPLE_CONFIG_PATH = BASE_DIR / "config.example.json"
LOG_FILE = BASE_DIR / "logs" / "attendance_reminder.log"
CONSOLE_FILE = BASE_DIR / "logs" / "service_console.log"
STATE_FILE = BASE_DIR / "state.json"
SCRIPT_FILE = BASE_DIR / "attendance_reminder.py"

GUI_SINGLE_INSTANCE_MUTEX = "Local\\FeishuAttendanceReminderGui_SingleInstance"
GUI_SINGLE_INSTANCE_PORT = 47821

WEEKDAY_ITEMS = [
    (1, "周一"),
    (2, "周二"),
    (3, "周三"),
    (4, "周四"),
    (5, "周五"),
    (6, "周六"),
    (7, "周日"),
]

PHASE_LABEL = {
    "pending": "等待中",
    "pre_done": "已发绿卡",
    "tracking": "超时提醒中",
    "done": "已打卡/无需",
    "stopped": "已停止",
    "skipped": "已跳过",
}

PRIMARY = "#1F4E79"
PRIMARY_ACTIVE = "#163A5A"
SECONDARY = "#E8EDF4"
SECONDARY_ACTIVE = "#D6E0EB"
TEXT_DARK = "#1F2937"
TEXT_MUTED = "#6B7280"
GREEN = "#15803D"
RED = "#B91C1C"
DATE_ON_BG = "#D8F3DC"
DATE_ON_FG = "#14532D"
DATE_OFF_BG = "#FADBD8"
DATE_OFF_FG = "#8B1E1E"
DATE_TODAY_BG = "#E8F0FE"
CARD_BG = "#FFFFFF"
CARD_BORDER = "#DCE3EC"


class CliError(RuntimeError):
    pass


def _resolve_cli(cfg: dict) -> str:
    candidate = str(cfg.get("lark_cli") or "lark-cli")
    if os.path.isabs(candidate) and os.path.exists(candidate):
        return candidate
    found = (
        shutil.which(candidate)
        or shutil.which("lark-cli")
        or shutil.which("lark-cli.cmd")
        or shutil.which("lark-cli.CMD")
    )
    if found:
        return found
    for fallback in (
        r"D:\node-v24.11.1-win-x64\lark-cli.cmd",
        str(Path.home() / "AppData/Roaming/npm/lark-cli.cmd"),
    ):
        if os.path.exists(fallback):
            return fallback
    raise CliError("找不到 lark-cli，请确认已安装并在 PATH 中")


def run_cli_json(
    cfg: dict,
    args: list[str],
    profile: Optional[str] = None,
    stdin_data: Optional[str] = None,
    timeout: int = 90,
) -> Any:
    cli = _resolve_cli(cfg)
    env = dict(os.environ)
    env["NO_COLOR"] = "1"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    full = [cli]
    if profile:
        full += ["--profile", str(profile)]
    full += list(args)
    try:
        proc = subprocess.run(
            full,
            input=stdin_data,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
            cwd=str(BASE_DIR),
        )
    except subprocess.TimeoutExpired as exc:
        raise CliError(f"lark-cli 超时（{timeout}s）") from exc
    except OSError as exc:
        raise CliError(f"无法启动 lark-cli: {exc}") from exc
    out = (proc.stdout or "").strip()
    payload: Any = None
    if out:
        try:
            payload = json.loads(out)
        except json.JSONDecodeError:
            payload = None
    if isinstance(payload, dict) and payload.get("ok") is False:
        err = payload.get("error")
        if isinstance(err, dict):
            raise CliError(f"{err.get('code', '')} {err.get('message', '')}".strip())
        raise CliError(str(err or "lark-cli 调用失败"))
    if payload is None:
        detail = (proc.stderr or "").strip()[:500] or out[:500] or f"exit={proc.returncode}"
        raise CliError(detail)
    return payload


def num_to_text(value: Any) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    if v.is_integer():
        return str(int(v))
    return f"{v:g}"


class ReminderProcess:
    """在子进程里运行 attendance_reminder.py。"""

    def __init__(self, config_path: Path):
        self.config_path = config_path
        self.proc: Optional[subprocess.Popen] = None
        self._console = None

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> None:
        if self.is_running():
            return
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        self._console = open(CONSOLE_FILE, "a", encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if getattr(sys, "frozen", False):
            # 打包后的 exe 以 --service 模式启动自身作为后台提醒服务
            command = [sys.executable, "--service", "--config", str(self.config_path)]
        else:
            command = [sys.executable, str(SCRIPT_FILE), "--config", str(self.config_path)]
        self.proc = subprocess.Popen(
            command,
            cwd=str(BASE_DIR),
            stdin=subprocess.DEVNULL,
            stdout=self._console,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=flags,
        )

    def stop(self) -> None:
        proc = self.proc
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        self.proc = None
        if self._console is not None:
            try:
                self._console.close()
            except Exception:  # noqa: BLE001
                pass
            self._console = None


class SingleInstanceGuard:
    """Windows 命名互斥体单实例检测 + 本地回环信号（第二次启动时唤起已有窗口）。

    第一个实例持有命名互斥体并在 127.0.0.1 的固定端口监听 "SHOW" 信号；
    后续启动的实例获取互斥体失败后会尝试通知第一个实例把窗口显示出来，然后自行退出。
    """

    ERROR_ALREADY_EXISTS = 183

    def __init__(
        self,
        mutex_name: str = GUI_SINGLE_INSTANCE_MUTEX,
        port: int = GUI_SINGLE_INSTANCE_PORT,
    ):
        self.mutex_name = mutex_name
        self.port = int(port)
        self._kernel32 = None
        self._handle = None
        self._server: Optional[socket.socket] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def acquire(self) -> bool:
        """返回 True=获得实例所有权；False=已有实例在运行。"""
        if os.name != "nt":
            return True
        try:
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
            k.CreateMutexW.restype = ctypes.c_void_p
            k.CloseHandle.argtypes = [ctypes.c_void_p]
            k.CloseHandle.restype = ctypes.c_bool
            handle = k.CreateMutexW(None, False, self.mutex_name)
            err = ctypes.get_last_error()
        except Exception:  # noqa: BLE001
            # 无法调用系统 API 时不阻断启动
            return True
        if not handle:
            return True
        if err == self.ERROR_ALREADY_EXISTS:
            try:
                k.CloseHandle(handle)
            except Exception:  # noqa: BLE001
                pass
            return False
        self._kernel32 = k
        self._handle = handle
        return True

    def start_signal_server(self, on_show: Callable[[], None]) -> bool:
        """在当前实例中启动“显示窗口”信号监听。"""
        if self._server is not None:
            return True
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.bind(("127.0.0.1", self.port))
            srv.listen(5)
            srv.settimeout(0.4)
        except OSError:
            try:
                if "srv" in locals():
                    srv.close()
            except Exception:  # noqa: BLE001
                pass
            return False
        self._server = srv
        self._stop_event.clear()

        def serve() -> None:
            while not self._stop_event.is_set():
                try:
                    conn, _addr = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    conn.settimeout(1.0)
                    data = conn.recv(64)
                    if b"SHOW" in data.upper():
                        on_show()
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass

        self._thread = threading.Thread(target=serve, daemon=True)
        self._thread.start()
        return True

    def notify_existing(self) -> bool:
        """通知已在运行的实例显示主窗口。"""
        if os.name != "nt":
            return False
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=1.0) as sock:
                sock.sendall(b"SHOW\n")
            return True
        except OSError:
            return False

    def stop(self) -> None:
        self._stop_event.set()
        if self._server is not None:
            try:
                self._server.close()
            except Exception:  # noqa: BLE001
                pass
            self._server = None

    def release(self) -> None:
        self.stop()
        if self._handle is not None and self._kernel32 is not None:
            try:
                self._kernel32.CloseHandle(self._handle)
            except Exception:  # noqa: BLE001
                pass
        self._handle = None
        self._kernel32 = None


class AttendanceReminderApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg_path = CONFIG_PATH
        self.cfg = self._read_config()
        self.tz = resolve_tz(str(self.cfg.get("timezone", "Asia/Shanghai")))
        self.service = ReminderProcess(self.cfg_path)

        self._ui_queue: "queue.Queue[tuple[Callable[..., Any], tuple]]" = queue.Queue()
        self._closing = False
        self._hidden = False
        self._tray_notified = False
        self._tray_icon = None
        self._window_icon = None
        self._last_table_rows: list[tuple] = []
        self._last_log_text = ""
        self._last_log_fetch = 0.0
        self.tray_error: Optional[str] = None

        self.today = date.today()
        self.cal_year = self.today.year
        self.cal_month = self.today.month
        self.selected_dates = self._clean_dates(self.cfg.get("reminder_dates") or [])
        self.excluded_dates = self._clean_dates(self.cfg.get("excluded_dates") or [])
        # 同一天同时存在两种标记时，以“不提醒”为准
        self.selected_dates -= self.excluded_dates
        self.search_results: list[dict] = []
        self.search_default_app = ""
        self._updating_recipient = False
        self._fetching_employee_id = False
        self._service_state_restore_pending = bool(
            self.cfg.get("remember_service_state", True)
            and self.cfg.get("service_last_running", False)
        )

        self._setup_style()
        self._build_header()
        self._build_notebook()
        self._build_bottom_bar()
        self._bind_events()
        self._start_tray()
        self._update_summary()
        self._refresh_date_widgets()
        self.refresh_ui()
        self.root.after(80, self._drain_ui_queue)
        self._maybe_auto_fetch_employee_id()
        if self._service_state_restore_pending:
            self.root.after(1200, self._restore_service_state_if_needed)

    def _maybe_auto_fetch_employee_id(self) -> None:
        """首次运行时配置模板没有 employee_id，后台尝试用当前 lark-cli 登录用户自动补全。"""
        if self.employee_id_var.get().strip():
            return
        self.root.after(800, lambda: self._on_fetch_employee_id(quiet=True))

    # ------------------------------------------------------------------ #
    # 配置读取与基础
    # ------------------------------------------------------------------ #
    def _read_config(self) -> dict:
        try:
            with open(self.cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("配置读取失败", f"无法读取 {self.cfg_path}:\n{exc}")
            data = {}
        data.setdefault("employee_id", "")
        data.setdefault("receive_open_id", "")
        data.setdefault("receive_name", "")
        data.setdefault("send_profile", "")
        data.setdefault("send_app_id", "")
        data.setdefault("send_app_secret", "")
        data.setdefault("attendance_profile", "")
        data.setdefault("reminder_dates", [])
        data.setdefault("excluded_dates", [])
        data.setdefault("reminder_weekdays", [])
        data.setdefault("remember_service_state", True)
        data.setdefault("service_last_running", False)
        return data

    @staticmethod
    def _clean_dates(values: Any) -> set[str]:
        result: set[str] = set()
        for value in values or []:
            try:
                d = datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
                result.add(d.strftime("%Y-%m-%d"))
            except ValueError:
                continue
        return result

    def _setup_style(self) -> None:
        self.root.title("飞书考勤打卡提醒")
        win_w, win_h = 1080, 780
        try:
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            px = max(0, (sw - win_w) // 2)
            py = max(0, (sh - win_h) // 2)
            self.root.geometry(f"{win_w}x{win_h}+{px}+{py}")
        except Exception:  # noqa: BLE001
            self.root.geometry(f"{win_w}x{win_h}")
        self.root.minsize(1000, 700)
        try:
            self.root.configure(bg="#F3F5F8")
        except Exception:  # noqa: BLE001
            pass
        font = ("Microsoft YaHei UI", 10)
        self.font = font
        style = ttk.Style(self.root)
        try:
            style.theme_use("vista")
        except Exception:  # noqa: BLE001
            pass
        style.configure(".", font=font)
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 18, "bold"), foreground="#17324D")
        style.configure("Sub.TLabel", font=("Microsoft YaHei UI", 9), foreground=TEXT_MUTED)
        style.configure("Section.TLabelframe.Label", font=("Microsoft YaHei UI", 10, "bold"), foreground="#17324D")
        style.configure("TCheckbutton", font=font)
        style.configure("TRadiobutton", font=font)
        style.configure("Treeview", rowheight=27, font=("Microsoft YaHei UI", 9))
        style.configure("Treeview.Heading", font=("Microsoft YaHei UI", 9, "bold"))
        self.root.option_add("*Font", font)

    # ------------------------------------------------------------------ #
    # 顶栏
    # ------------------------------------------------------------------ #
    def _build_header(self) -> None:
        header = ttk.Frame(self.root, padding=(22, 16, 22, 6))
        header.pack(fill="x")
        left = ttk.Frame(header)
        left.pack(side="left", fill="x", expand=True)
        ttk.Label(left, text="飞书考勤打卡提醒", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            left,
            text="自动读取飞书考勤打卡时间 · 打卡前绿色提醒 · 未打卡红色提醒 · 最小化后驻留系统托盘",
            style="Sub.TLabel",
        ).pack(anchor="w", pady=(4, 0))

    # ------------------------------------------------------------------ #
    # 主体：Notebook
    # ------------------------------------------------------------------ #
    def _build_notebook(self) -> None:
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=22, pady=(8, 4))
        self.tab_overview = ttk.Frame(self.notebook, padding=16)
        self.tab_dates = ttk.Frame(self.notebook, padding=16)
        self.tab_time = ttk.Frame(self.notebook, padding=16)
        self.tab_app = ttk.Frame(self.notebook, padding=16)
        self.notebook.add(self.tab_overview, text="  概览  ")
        self.notebook.add(self.tab_dates, text="  提醒日期  ")
        self.notebook.add(self.tab_time, text="  时间规则  ")
        self.notebook.add(self.tab_app, text="  应用与提醒人  ")
        self._build_overview_tab()
        self._build_dates_tab()
        self._build_time_tab()
        self._build_app_tab()

    # -------------------------- 概览 ---------------------------------- #
    def _build_overview_tab(self) -> None:
        tab = self.tab_overview
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)
        tab.rowconfigure(3, weight=1)

        # 状态卡片
        card = tk.Frame(tab, bg=CARD_BG, highlightbackground=CARD_BORDER, highlightthickness=1)
        card.grid(row=0, column=0, sticky="ew")
        card.columnconfigure(1, weight=1)
        self.status_label = tk.Label(
            card, text="○ 已停止", font=("Microsoft YaHei UI", 16, "bold"),
            bg=CARD_BG, fg=TEXT_MUTED,
        )
        self.status_label.grid(row=0, column=0, sticky="w", padx=(18, 8), pady=(14, 2))
        self.next_label = tk.Label(
            card, text="下一次提醒：—", font=("Microsoft YaHei UI", 10),
            bg=CARD_BG, fg=TEXT_DARK,
        )
        self.next_label.grid(row=1, column=0, columnspan=2, sticky="w", padx=18, pady=(0, 14))
        btn_frame = tk.Frame(card, bg=CARD_BG)
        btn_frame.grid(row=0, column=1, rowspan=2, sticky="e", padx=16, pady=12)
        self.start_btn = self._button(btn_frame, "▶  启动提醒", self._handle_start, primary=True)
        self.start_btn.pack(side="left", padx=(0, 8))
        self.stop_btn = self._button(btn_frame, "■  停止提醒", self._handle_stop, primary=False)
        self.stop_btn.pack(side="left")

        # 当前生效设置摘要
        summary = ttk.LabelFrame(tab, text="当前生效设置（已保存）", padding=(14, 8))
        summary.grid(row=1, column=0, sticky="ew", pady=(12, 10))
        summary.columnconfigure(1, weight=1)
        self.summary_vars = {
            "app": tk.StringVar(value="—"),
            "recipient": tk.StringVar(value="—"),
            "dates": tk.StringVar(value="—"),
            "time": tk.StringVar(value="—"),
        }
        labels = [("发送应用", "app"), ("提醒人", "recipient"), ("提醒日期", "dates"), ("时间规则", "time")]
        for idx, (text, key) in enumerate(labels):
            ttk.Label(summary, text=text + "：", foreground=TEXT_MUTED).grid(
                row=idx, column=0, sticky="nw", pady=2
            )
            ttk.Label(summary, textvariable=self.summary_vars[key], wraplength=840, justify="left").grid(
                row=idx, column=1, sticky="w", pady=2
            )

        # 今日打卡安排
        sched = ttk.LabelFrame(tab, text="今日打卡安排", padding=(10, 8))
        sched.grid(row=2, column=0, sticky="nsew", pady=(0, 10))
        sched.columnconfigure(0, weight=1)
        sched.rowconfigure(0, weight=1)
        columns = ("time", "kind", "phase", "result", "cards", "next")
        headings = {
            "time": "打卡时间", "kind": "类型", "phase": "当前状态",
            "result": "考勤结果", "cards": "已发卡片", "next": "下次动作",
        }
        widths = {"time": 90, "kind": 80, "phase": 110, "result": 130, "cards": 110, "next": 110}
        self.tree = ttk.Treeview(sched, columns=columns, show="headings", height=5)
        for col in columns:
            self.tree.heading(col, text=headings[col])
            self.tree.column(col, width=widths[col], anchor="center", stretch=True)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(sched, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        sb.grid(row=0, column=1, sticky="ns")

        # 运行日志
        logs = ttk.LabelFrame(tab, text="运行日志（最近 150 行）", padding=(10, 8))
        logs.grid(row=3, column=0, sticky="nsew")
        logs.columnconfigure(0, weight=1)
        logs.rowconfigure(0, weight=1)
        self.log_text = tk.Text(
            logs, height=9, wrap="word", state="disabled", font=("Consolas", 9),
            bg="#0F172A", fg="#D7E3F4", insertbackground="#FFFFFF", relief="flat",
            padx=10, pady=8, selectbackground="#334155",
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_sb = ttk.Scrollbar(logs, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_sb.set)
        log_sb.grid(row=0, column=1, sticky="ns")

    # -------------------------- 提醒日期 ------------------------------ #
    def _build_dates_tab(self) -> None:
        tab = self.tab_dates
        tab.columnconfigure(0, weight=1)
        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(0, weight=1)

        left = ttk.LabelFrame(tab, text="按日期指定（可选）", padding=12)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        left.columnconfigure(0, weight=1)
        ttk.Label(
            left,
            text=(
                "左键点击日历不执行操作；右键点击日期可开启提醒（淡绿色底色）、\n"
                "设为不进行提醒（淡红色底色）或恢复默认。\n"
                "勾选的星期与右键开启的日期都会提醒（两者取并集）；\n"
                "淡红色日期始终不提醒（优先于其他规则）；都不选时默认所有考勤日。"
            ),
            wraplength=470, justify="left", foreground=TEXT_MUTED,
        ).grid(row=0, column=0, sticky="w", pady=(0, 8))

        cal_nav = ttk.Frame(left)
        cal_nav.grid(row=1, column=0, sticky="ew")
        cal_nav.columnconfigure(1, weight=1)
        self._button(cal_nav, "‹", self._prev_month, primary=False, padx=10, pady=2).grid(row=0, column=0)
        self.cal_header_var = tk.StringVar()
        ttk.Label(
            cal_nav, textvariable=self.cal_header_var, anchor="center",
            font=("Microsoft YaHei UI", 11, "bold"),
        ).grid(row=0, column=1, sticky="ew")
        self._button(cal_nav, "›", self._next_month, primary=False, padx=10, pady=2).grid(row=0, column=2)

        cal_panel = tk.Frame(left, bg=CARD_BG, highlightbackground=CARD_BORDER, highlightthickness=1)
        cal_panel.grid(row=2, column=0, sticky="ew", pady=(6, 8))
        for col in range(7):
            cal_panel.columnconfigure(col, weight=1)
        self.cal_frame = tk.Frame(cal_panel, bg=CARD_BG)
        self.cal_frame.grid(row=0, column=0, sticky="ew", padx=6, pady=6)
        legend = tk.Frame(cal_panel, bg=CARD_BG)
        legend.grid(row=1, column=0, sticky="w", padx=10, pady=(0, 8))
        for text, bg, fg in (
            ("开启提醒", DATE_ON_BG, DATE_ON_FG),
            ("不进行提醒", DATE_OFF_BG, DATE_OFF_FG),
            ("今天", DATE_TODAY_BG, PRIMARY),
        ):
            tk.Label(
                legend, text=text, bg=bg, fg=fg, padx=7, pady=2,
                font=("Microsoft YaHei UI", 8),
            ).pack(side="left", padx=(0, 8))

        entry_row = ttk.Frame(left)
        entry_row.grid(row=3, column=0, sticky="ew", pady=(2, 6))
        ttk.Label(entry_row, text="手动添加：").pack(side="left")
        self.date_entry_var = tk.StringVar()
        ttk.Entry(entry_row, textvariable=self.date_entry_var, width=14).pack(side="left")
        ttk.Label(entry_row, text=" YYYY-MM-DD", foreground=TEXT_MUTED).pack(side="left")
        self._button(entry_row, "添加", self._add_date_from_entry, primary=False, padx=10, pady=2).pack(
            side="left", padx=(8, 0)
        )

        list_row = ttk.Frame(left)
        list_row.grid(row=4, column=0, sticky="nsew")
        list_row.columnconfigure(0, weight=1)
        self.dates_listbox = tk.Listbox(
            list_row, height=6, exportselection=False, activestyle="none",
            font=("Consolas", 10), relief="flat", highlightbackground=CARD_BORDER,
            highlightcolor=PRIMARY, highlightthickness=1,
        )
        self.dates_listbox.grid(row=0, column=0, sticky="nsew")
        list_sb = ttk.Scrollbar(list_row, orient="vertical", command=self.dates_listbox.yview)
        self.dates_listbox.configure(yscrollcommand=list_sb.set)
        list_sb.grid(row=0, column=1, sticky="ns")
        list_btns = ttk.Frame(list_row)
        list_btns.grid(row=0, column=2, sticky="n", padx=(8, 0))
        self._button(list_btns, "移除所选", self._remove_selected_date, primary=False, padx=8, pady=3).pack(
            fill="x", pady=(0, 6)
        )
        self._button(list_btns, "清空全部标记", self._clear_dates, primary=False, padx=8, pady=3).pack(fill="x")

        right = ttk.LabelFrame(tab, text="按星期重复（可选）", padding=12)
        right.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        ttk.Label(
            right,
            text=(
                "不勾选任何星期 = 不额外按星期限制；勾选后对应星期的日期会提醒，\n"
                "左侧日历中对应日期会实时显示淡绿色底色。\n"
                "右键菜单“开启提醒”会单独开启该日，优先于星期勾选（不受其限制）。"
            ),
            wraplength=430, justify="left", foreground=TEXT_MUTED,
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))
        self.weekday_vars: dict[int, tk.BooleanVar] = {}
        configured_weekdays = {int(x) for x in (self.cfg.get("reminder_weekdays") or []) if str(x).isdigit()}
        for idx, (iso, name) in enumerate(WEEKDAY_ITEMS):
            var = tk.BooleanVar(value=iso in configured_weekdays)
            self.weekday_vars[iso] = var
            ttk.Checkbutton(
                right, text=name, variable=var, command=self._on_weekday_changed
            ).grid(
                row=1 + idx // 2, column=idx % 2, sticky="w", padx=(4, 30), pady=6
            )
        quick = ttk.Frame(right)
        quick.grid(row=5, column=0, columnspan=2, sticky="w", pady=(14, 0))
        self._button(quick, "选择周一至周五", self._select_workdays, primary=False, padx=10, pady=3).pack(
            side="left", padx=(0, 8)
        )
        self._button(quick, "清空星期", self._clear_weekdays, primary=False, padx=10, pady=3).pack(side="left")

        self.dates_preview_var = tk.StringVar()
        ttk.Label(
            tab, textvariable=self.dates_preview_var, foreground=PRIMARY,
            font=("Microsoft YaHei UI", 10, "bold"), wraplength=920,
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(14, 0))
        self.dates_save_var = tk.StringVar(value="日期与星期修改后会自动保存")
        ttk.Label(
            tab, textvariable=self.dates_save_var, foreground=GREEN,
            font=("Microsoft YaHei UI", 9),
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))

    # -------------------------- 时间规则 ------------------------------ #
    def _build_time_tab(self) -> None:
        tab = self.tab_time
        tab.columnconfigure(0, weight=1)
        tab.columnconfigure(1, weight=1)

        rules = ttk.LabelFrame(tab, text="默认时间规则", padding=14)
        rules.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        rules.columnconfigure(3, weight=1)

        self.lead_var = tk.StringVar(value=num_to_text(float(self.cfg.get("lead_seconds", 60)) / 60))
        self.overdue_var = tk.StringVar(value=num_to_text(float(self.cfg.get("overdue_seconds", 60)) / 60))
        self.repeat_var = tk.StringVar(value=num_to_text(self.cfg.get("repeat_every_minutes", 5)))
        self.max_overdue_var = tk.StringVar(
            value=num_to_text(self.cfg.get("max_overdue_minutes", 180))
        )
        self.grace_var = tk.StringVar(value=num_to_text(float(self.cfg.get("catchup_grace_seconds", 600)) / 60))

        fields = [
            ("打卡前多少分钟发绿色卡片", self.lead_var, "分钟", "T−N：未打卡发绿卡", 0, 60, 1),
            ("打卡后多少分钟发红色卡片", self.overdue_var, "分钟", "T+N：仍未打卡发红卡", 0, 120, 1),
            ("超时后重复提醒间隔", self.repeat_var, "分钟", "之后每 5、10、15… 分钟", 1, 120, 1),
            ("延迟提醒时间上限", self.max_overdue_var, "分钟", "仅 T+N 内重复；0=不限", 0, 1440, 10),
            ("迟到启动脚本的补查宽限", self.grace_var, "分钟", "超宽限则跳过该点", 0, 720, 1),
        ]
        for row, (label, var, unit, hint, lo, hi, inc) in enumerate(fields):
            ttk.Label(rules, text=label).grid(row=row, column=0, sticky="w", pady=9)
            ttk.Spinbox(rules, textvariable=var, from_=lo, to=hi, increment=inc, width=7).grid(
                row=row, column=1, padx=(10, 4), pady=9
            )
            ttk.Label(rules, text=unit).grid(row=row, column=2, sticky="w", pady=9)
            ttk.Label(rules, text=hint, foreground=TEXT_MUTED, wraplength=190, justify="left").grid(
                row=row, column=3, sticky="w", padx=(14, 0), pady=9
            )

        switches = ttk.LabelFrame(tab, text="监控范围与高级项", padding=14)
        switches.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        switches.columnconfigure(3, weight=1)

        self.monitor_in_var = tk.BooleanVar(value=bool(self.cfg.get("monitor_check_in", True)))
        self.monitor_out_var = tk.BooleanVar(value=bool(self.cfg.get("monitor_check_out", True)))
        self.overnight_var = tk.BooleanVar(value=not bool(self.cfg.get("stop_last_event_at_day_end", True)))
        ttk.Checkbutton(switches, text="监控上班打卡", variable=self.monitor_in_var).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=3
        )
        ttk.Checkbutton(switches, text="监控下班打卡", variable=self.monitor_out_var).grid(
            row=1, column=0, columnspan=3, sticky="w", pady=3
        )
        ttk.Checkbutton(
            switches, text="跨夜持续提醒（最后一个打卡点持续到次日首次打卡）", variable=self.overnight_var
        ).grid(row=2, column=0, columnspan=4, sticky="w", pady=(3, 2))
        ttk.Label(
            switches,
            text=(
                "不勾选时，当天最后一个打卡点未打卡会持续到 24:00 停止。\n"
                "勾选后可跨夜到次日首次打卡，但仍受「延迟提醒时间上限」限制（慎用）。"
            ),
            foreground=TEXT_MUTED, wraplength=400, justify="left",
        ).grid(row=3, column=0, columnspan=4, sticky="w", padx=(28, 0), pady=(0, 10))

        self.tick_var = tk.StringVar(value=num_to_text(self.cfg.get("tick_seconds", 10)))
        self.refresh_var = tk.StringVar(value=num_to_text(float(self.cfg.get("schedule_refresh_seconds", 1800)) / 60))
        self.retry_var = tk.StringVar(value=num_to_text(self.cfg.get("retry_backoff_seconds", 20)))
        extra_fields = [
            ("主循环轮询间隔", self.tick_var, "秒", "触发误差 ≤ 该值", 1, 300, 1),
            ("考勤安排刷新间隔", self.refresh_var, "分钟", "重新拉取飞书排班", 1, 720, 1),
            ("CLI 失败后的重试间隔", self.retry_var, "秒", "失败后稍等重试", 1, 600, 1),
        ]
        for extra_row, (label, var, unit, hint, lo, hi, inc) in enumerate(extra_fields):
            row = 4 + extra_row
            ttk.Label(switches, text=label).grid(row=row, column=0, sticky="w", pady=9)
            ttk.Spinbox(switches, textvariable=var, from_=lo, to=hi, increment=inc, width=7).grid(
                row=row, column=1, padx=(10, 4), pady=9
            )
            ttk.Label(switches, text=unit).grid(row=row, column=2, sticky="w", pady=9)
            ttk.Label(switches, text=hint, foreground=TEXT_MUTED, wraplength=160, justify="left").grid(
                row=row, column=3, sticky="w", padx=(10, 0), pady=9
            )

        info = ttk.LabelFrame(tab, text="规则说明", padding=12)
        info.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        ttk.Label(
            info,
            text=(
                "每个打卡时刻 T：T − 提前分钟数 发绿色卡片（未打卡）；T + 超时分钟数 仍未打卡发红色卡片；\n"
                "之后每「重复提醒间隔」分钟再查一次，仍未打卡继续发红色卡片；直到检测到已打卡（Normal/Late/Early/SystemCheck/NoNeedCheck）\n"
                "到达下一个打卡时刻，或到达「延迟提醒时间上限」（T + 上限分钟数）即停止重复提醒；上限填 0 表示不限制。\n"
                "具体打卡时间来自飞书考勤安排，本页只设置默认提醒规则。"
            ),
            foreground=TEXT_MUTED, justify="left", wraplength=900,
        ).pack(anchor="w")

    # -------------------------- 应用与提醒人 -------------------------- #
    def _build_app_tab(self) -> None:
        tab = self.tab_app
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        app_frame = ttk.LabelFrame(
            tab, text="考勤用户与发送应用（employee_id / App ID / App Secret）", padding=14
        )
        app_frame.grid(row=0, column=0, sticky="ew")
        app_frame.columnconfigure(1, weight=1)

        ttk.Label(app_frame, text="考勤用户 ID（employee_id）：").grid(row=0, column=0, sticky="w")
        self.employee_id_var = tk.StringVar(value=str(self.cfg.get("employee_id") or ""))
        self.employee_id_entry = ttk.Entry(
            app_frame, textvariable=self.employee_id_var, width=64
        )
        self.employee_id_entry.grid(row=0, column=1, sticky="ew", padx=(4, 10))
        self.employee_id_btn = self._button(
            app_frame, "填入当前登录用户", self._on_fetch_employee_id, primary=False, padx=12, pady=3
        )
        self.employee_id_btn.grid(row=0, column=2)
        if self.employee_id_var.get().strip():
            initial_employee_status = "已填入考勤用户 ID；更换登录用户后可点击右侧按钮重新获取"
        else:
            initial_employee_status = (
                "尚未填写：启动后会自动尝试获取当前 lark-cli 登录用户，也可点击右侧按钮获取"
            )
        self.employee_status_var = tk.StringVar(value=initial_employee_status)
        ttk.Label(
            app_frame, textvariable=self.employee_status_var, foreground=TEXT_MUTED
        ).grid(row=1, column=1, columnspan=2, sticky="w", padx=(4, 0), pady=(4, 0))

        ttk.Label(app_frame, text="App ID：").grid(row=2, column=0, sticky="w", pady=(10, 0))
        self.app_id_var = tk.StringVar(value=str(self.cfg.get("send_app_id") or ""))
        self.app_id_entry = ttk.Entry(app_frame, textvariable=self.app_id_var, width=64)
        self.app_id_entry.grid(
            row=2, column=1, sticky="ew", padx=(4, 10), pady=(10, 0)
        )

        ttk.Label(app_frame, text="App Secret：").grid(row=3, column=0, sticky="w", pady=(10, 0))
        self.app_secret_var = tk.StringVar(value=str(self.cfg.get("send_app_secret") or ""))
        self.app_secret_entry = ttk.Entry(
            app_frame, textvariable=self.app_secret_var, width=64, show="•"
        )
        self.app_secret_entry.grid(row=3, column=1, sticky="ew", padx=(4, 10), pady=(10, 0))
        for sequence in (
            "<<Copy>>", "<Control-c>", "<Control-C>", "<Control-x>", "<Control-X>",
            "<<Cut>>", "<Control-Insert>", "<Shift-Delete>", "<Button-3>",
        ):
            self.app_secret_entry.bind(sequence, self._block_secret_copy)
        ttk.Label(
            app_frame,
            text=(
                "填写 App ID 与 App Secret 后，发送消息直接调用飞书开放平台接口（自动换取 tenant_access_token）；\n"
                "两项都留空则兼容使用本机 lark-cli 当前默认 profile。考勤打卡查询始终使用 lark-cli 登录用户身份，不受影响。"
            ),
            foreground=TEXT_MUTED, justify="left", wraplength=900,
        ).grid(row=4, column=0, columnspan=3, sticky="w", pady=(10, 0))

        recipient_frame = ttk.LabelFrame(tab, text="提醒人", padding=14)
        recipient_frame.grid(row=1, column=0, sticky="nsew", pady=(12, 0))
        recipient_frame.columnconfigure(1, weight=1)

        ttk.Label(recipient_frame, text="提醒人 open_id：").grid(row=0, column=0, sticky="w")
        self.recipient_openid_var = tk.StringVar(value=str(self.cfg.get("receive_open_id", "")))
        self.recipient_name_var = tk.StringVar(value=str(self.cfg.get("receive_name") or ""))
        self.recipient_entry = ttk.Entry(recipient_frame, textvariable=self.recipient_openid_var, width=64)
        self.recipient_entry.grid(
            row=0, column=1, sticky="ew", padx=(4, 10)
        )
        self._button(recipient_frame, "验证", self._on_validate_recipient, primary=False, padx=12, pady=3).grid(
            row=0, column=2
        )
        saved_name = self.recipient_name_var.get().strip()
        saved_openid = self.recipient_openid_var.get().strip()
        if saved_openid and saved_name:
            initial_recipient_status = f"已保存提醒人：{saved_name}"
        elif saved_openid:
            initial_recipient_status = "已保存 open_id（未验证）"
        else:
            initial_recipient_status = "未验证（点击“验证”或发送测试卡片确认）"
        self.recipient_status_var = tk.StringVar(value=initial_recipient_status)
        ttk.Label(recipient_frame, textvariable=self.recipient_status_var, foreground=PRIMARY).grid(
            row=1, column=1, columnspan=2, sticky="w", padx=(4, 0), pady=(4, 8)
        )

        ttk.Label(recipient_frame, text="按姓名查找：").grid(row=2, column=0, sticky="w")
        self.search_name_var = tk.StringVar(value="")
        self.search_entry = ttk.Entry(recipient_frame, textvariable=self.search_name_var, width=30)
        self.search_entry.grid(row=2, column=1, sticky="w", padx=(4, 10))
        self.search_entry.bind("<Return>", lambda _event: self._on_search_recipient())
        search_btns = ttk.Frame(recipient_frame)
        search_btns.grid(row=2, column=2, sticky="w")
        self._button(search_btns, "查找并填入", self._on_search_recipient, primary=False, padx=10, pady=3).pack(
            side="left", padx=(0, 6)
        )
        self._button(search_btns, "使用选中", self._on_pick_search_result, primary=False, padx=8, pady=3).pack(
            side="left"
        )
        self.search_listbox = tk.Listbox(
            recipient_frame, height=2, exportselection=False, activestyle="none",
            relief="flat", highlightbackground=CARD_BORDER, highlightthickness=1,
            font=("Microsoft YaHei UI", 9),
        )
        self.search_listbox.grid(row=3, column=1, columnspan=2, sticky="ew", padx=(4, 0), pady=(8, 0))
        self.search_listbox.bind("<Double-Button-1>", self._on_pick_search_result)
        self.search_status_var = tk.StringVar(value="")
        ttk.Label(recipient_frame, textvariable=self.search_status_var, foreground=TEXT_MUTED).grid(
            row=4, column=1, columnspan=2, sticky="w", padx=(4, 0), pady=(4, 0)
        )

        ttk.Label(
            recipient_frame,
            text=(
                "按姓名查找：用本机 lark-cli 登录用户搜索姓名，再转换为当前 App 的 open_id\n"
                "（发送 App 与登录应用相同时直接用搜索结果；不同时需该 App 有通讯录权限）。\n"
                "注意：open_id 是「应用」维度的标识；“验证”需当前 App 有通讯录权限，"
                "若无权限可直接点“发送测试卡片”确认。"
            ),
            foreground="#9A5B00", justify="left", wraplength=930,
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(10, 0))

        actions = ttk.Frame(recipient_frame)
        actions.grid(row=6, column=0, columnspan=3, sticky="w", pady=(14, 0))
        self.test_btn = self._button(actions, "发送测试卡片", self._on_send_test, primary=True)
        self.test_btn.pack(side="left", padx=(0, 10))
        self.test_status_var = tk.StringVar(value="")
        ttk.Label(actions, textvariable=self.test_status_var, foreground=TEXT_MUTED).pack(side="left")

        self.app_save_var = tk.StringVar(value="应用与提醒人信息修改后会自动保存到 config.json")
        ttk.Label(recipient_frame, textvariable=self.app_save_var, foreground=GREEN).grid(
            row=7, column=0, columnspan=3, sticky="w", pady=(10, 0)
        )

        for entry in (
            self.employee_id_entry,
            self.app_id_entry,
            self.app_secret_entry,
            self.recipient_entry,
        ):
            entry.bind("<FocusOut>", lambda _event: self._persist_app_settings(restart=True))
            entry.bind("<Return>", lambda _event: self._persist_app_settings(restart=True))
        self.recipient_openid_var.trace_add("write", self._on_recipient_openid_changed)

    def _build_bottom_bar(self) -> None:
        bar = ttk.Frame(self.root, padding=(22, 6, 22, 14))
        bar.pack(fill="x")
        self.bottom_status_var = tk.StringVar(value="提醒服务：已停止")
        ttk.Label(bar, textvariable=self.bottom_status_var, foreground=TEXT_MUTED).pack(side="left")
        self._button(bar, "保存设置", self._on_save_clicked, primary=True).pack(side="right")
        self._button(bar, "最小化到托盘", self.hide_to_tray, primary=False).pack(side="right", padx=(0, 8))

    # ------------------------------------------------------------------ #
    # 小工具
    # ------------------------------------------------------------------ #
    def _button(
        self,
        parent,
        text: str,
        command: Callable[[], Any],
        primary: bool = True,
        padx: int = 14,
        pady: int = 6,
    ) -> tk.Button:
        bg = PRIMARY if primary else SECONDARY
        fg = "#FFFFFF" if primary else TEXT_DARK
        active_bg = PRIMARY_ACTIVE if primary else SECONDARY_ACTIVE
        return tk.Button(
            parent, text=text, command=command, bg=bg, fg=fg,
            activebackground=active_bg, activeforeground=fg, disabledforeground="#D1D5DB",
            relief="flat", bd=0, highlightthickness=0, cursor="hand2",
            font=("Microsoft YaHei UI", 10, "bold" if primary else "normal"),
            padx=padx, pady=pady,
        )

    def _call_ui(self, func: Callable[..., Any], *args: Any) -> None:
        self._ui_queue.put((func, args))

    @staticmethod
    def _block_secret_copy(_event=None):
        return "break"

    def _contact_permission_message(self, error: str) -> Optional[str]:
        """把飞书通讯录相关错误（缺少权限 / open_id 跨应用）转成可操作的中文提示。"""
        text = str(error)
        if "open_id cross app" in text or "99992361" in text:
            return "\n".join([
                "当前提醒人 open_id 不属于当前发送应用（飞书返回 open_id cross app）。",
                "open_id 是应用维度的：切换发送应用后，原应用下的 open_id 不能继续使用。",
                "",
                "请点击“按姓名查找”→“查找并填入”，获取当前发送应用下的新 open_id。",
                "如果按姓名转换时提示缺少 contact:user.employee_id:readonly，请先为当前应用开通该应用身份权限并发布版本。",
                "如已知当前 App 下正确的 open_id，也可以手动填写后直接发送测试卡片确认。",
            ])
        if "99991672" not in text and "Access denied" not in text:
            return None
        scopes: list[str] = []
        for marker in ("required: [", "应用身份权限：["):
            idx = text.find(marker)
            if idx >= 0:
                start = idx + len(marker)
                end = text.find("]", start)
                if end > start:
                    scopes = [
                        part.strip()
                        for part in text[start:end].split(",")
                        if part.strip()
                    ]
                break
        indexes = [i for i in (text.find("https://"), text.find("http://")) if i >= 0]
        link = ""
        if indexes:
            link = text[min(indexes):].split()[0].rstrip("。")
        if not link and scopes:
            try:
                app_id = self.app_id_var.get().strip()
            except Exception:  # noqa: BLE001
                app_id = ""
            if app_id:
                link = (
                    f"https://open.feishu.cn/app/{app_id}/auth"
                    f"?q={','.join(scopes)}&op_from=openapi&token_type=tenant"
                )
        lines = ["当前发送应用缺少调用该通讯录接口所需的应用身份权限。"]
        if scopes:
            if len(scopes) == 1:
                lines.append(f"需要开通的权限：{scopes[0]}")
            else:
                lines.append("需要开通以下任意一个权限：")
                lines.extend("  - " + scope for scope in scopes)
        else:
            lines.extend([
                "相关权限：contact:contact.base:readonly / contact:contact.access_as_app / "
                "contact:contact.readonly / contact:contact.readonly_as_app / contact:user.employee_id:readonly",
            ])
        if any(s.startswith("contact:user.employee_id") for s in scopes):
            lines.append(
                "说明：按姓名把 user_id 转换为当前 App 的 open_id，需要 contact:user.employee_id:readonly。"
            )
        elif any(s.startswith("contact:contact.") for s in scopes):
            lines.append(
                "说明：“验证提醒人”和跨应用 open_id 转换需要通讯录基础权限（contact:contact.base:readonly 等）。"
            )
        if link:
            lines.extend(["", "权限申请链接：", link])
        lines.extend([
            "",
            "请在飞书开发者后台为当前应用开通相应权限，创建/发布新版本后重新点击“查找并填入”或“验证”。",
            "如果已知该 App 下的 open_id，也可以先手动填写，直接点击“发送测试卡片”确认（发送消息本身不需要通讯录权限）。",
        ])
        return "\n".join(lines)

    def _drain_ui_queue(self) -> None:
        if self._closing:
            return
        while True:
            try:
                func, args = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                func(*args)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        if not self._closing:
            self.root.after(80, self._drain_ui_queue)

    def _run_async(
        self,
        work: Callable[[], Any],
        on_success: Callable[[Any], None],
        on_error: Callable[[str], None],
    ) -> None:
        def runner() -> None:
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001
                self._call_ui(on_error, str(exc))
            else:
                self._call_ui(on_success, result)

        threading.Thread(target=runner, daemon=True).start()

    # ------------------------------------------------------------------ #
    # 日期 / 日历
    # ------------------------------------------------------------------ #
    def _effective_date_enabled(self, ds: str) -> bool:
        """按当前界面的日期点击 + 星期勾选计算该日是否会提醒（淡绿色）。

        优先级：不提醒日期(淡红) > 左侧点击开启的日期(淡绿，覆盖星期规则)
        > 勾选的星期对应日期(淡绿)；都未选中的日期保持默认底色。
        """
        if ds in self.excluded_dates:
            return False
        if ds in self.selected_dates:
            return True
        weekdays = {iso for iso, var in self.weekday_vars.items() if var.get()}
        try:
            iso = datetime.strptime(ds, "%Y-%m-%d").date().isoweekday()
        except ValueError:
            return False
        return bool(weekdays and iso in weekdays)

    def _on_weekday_changed(self) -> None:
        """星期勾选变化时立即重绘日历底色，并自动保存日期设置。"""
        self._refresh_date_widgets()
        self._persist_date_settings()

    def _refresh_date_widgets(self) -> None:
        self.cal_header_var.set(f"{self.cal_year} 年 {self.cal_month} 月")
        for child in self.cal_frame.winfo_children():
            child.destroy()
        for col, name in enumerate(["一", "二", "三", "四", "五", "六", "日"]):
            tk.Label(
                self.cal_frame, text=name, bg=CARD_BG, fg=TEXT_MUTED,
                font=("Microsoft YaHei UI", 9, "bold"), width=4,
            ).grid(row=0, column=col, padx=1, pady=(0, 2))
        weeks = calendar.Calendar(firstweekday=0).monthdayscalendar(self.cal_year, self.cal_month)
        today_str = self.today.strftime("%Y-%m-%d")
        for r, week in enumerate(weeks, start=1):
            for c, day in enumerate(week):
                if day == 0:
                    tk.Label(self.cal_frame, text="", bg=CARD_BG, width=4).grid(row=r, column=c)
                    continue
                ds = f"{self.cal_year:04d}-{self.cal_month:02d}-{day:02d}"
                enabled = self._effective_date_enabled(ds)
                excluded = ds in self.excluded_dates
                if excluded:
                    # 右键设为不进行提醒：淡红底色
                    bg, fg, fnt = DATE_OFF_BG, DATE_OFF_FG, ("Microsoft YaHei UI", 9, "bold")
                elif enabled:
                    # 勾选/开启提醒：淡绿底色
                    bg, fg, fnt = DATE_ON_BG, DATE_ON_FG, ("Microsoft YaHei UI", 9, "bold")
                elif ds == today_str:
                    bg, fg, fnt = DATE_TODAY_BG, PRIMARY, ("Microsoft YaHei UI", 9, "bold")
                else:
                    bg, fg, fnt = CARD_BG, TEXT_DARK, ("Microsoft YaHei UI", 9)
                btn = tk.Button(
                    self.cal_frame, text=str(day), width=4, bg=bg, fg=fg, font=fnt,
                    activebackground="#C9E8D2" if enabled else ("#F3C4C0" if excluded else "#CFE0F5"),
                    activeforeground=TEXT_DARK,
                    relief="flat", bd=0, highlightthickness=0, cursor="arrow",
                )
                btn.grid(row=r, column=c, padx=1, pady=1, sticky="ew")
                btn.bind("<Button-3>", lambda event, d=ds: self._show_date_menu(d, event))
                btn.bind("<Button-2>", lambda event, d=ds: self._show_date_menu(d, event))
        self.dates_listbox.delete(0, "end")
        for ds in sorted(self.selected_dates):
            self.dates_listbox.insert("end", ds)
        self._update_dates_preview()

    def _update_dates_preview(self) -> None:
        if self._closing:
            return
        parts = []
        weekdays = [iso for iso, var in self.weekday_vars.items() if var.get()]
        if self.selected_dates:
            ordered = sorted(self.selected_dates)
            shown = "、".join(ordered[:4]) + (" 等" if len(ordered) > 4 else "")
            parts.append(f"开启提醒日期 {len(ordered)} 天（{shown}）")
        elif weekdays:
            parts.append("未指定具体日期（按所选星期重复开启）")
        else:
            parts.append("不限日期（所有考勤日）")
        if self.excluded_dates:
            ordered = sorted(self.excluded_dates)
            shown = "、".join(ordered[:4]) + (" 等" if len(ordered) > 4 else "")
            parts.append(f"不提醒日期 {len(ordered)} 天（{shown}）")
        if weekdays:
            mapping = {iso: name for iso, name in WEEKDAY_ITEMS}
            parts.append("仅 " + "、".join(mapping[x] for x in weekdays))
        else:
            parts.append("不限星期")
        self.dates_preview_var.set("当前选择：" + "；".join(parts))

    def _prev_month(self) -> None:
        self.cal_month -= 1
        if self.cal_month < 1:
            self.cal_month = 12
            self.cal_year -= 1
        self._refresh_date_widgets()

    def _next_month(self) -> None:
        self.cal_month += 1
        if self.cal_month > 12:
            self.cal_month = 1
            self.cal_year += 1
        self._refresh_date_widgets()

    def _set_date_state(self, ds: str, state: str) -> None:
        """设置单日状态：on=开启提醒(淡绿)，off=不进行提醒(淡红)，default=恢复默认。"""
        if state == "on":
            self.excluded_dates.discard(ds)
            self.selected_dates.add(ds)
        elif state == "off":
            self.selected_dates.discard(ds)
            self.excluded_dates.add(ds)
        else:
            self.selected_dates.discard(ds)
            self.excluded_dates.discard(ds)
        self._refresh_date_widgets()
        self._persist_date_settings()

    def _show_date_menu(self, ds: str, event) -> None:
        if ds in self.excluded_dates:
            current = "不进行提醒（淡红）"
        elif ds in self.selected_dates:
            current = "开启提醒（淡绿）"
        else:
            current = "默认（按星期规则）"
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label=f"{ds} · 当前：{current}", state="disabled")
        menu.add_separator()
        menu.add_command(label="开启提醒（淡绿色底色）", command=lambda: self._set_date_state(ds, "on"))
        menu.add_command(label="设为不进行提醒（淡红色底色）", command=lambda: self._set_date_state(ds, "off"))
        menu.add_command(label="恢复默认（按星期规则）", command=lambda: self._set_date_state(ds, "default"))
        self._date_menu = menu  # 保持引用直到菜单关闭
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _add_date_from_entry(self) -> None:
        text = self.date_entry_var.get().strip()
        try:
            d = datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError:
            messagebox.showwarning("日期格式", "请输入 YYYY-MM-DD 格式的日期，例如 2027-01-01")
            return
        ds = d.strftime("%Y-%m-%d")
        self.selected_dates.add(ds)
        self.excluded_dates.discard(ds)
        self.date_entry_var.set("")
        self._refresh_date_widgets()
        self._persist_date_settings()

    def _remove_selected_date(self) -> None:
        sel = self.dates_listbox.curselection()
        if not sel:
            return
        value = self.dates_listbox.get(sel[0])
        self.selected_dates.discard(value)
        self._refresh_date_widgets()
        self._persist_date_settings()

    def _clear_dates(self) -> None:
        self.selected_dates.clear()
        self.excluded_dates.clear()
        self._refresh_date_widgets()
        self._persist_date_settings()

    def _select_workdays(self) -> None:
        for iso, var in self.weekday_vars.items():
            var.set(1 <= iso <= 5)
        self._refresh_date_widgets()
        self._persist_date_settings()

    def _clear_weekdays(self) -> None:
        for var in self.weekday_vars.values():
            var.set(False)
        self._refresh_date_widgets()
        self._persist_date_settings()

    def _persist_date_settings(self) -> None:
        """右键日期/星期勾选等日期设置修改后立即写入 config.json，无需再点保存。"""
        if self._closing:
            return
        new_cfg = dict(self.cfg)
        new_cfg["reminder_dates"] = sorted(self.selected_dates - self.excluded_dates)
        new_cfg["excluded_dates"] = sorted(self.excluded_dates)
        new_cfg["reminder_weekdays"] = sorted(
            iso for iso, var in self.weekday_vars.items() if var.get()
        )
        try:
            self._write_config(new_cfg)
        except Exception as exc:  # noqa: BLE001
            self.dates_save_var.set(f"自动保存失败：{exc}")
            messagebox.showerror("保存失败", f"日期设置自动保存失败：\n{exc}")
            return
        self.cfg = new_cfg
        self._update_summary()
        self.dates_save_var.set("✓ 日期/星期设置已自动保存")
        self._schedule_auto_service_restart()

    def _schedule_auto_service_restart(self) -> None:
        """日期设置变更后，若提醒服务正在运行则短暂防抖后重启使其生效。"""
        if not self.service.is_running():
            return
        job = getattr(self, "_auto_restart_job", None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:  # noqa: BLE001
                pass
        self._auto_restart_job = self.root.after(650, self._restart_service_for_auto_save)

    def _cancel_auto_restart(self) -> None:
        job = getattr(self, "_auto_restart_job", None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except Exception:  # noqa: BLE001
                pass
        self._auto_restart_job = None

    def _restart_service_for_auto_save(self) -> None:
        self._auto_restart_job = None
        if self._closing or not self.service.is_running():
            return
        try:
            self.service.stop()
            self.service.start()
            self._persist_service_state(True)
            self.root.after(1200, self._check_service_started)
            self.dates_save_var.set("✓ 日期/星期设置已自动保存，提醒服务已重启")
            self.app_save_var.set("✓ 应用与提醒人信息已自动保存，提醒服务已重启")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("重启失败", f"日期设置已保存，但提醒服务重启失败：\n{exc}")
        self.refresh_ui()

    # ------------------------------------------------------------------ #
    # 应用 / 提醒人
    # ------------------------------------------------------------------ #
    def _app_credentials_from_form(self) -> tuple[str, str]:
        return self.app_id_var.get().strip(), self.app_secret_var.get().strip()

    def _on_recipient_openid_changed(self, *_args) -> None:
        if getattr(self, "_updating_recipient", False):
            return
        if hasattr(self, "recipient_name_var") and self.recipient_name_var.get():
            self.recipient_name_var.set("")

    def _persist_app_settings(self, restart: bool = False) -> bool:
        """把 App ID/App Secret、提醒人 open_id/姓名、考勤用户 employee_id 自动写入 config.json。"""
        if self._closing:
            return False
        new_cfg = dict(self.cfg)
        app_id, app_secret = self._app_credentials_from_form()
        employee_id = self.employee_id_var.get().strip()
        openid = self.recipient_openid_var.get().strip()
        name = self.recipient_name_var.get().strip()
        new_cfg["send_app_id"] = app_id
        new_cfg["send_app_secret"] = app_secret
        new_cfg["employee_id"] = employee_id
        new_cfg["receive_open_id"] = openid
        new_cfg["receive_name"] = name
        changed = any(
            new_cfg.get(key) != self.cfg.get(key)
            for key in (
                "send_app_id",
                "send_app_secret",
                "employee_id",
                "receive_open_id",
                "receive_name",
            )
        )
        try:
            self._write_config(new_cfg)
        except Exception as exc:  # noqa: BLE001
            self.app_save_var.set(f"自动保存失败：{exc}")
            messagebox.showerror("保存失败", f"应用与提醒人信息自动保存失败：\n{exc}")
            return False
        self.cfg = new_cfg
        self._update_summary()
        self.app_save_var.set("✓ 应用与提醒人信息已自动保存")
        valid = (
            bool(employee_id)
            and bool(openid)
            and openid.startswith("ou_")
            and bool(app_id) == bool(app_secret)
        )
        if restart and changed and valid and self.service.is_running():
            self._schedule_auto_service_restart()
        return True

    def _on_fetch_employee_id(self, quiet: bool = False) -> None:
        """用 lark-cli 当前登录用户获取本人的 user_id 作为 employee_id，并填入/保存。"""
        if self._closing:
            return
        if getattr(self, "_fetching_employee_id", False):
            return
        self._fetching_employee_id = True
        self.employee_status_var.set("正在通过 lark-cli 获取当前登录用户的 employee_id…")
        try:
            self.employee_id_btn.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass
        cfg_snapshot = dict(self.cfg)
        app_id, app_secret = self._app_credentials_from_form()
        cfg_snapshot["send_app_id"] = app_id
        cfg_snapshot["send_app_secret"] = app_secret

        def work():
            payload = run_cli_json(
                cfg_snapshot,
                ["contact", "+get-user", "--as", "user"],
                timeout=45,
            )
            data = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(data, dict):
                data = payload if isinstance(payload, dict) else {}
            user = data.get("user") if isinstance(data.get("user"), dict) else data
            user_id = ""
            if isinstance(user, dict):
                for key in ("user_id", "employee_id"):
                    value = user.get(key)
                    if value:
                        user_id = str(value).strip()
                        break
            if not user_id:
                raise CliError("lark-cli 未返回当前登录用户的 user_id")
            return user_id

        def on_ok(user_id: str) -> None:
            self._fetching_employee_id = False
            try:
                self.employee_id_btn.configure(state="normal")
            except Exception:  # noqa: BLE001
                pass
            self.employee_id_var.set(user_id)
            saved = self._persist_app_settings(restart=not quiet)
            if saved:
                self.employee_status_var.set("✓ 已填入并保存当前登录用户的 employee_id")
            else:
                self.employee_status_var.set("已填入 employee_id，但自动保存失败，请点击“保存设置”")
            if not quiet:
                messagebox.showinfo(
                    "获取成功", f"已填入当前登录用户的 employee_id：\n{user_id}"
                )

        def on_error(message: str) -> None:
            self._fetching_employee_id = False
            try:
                self.employee_id_btn.configure(state="normal")
            except Exception:  # noqa: BLE001
                pass
            if self.employee_id_var.get().strip():
                self.employee_status_var.set(f"获取失败（仍使用已填写的 ID）：{message}")
            else:
                self.employee_status_var.set(f"获取失败：{message}")
            if not quiet:
                messagebox.showwarning(
                    "获取 employee_id 失败",
                    "无法获取当前登录用户的 employee_id。\n\n"
                    f"{message}\n\n"
                    "请确认本机已安装并登录 lark-cli（lark-cli auth login），"
                    "或在飞书管理后台查看你的 user_id 后手动填写。",
                )

        self._run_async(work, on_ok, on_error)

    def _on_search_recipient(self) -> None:
        """输入姓名 -> 用 lark-cli 登录用户搜索 -> 按当前发送 App 转换为 open_id。"""
        query = self.search_name_var.get().strip()
        if not query:
            messagebox.showwarning("按姓名查找", "请输入要查找的姓名")
            return
        app_id, app_secret = self._app_credentials_from_form()
        if bool(app_id) != bool(app_secret):
            messagebox.showwarning(
                "按姓名查找", "App ID 和 App Secret 需要同时填写（或同时留空）"
            )
            return
        self._persist_app_settings(restart=False)
        cfg_snapshot = dict(self.cfg)
        cfg_snapshot["send_app_id"] = app_id
        cfg_snapshot["send_app_secret"] = app_secret
        self.search_status_var.set("正在按姓名搜索用户…")
        self.search_listbox.delete(0, "end")
        self.search_results = []

        def work():
            params = json.dumps({"query": query, "page_size": 20}, ensure_ascii=False)
            payload = run_cli_json(
                cfg_snapshot,
                ["api", "GET", "/open-apis/search/v1/user", "--as", "user", "--params", params],
                timeout=45,
            )
            users = (payload.get("data") or {}).get("users") or []
            results = []
            for u in users:
                if not isinstance(u, dict):
                    continue
                openid = str(u.get("open_id") or "")
                uid = str(u.get("user_id") or "")
                name = str(u.get("name") or "")
                if openid or uid:
                    results.append(
                        {"name": name, "user_id": uid, "default_open_id": openid}
                    )
            default_app = ""
            try:
                who = run_cli_json(cfg_snapshot, ["whoami", "--as", "user"], timeout=15)
                default_app = str(who.get("appId") or "")
            except Exception:  # noqa: BLE001
                pass
            return results, default_app

        def on_ok(result):
            results, default_app = result
            self.search_results = results
            self.search_default_app = default_app
            self.search_listbox.delete(0, "end")
            for item in results:
                self.search_listbox.insert(
                    "end", f"{item['name'] or '（无姓名）'}  |  user_id: {item['user_id'] or '—'}"
                )
            if not results:
                self.search_status_var.set("没有找到匹配的用户")
            elif len(results) == 1:
                self.search_status_var.set("找到 1 位，正在获取 open_id…")
                self._use_search_result(0)
            else:
                self.search_status_var.set(f"找到 {len(results)} 位，请双击或选中后点“使用选中”")

        self._run_async(
            work,
            on_ok,
            lambda err: self.search_status_var.set(f"搜索失败：{err}"),
        )

    def _on_pick_search_result(self, _event=None) -> None:
        sel = self.search_listbox.curselection()
        if not sel:
            self.search_status_var.set("请先在列表中选中一位用户")
            return
        self._use_search_result(sel[0])

    def _apply_resolved_recipient(self, open_id: str, name: str, note: str) -> None:
        if not open_id:
            self.search_status_var.set("未获取到有效 open_id，请手动填写")
            return
        self._updating_recipient = True
        try:
            self.recipient_name_var.set(name or "")
            self.recipient_openid_var.set(open_id)
        finally:
            self._updating_recipient = False
        self.recipient_status_var.set(
            f"✓ 已获取提醒人：{name or '（无姓名）'}  open_id: {open_id}"
        )
        self.search_status_var.set(note + "，已填入 open_id")
        self._persist_app_settings(restart=True)

    def _use_search_result(self, index: int) -> None:
        if index < 0 or index >= len(self.search_results):
            return
        item = self.search_results[index]
        name = str(item.get("name") or "")
        app_id, app_secret = self._app_credentials_from_form()
        if bool(app_id) != bool(app_secret):
            messagebox.showwarning("获取 open_id", "App ID 和 App Secret 需要同时填写（或同时留空）")
            return
        # 未配置 App 凭证 = 旧版 lark-cli profile 兼容模式，搜索结果 open_id 可直接使用
        if not app_id:
            open_id = str(item.get("default_open_id") or "")
            if not open_id:
                self.search_status_var.set("该用户没有可用的 open_id，请手动填写")
                return
            self._apply_resolved_recipient(
                open_id, name, "旧 lark-cli profile 兼容模式：已使用默认应用 open_id"
            )
            return
        # 发送 App 与当前登录 lark-cli 的应用相同：搜索结果 open_id 直接可用
        if app_id == self.search_default_app and item.get("default_open_id"):
            self._apply_resolved_recipient(
                str(item["default_open_id"]), name, "发送 App 与搜索所用应用相同：已使用搜索结果 open_id"
            )
            return
        # 发送 App 不同：用当前 App 的 tenant_access_token 按 user_id 换取该 App 的 open_id
        user_id = str(item.get("user_id") or "")
        if not user_id:
            self.search_status_var.set(
                "搜索结果缺少 user_id，无法转换为当前发送 App 的 open_id，请手动填写 open_id"
            )
            return
        cfg = dict(self.cfg)
        cfg["send_app_id"] = app_id
        cfg["send_app_secret"] = app_secret
        self.search_status_var.set("正在获取当前发送应用下的 open_id…")

        def work():
            client = FeishuClient(cfg, logging.getLogger("reminder.gui"))
            resolved = client.resolve_user_by_user_id(user_id)
            return resolved.get("open_id") or "", resolved.get("name") or name

        def on_ok(result):
            open_id, resolved_name = result
            self._apply_resolved_recipient(
                open_id,
                resolved_name or name,
                "已按 user_id 转换为当前发送应用的 open_id",
            )

        def on_err(err):
            hint = self._contact_permission_message(err)
            if hint:
                self.search_status_var.set(
                    "获取当前发送 App 的 open_id 失败：应用缺少通讯录权限"
                )
                messagebox.showwarning("无法按姓名获取 open_id：缺少通讯录权限", hint)
            else:
                self.search_status_var.set(
                    f"获取当前发送 App 的 open_id 失败：{err}"
                    "（发送 App 与 lark-cli 登录应用不同时，需要该 App 具备通讯录读取权限；也可手动填写 open_id）"
                )

        self._run_async(
            work,
            on_ok,
            on_err,
        )

    def _set_recipient_result(self, ok: bool, text: str) -> None:
        self.recipient_status_var.set(("✓ " if ok else "✗ ") + text)

    def _on_validate_recipient(self) -> None:
        openid = self.recipient_openid_var.get().strip()
        if not openid:
            messagebox.showwarning("提醒人", "请先填写提醒人 open_id")
            return
        app_id, app_secret = self._app_credentials_from_form()
        if not app_id or not app_secret:
            messagebox.showwarning("验证提醒人", "请先填写 App ID 和 App Secret")
            return
        cfg_snapshot = dict(self.cfg)
        cfg_snapshot["send_app_id"] = app_id
        cfg_snapshot["send_app_secret"] = app_secret
        cfg_snapshot["receive_open_id"] = openid
        self.recipient_status_var.set("正在使用发送应用凭证验证提醒人…")
        self._persist_app_settings(restart=False)

        def work():
            client = FeishuClient(cfg_snapshot, logging.getLogger("reminder.gui"))
            return client.verify_user(openid)

        def on_ok(name):
            self._updating_recipient = True
            try:
                self.recipient_name_var.set(name or "")
            finally:
                self._updating_recipient = False
            self._set_recipient_result(
                True, f"验证通过：{name or '（无姓名）'}，open_id: {openid}"
            )
            self._persist_app_settings(restart=True)

        def on_err(err):
            hint = self._contact_permission_message(err)
            if hint:
                self._set_recipient_result(False, "验证失败：当前发送应用未开通通讯录权限")
                messagebox.showwarning("验证失败：缺少通讯录权限", hint)
            else:
                self._set_recipient_result(
                    False, f"验证失败：{err}（若应用无通讯录权限，可改用发送测试卡片确认）"
                )

        self._run_async(
            work,
            on_ok,
            on_err,
        )

    def _on_send_test(self) -> None:
        openid = self.recipient_openid_var.get().strip()
        if not openid:
            messagebox.showwarning("发送测试卡片", "请先填写提醒人 open_id")
            return
        app_id, app_secret = self._app_credentials_from_form()
        if not app_id or not app_secret:
            messagebox.showwarning("发送测试卡片", "请先填写 App ID 和 App Secret")
            return
        self._persist_app_settings(restart=False)
        cfg = dict(self.cfg)
        cfg["send_app_id"] = app_id
        cfg["send_app_secret"] = app_secret
        cfg["receive_open_id"] = openid
        cfg["receive_name"] = self.recipient_name_var.get().strip()
        self.test_status_var.set("正在发送测试卡片…")
        self.test_btn.configure(state="disabled")

        def work():
            card = {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": "green",
                    "title": {"tag": "plain_text", "content": "考勤提醒 · 测试卡片"},
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": (
                                "这是一条来自 **飞书考勤打卡提醒** 的测试消息。\n"
                                f"发送应用 App ID：`{app_id}`\n"
                                f"提醒人 open_id：`{openid}`\n"
                                f"发送时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                            ),
                        },
                    },
                    {
                        "tag": "note",
                        "elements": [{"tag": "plain_text", "content": "测试卡片 · 可忽略"}],
                    },
                ],
            }
            client = FeishuClient(cfg, logging.getLogger("reminder.gui"))
            payload = client.send_card(card, f"gui-test-{int(time.time())}")
            return (payload.get("data") or {}).get("message_id") or "已发送"

        def on_ok(message_id):
            self.test_btn.configure(state="normal")
            self.test_status_var.set("测试卡片已发送，请到飞书查看")
            messagebox.showinfo("发送成功", f"测试卡片已发送到提醒人。\nmessage_id: {message_id}")

        def on_err(err):
            self.test_btn.configure(state="normal")
            self.test_status_var.set("发送失败")
            messagebox.showerror(
                "发送失败",
                f"测试卡片发送失败：\n{err}\n\n请检查：App ID / App Secret 是否正确、应用是否具备机器人发消息权限、"
                "提醒人 open_id 是否属于该应用、提醒人是否在应用可用范围内。",
            )

        self._run_async(work, on_ok, on_err)

    # ------------------------------------------------------------------ #
    # 保存配置
    # ------------------------------------------------------------------ #
    def _parse_number(
        self,
        var: tk.StringVar,
        label: str,
        minimum: float = 0.0,
        allow_zero: bool = True,
        integer: bool = False,
    ) -> float:
        text = str(var.get()).strip().replace("，", ".").replace(",", ".")
        try:
            value = float(text)
        except ValueError:
            raise ValueError(f"「{label}」必须是数字") from None
        if not math.isfinite(value):
            raise ValueError(f"「{label}」必须是有限数字")
        if value < minimum - 1e-9:
            raise ValueError(f"「{label}」不能小于 {minimum:g}")
        if value <= 0 and not allow_zero:
            raise ValueError(f"「{label}」必须大于 0")
        if integer and abs(value - round(value)) > 1e-9:
            raise ValueError(f"「{label}」必须是整数")
        return float(round(value)) if integer else value

    def _collect_config(self) -> dict:
        cfg = dict(self.cfg)
        lead_min = self._parse_number(self.lead_var, "打卡前提醒分钟数", 0)
        overdue_min = self._parse_number(self.overdue_var, "打卡后提醒分钟数", 0)
        repeat_min = self._parse_number(self.repeat_var, "重复提醒间隔", 0, allow_zero=False)
        max_overdue_min = self._parse_number(self.max_overdue_var, "延迟提醒时间上限", 0)
        grace_min = self._parse_number(self.grace_var, "补查宽限分钟数", 0)
        tick_sec = self._parse_number(self.tick_var, "主循环轮询间隔", 1)
        refresh_min = self._parse_number(self.refresh_var, "考勤安排刷新间隔", 1)
        retry_sec = self._parse_number(self.retry_var, "失败重试间隔", 1)

        cfg["lead_seconds"] = int(round(lead_min * 60))
        cfg["overdue_seconds"] = int(round(overdue_min * 60))
        cfg["repeat_every_minutes"] = repeat_min
        cfg["max_overdue_minutes"] = (
            int(round(max_overdue_min)) if float(max_overdue_min).is_integer() else max_overdue_min
        )
        cfg["catchup_grace_seconds"] = int(round(grace_min * 60))
        cfg["tick_seconds"] = int(round(tick_sec)) if float(tick_sec).is_integer() else tick_sec
        cfg["schedule_refresh_seconds"] = int(round(refresh_min * 60))
        cfg["retry_backoff_seconds"] = int(round(retry_sec)) if float(retry_sec).is_integer() else retry_sec
        cfg.setdefault("query_cache_seconds", 15)

        cfg["monitor_check_in"] = bool(self.monitor_in_var.get())
        cfg["monitor_check_out"] = bool(self.monitor_out_var.get())
        cfg["stop_last_event_at_day_end"] = not bool(self.overnight_var.get())

        cfg["reminder_dates"] = sorted(self.selected_dates - self.excluded_dates)
        cfg["excluded_dates"] = sorted(self.excluded_dates)
        cfg["reminder_weekdays"] = sorted(
            iso for iso, var in self.weekday_vars.items() if var.get()
        )
        app_id, app_secret = self._app_credentials_from_form()
        if bool(app_id) != bool(app_secret):
            raise ValueError(
                "App ID 和 App Secret 需要同时填写（或者两项都留空以兼容旧 lark-cli 默认 profile）"
            )
        cfg["send_app_id"] = app_id
        cfg["send_app_secret"] = app_secret

        employee_id = self.employee_id_var.get().strip()
        if not employee_id:
            raise ValueError(
                "考勤用户 ID（employee_id）不能为空，可点击“填入当前登录用户”自动获取"
            )
        cfg["employee_id"] = employee_id

        openid = self.recipient_openid_var.get().strip()
        if not openid:
            raise ValueError("提醒人 open_id 不能为空")
        if not openid.startswith("ou_"):
            raise ValueError("提醒人 open_id 格式不正确，应以 ou_ 开头")
        cfg["receive_open_id"] = openid
        cfg["receive_name"] = self.recipient_name_var.get().strip()
        return cfg

    def _write_config(self, cfg: dict) -> None:
        tmp = self.cfg_path.with_suffix(self.cfg_path.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, self.cfg_path)

    def _save_settings(self, show_message: bool = True, restart: bool = True) -> bool:
        try:
            new_cfg = self._collect_config()
        except ValueError as exc:
            messagebox.showerror("设置无效", str(exc))
            return False
        self._cancel_auto_restart()
        was_running = self.service.is_running()
        try:
            self._write_config(new_cfg)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("保存失败", f"无法写入配置文件：\n{exc}")
            return False
        self.cfg = new_cfg
        self._update_summary()
        self.dates_save_var.set("✓ 日期/星期设置已保存")
        self.app_save_var.set("✓ 应用与提醒人信息已保存")
        if was_running and restart:
            self.service.stop()
            self.service.start()
            self._persist_service_state(True)
            self.root.after(1200, self._check_service_started)
            restart_text = "提醒服务已按新设置重启。"
        elif was_running:
            restart_text = ""
        else:
            restart_text = "提醒服务当前未启动，点击“启动提醒”生效。"
        if show_message:
            messagebox.showinfo("已保存", "设置已保存。" + ("\n" + restart_text if restart_text else ""))
        self.refresh_ui()
        return True

    def _on_save_clicked(self) -> None:
        self._save_settings(show_message=True, restart=True)

    # ------------------------------------------------------------------ #
    # 服务启停
    # ------------------------------------------------------------------ #
    def _persist_service_state(self, running: bool) -> None:
        """把提醒服务最近一次开关状态写入 config.json，供下次启动自动恢复。"""
        value = bool(running)
        new_cfg = dict(self.cfg)
        if bool(new_cfg.get("service_last_running", False)) == value:
            return
        new_cfg["service_last_running"] = value
        try:
            self._write_config(new_cfg)
        except Exception as exc:  # noqa: BLE001
            try:
                self.bottom_status_var.set(f"提醒状态保存失败：{exc}")
            except Exception:  # noqa: BLE001
                pass
            return
        self.cfg = new_cfg

    def _restore_service_state_if_needed(self) -> None:
        """启动时恢复上次退出前记录的提醒开关状态（只会在当前停止时自动启动）。"""
        if self._closing or not self._service_state_restore_pending:
            return
        if self.service.is_running():
            self._service_state_restore_pending = False
            return
        if getattr(self, "_fetching_employee_id", False):
            self.root.after(400, self._restore_service_state_if_needed)
            return
        if not self.employee_id_var.get().strip():
            self._service_state_restore_pending = False
            return
        self._service_state_restore_pending = False
        self._handle_start()

    def _handle_start(self) -> None:
        if self.service.is_running():
            return
        if not self._save_settings(show_message=False, restart=False):
            return
        try:
            self.service.start()
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("启动失败", f"无法启动提醒服务：\n{exc}")
            return
        self._persist_service_state(True)
        self.root.after(1200, self._check_service_started)
        self.refresh_ui()

    def _handle_stop(self) -> None:
        self._cancel_auto_restart()
        if self.service.is_running():
            self.service.stop()
        self._persist_service_state(self.service.is_running())
        self.refresh_ui()

    def _check_service_started(self) -> None:
        if self.service.is_running():
            return
        tail = ""
        candidates: list[tuple[float, int, str]] = []
        for priority, path in enumerate((CONSOLE_FILE, LOG_FILE)):
            try:
                text = self._read_log_text(path)
            except Exception:  # noqa: BLE001
                continue
            lines = [line for line in text.splitlines() if line.strip()]
            if lines:
                candidates.append((path.stat().st_mtime, -priority, "\n".join(lines[-12:])))
        if candidates:
            tail = max(candidates, key=lambda item: (item[0], item[1]))[2]
        messagebox.showerror(
            "提醒服务启动失败",
            "提醒服务进程已退出，可能是配置或登录态问题。\n\n" + (tail or "请查看 logs 目录日志。"),
        )
        self.refresh_ui()

    @staticmethod
    def _read_log_text(path: Path) -> str:
        """读取服务日志，兼容 UTF-8 与个别旧版本写出的 GBK 文本。"""
        data = path.read_bytes()
        for encoding in ("utf-8-sig", "gbk"):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        return data.decode("utf-8", errors="replace")

    def _toggle_service(self) -> None:
        if self.service.is_running():
            self._handle_stop()
        else:
            self._handle_start()

    # ------------------------------------------------------------------ #
    # 系统托盘
    # ------------------------------------------------------------------ #
    def _make_icon_image(self, size: int = 64) -> Image.Image:
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        pad = max(2, size // 20)
        draw.ellipse((pad, pad, size - pad, size - pad), fill=(31, 78, 121, 255))
        ring = int(size * 0.16)
        draw.ellipse(
            (ring, ring, size - ring, size - ring),
            outline=(255, 255, 255, 255), width=max(2, size // 16),
        )
        cx = cy = size // 2
        draw.line((cx, cy, cx, int(size * 0.30)), fill=(255, 255, 255, 255), width=max(2, size // 16))
        draw.line((cx, cy, int(size * 0.66), int(size * 0.60)), fill=(255, 255, 255, 255), width=max(2, size // 16))
        return img

    def _start_tray(self) -> None:
        if pystray is None:
            self.tray_error = f"pystray 未安装或导入失败: {_PYSTRAY_IMPORT_ERROR}"
            return
        try:
            # 某些 Windows 环境（如受限令牌/打包后的进程）中 ChangeWindowMessageFilterEx
            # 会返回拒绝访问；它只影响 explorer 重启后的任务栏重建通知，失败不应阻断托盘图标创建。
            try:
                import pystray._win32 as _pystray_win32

                _win32 = _pystray_win32.win32
                if not getattr(_win32, "_attendance_safe_message_filter", False):
                    _original_filter = _win32.ChangeWindowMessageFilterEx

                    def _safe_message_filter(*args, **kwargs):
                        try:
                            return _original_filter(*args, **kwargs)
                        except Exception:  # noqa: BLE001
                            return 1

                    _win32.ChangeWindowMessageFilterEx = _safe_message_filter
                    _win32._attendance_safe_message_filter = True
            except Exception:  # noqa: BLE001
                pass
            image = self._make_icon_image(64)
            menu = pystray.Menu(
                pystray.MenuItem("显示主界面", self._tray_show, default=True),
                pystray.MenuItem(
                    lambda item: "停止提醒" if self.service.is_running() else "启动提醒",
                    self._tray_toggle,
                ),
                pystray.MenuItem("退出", self._tray_quit),
            )
            self._tray_icon = pystray.Icon("feishu_attendance_reminder", image, "飞书考勤提醒", menu)
            threading.Thread(target=self._tray_icon.run, daemon=True).start()
        except Exception as exc:  # noqa: BLE001
            self.tray_error = f"系统托盘初始化失败: {exc}"
            self._tray_icon = None
        try:
            icon_photo = ImageTk.PhotoImage(self._make_icon_image(64))
            self._window_icon = icon_photo
            self.root.iconphoto(True, icon_photo)
        except Exception:  # noqa: BLE001
            pass

    def _tray_show(self, _icon=None, _item=None) -> None:
        self._call_ui(self.show_window)

    def _tray_toggle(self, _icon=None, _item=None) -> None:
        self._call_ui(self._toggle_service)

    def _tray_quit(self, _icon=None, _item=None) -> None:
        self._call_ui(self.quit_app)

    def hide_to_tray(self) -> None:
        if self._closing or self._hidden:
            return
        self._persist_app_settings(restart=False)
        self._hidden = True
        self.root.withdraw()
        if not self._tray_notified and self._tray_icon is not None:
            try:
                self._tray_icon.notify("程序已最小化到系统托盘，双击托盘图标可恢复窗口", "飞书考勤提醒")
                self._tray_notified = True
            except Exception:  # noqa: BLE001
                pass

    def show_window(self) -> None:
        if self._closing:
            return
        self._hidden = False
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.attributes("-topmost", True)
            self.root.after(200, lambda: self.root.attributes("-topmost", False))
            self.root.focus_force()
        except Exception:  # noqa: BLE001
            pass

    def _on_unmap(self, event) -> None:
        if event.widget is self.root and self.root.state() == "iconic":
            self.root.after(20, self.hide_to_tray)

    def _bind_events(self) -> None:
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self.root.bind("<Unmap>", self._on_unmap)

    def quit_app(self) -> None:
        if self._closing:
            return
        self._persist_app_settings(restart=False)
        # 先记录关闭前的开关状态，再停止子进程，下次启动时据此自动恢复。
        self._persist_service_state(self.service.is_running())
        self._closing = True
        self._cancel_auto_restart()
        try:
            self.service.stop()
        except Exception:  # noqa: BLE001
            pass
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:  # noqa: BLE001
                pass
        guard = getattr(self, "_single_instance_guard", None)
        if guard is not None:
            try:
                guard.stop()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.root.destroy()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ #
    # 摘要 / 刷新
    # ------------------------------------------------------------------ #
    def _update_summary(self) -> None:
        if self._closing:
            return
        cfg = self.cfg
        app_id = str(cfg.get("send_app_id") or "").strip()
        app_secret = str(cfg.get("send_app_secret") or "").strip()
        if app_id and app_secret:
            app_text = f"App ID：{app_id}（App Secret 已配置）"
        elif app_id or app_secret:
            app_text = "发送应用配置不完整（App ID 与 App Secret 需同时填写）"
        else:
            legacy = str(cfg.get("send_profile") or "")
            app_text = f"未配置 App ID / App Secret（兼容旧 lark-cli profile：{legacy or '当前默认'}）"
        self.summary_vars["app"].set(app_text)
        self.summary_vars["recipient"].set(str(cfg.get("receive_open_id") or "—"))

        date_parts = []
        dates = [str(x) for x in (cfg.get("reminder_dates") or [])]
        if dates:
            shown = "、".join(dates[:4]) + (" 等" if len(dates) > 4 else "")
            date_parts.append(f"指定 {len(dates)} 天（{shown}）")
        else:
            date_parts.append("不限日期（所有考勤日）")
        excluded = [str(x) for x in (cfg.get("excluded_dates") or [])]
        if excluded:
            shown = "、".join(excluded[:4]) + (" 等" if len(excluded) > 4 else "")
            date_parts.append(f"不提醒 {len(excluded)} 天（{shown}）")
        weekdays = [int(x) for x in (cfg.get("reminder_weekdays") or []) if str(x).isdigit()]
        if weekdays:
            mapping = dict(WEEKDAY_ITEMS)
            date_parts.append("仅 " + "、".join(mapping.get(x, str(x)) for x in weekdays))
        else:
            date_parts.append("不限星期")
        self.summary_vars["dates"].set("；".join(date_parts))

        lead = float(cfg.get("lead_seconds", 60)) / 60
        overdue = float(cfg.get("overdue_seconds", 60)) / 60
        repeat = float(cfg.get("repeat_every_minutes", 5))
        try:
            max_overdue = float(cfg.get("max_overdue_minutes", 180) or 0)
        except (TypeError, ValueError):
            max_overdue = 0.0
        scope = []
        if cfg.get("monitor_check_in", True):
            scope.append("上班")
        if cfg.get("monitor_check_out", True):
            scope.append("下班")
        parts = [
            f"提前 {num_to_text(lead)} 分钟绿卡",
            f"超时 {num_to_text(overdue)} 分钟红卡",
            f"之后每 {num_to_text(repeat)} 分钟红卡",
            (
                f"延迟提醒最长 {num_to_text(max_overdue)} 分钟"
                if max_overdue > 0
                else "延迟提醒不限制时长"
            ),
            "监控" + ("、".join(scope) if scope else "（未选择）"),
            "末次到 24:00 停止" if cfg.get("stop_last_event_at_day_end", True) else "末次跨夜至次日首次打卡",
        ]
        self.summary_vars["time"].set("；".join(parts))

    def _read_state(self) -> dict:
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _gui_day_allowed(self, day: int) -> bool:
        """与提醒引擎 _day_allowed 保持一致：不提醒日期优先，指定日期与星期取并集。"""
        try:
            d = day_int_to_date(day)
        except Exception:  # noqa: BLE001
            return False
        day_str = d.strftime("%Y-%m-%d")
        excluded = {str(x).strip() for x in (self.cfg.get("excluded_dates") or [])}
        if day_str in excluded:
            return False
        dates = {str(x).strip() for x in (self.cfg.get("reminder_dates") or [])}
        if day_str in dates:
            return True
        weekdays = set()
        for x in self.cfg.get("reminder_weekdays") or []:
            try:
                v = int(x)
            except (TypeError, ValueError):
                continue
            if 1 <= v <= 7:
                weekdays.add(v)
        if weekdays:
            return d.isoweekday() in weekdays
        if dates:
            return False
        return True

    def _next_action_time(self, st: dict, now: float) -> Optional[float]:
        phase = st.get("phase", "pending")
        T = int(st.get("time", 0))
        lead = int(self.cfg.get("lead_seconds", 60))
        overdue = int(self.cfg.get("overdue_seconds", 60))
        if phase == "pending":
            if now < T - lead:
                return float(T - lead)
            return float(T + overdue) if now < T + overdue else now
        if phase == "pre_done":
            return float(T + overdue) if now < T + overdue else now
        if phase == "tracking":
            try:
                return float(st.get("next_followup_at") or 0) or None
            except (TypeError, ValueError):
                return None
        return None

    def _refresh_schedule_table(self, now: float, running: bool) -> None:
        today = day_int_from_epoch(now, self.tz)
        state = self._read_state()
        rows = []
        if self._gui_day_allowed(today):
            events = []
            for st in (state.get("events") or {}).values():
                try:
                    if int(st.get("day", 0)) == today:
                        events.append(st)
                except (TypeError, ValueError):
                    continue
            events.sort(key=lambda s: (int(s.get("time", 0)), 0 if s.get("kind") == "in" else 1))
            for st in events:
                t = int(st.get("time", 0))
                kind = KIND_LABEL.get(st.get("kind"), "打卡")
                phase = PHASE_LABEL.get(st.get("phase"), str(st.get("phase")))
                result = RESULT_LABEL.get(st.get("last_result"), st.get("last_result") or "—")
                cards = f"绿 {int(st.get('green_count') or 0)} / 红 {int(st.get('red_count') or 0)}"
                nxt = self._next_action_time(st, now)
                next_text = fmt_hm(nxt, self.tz) if (running and nxt is not None and st.get("phase") not in ("done", "stopped", "skipped")) else "—"
                rows.append(
                    (fmt_dt(t, self.tz, "%H:%M"), kind, phase, result, cards, next_text, t, st.get("kind"), st.get("phase"))
                )
                if nxt is not None and running and st.get("phase") not in ("done", "stopped", "skipped"):
                    rows[-1] = rows[-1] + (float(nxt),)
        display_rows = [r[:6] for r in rows]
        if display_rows != [r[:6] for r in self._last_table_rows]:
            for item in self.tree.get_children():
                self.tree.delete(item)
            for row in rows:
                self.tree.insert("", "end", values=row[:6])
            self._last_table_rows = rows

        # 下一次提醒（取所有活跃打卡点中最早的动作时间）
        next_event = None
        if running:
            candidates = []
            for row in rows:
                if len(row) >= 10:
                    candidates.append((row[9], row[1], row[2], row[0]))
            if candidates:
                candidates.sort(key=lambda x: x[0])
                t_next, kind, phase, hm = candidates[0]
                if t_next <= now:
                    next_text = f"即将处理（{kind} {hm}，{phase}）"
                else:
                    next_text = f"{fmt_dt(t_next, self.tz, '%H:%M:%S')}（{kind} {hm}，{phase}）"
                next_event = next_text
        self.next_label.configure(text="下一次提醒：" + (next_event or "—"))

    def _refresh_logs(self, now: float) -> None:
        if now - self._last_log_fetch < 1.0:
            return
        self._last_log_fetch = now
        try:
            if LOG_FILE.exists():
                with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()[-150:]
                text = "".join(lines).rstrip() or "暂无日志"
            else:
                text = "暂无日志"
        except Exception as exc:  # noqa: BLE001
            text = f"读取日志失败：{exc}"
        if text != self._last_log_text:
            self._last_log_text = text
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", "end")
            self.log_text.insert("1.0", text)
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

    def refresh_ui(self) -> None:
        if self._closing:
            return
        try:
            running = self.service.is_running()
            if running:
                self.status_label.configure(text="● 运行中", fg=GREEN)
                self.bottom_status_var.set("提醒服务：运行中 · 最小化后仍在系统托盘工作")
                self.start_btn.configure(state="disabled", bg="#9BB0C4")
                self.stop_btn.configure(state="normal", bg=SECONDARY)
            else:
                self.status_label.configure(text="○ 已停止", fg=TEXT_MUTED)
                self.bottom_status_var.set("提醒服务：已停止")
                self.start_btn.configure(state="normal", bg=PRIMARY)
                self.stop_btn.configure(state="disabled", bg="#E5E7EB")
            now = time.time()
            self._refresh_schedule_table(now, running)
            self._refresh_logs(now)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        try:
            self.root.after(1000, self.refresh_ui)
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    if "--service" in sys.argv[1:]:
        # 打包后的 exe 用 --service 启动自身作为后台提醒服务（与 GUI 分离的单实例服务进程）
        from attendance_reminder import main as reminder_main

        service_args = [arg for arg in sys.argv[1:] if arg != "--service"]
        return reminder_main(service_args)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    try:
        # Windows 高 DPI 下字体更清晰
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass
    guard = SingleInstanceGuard()
    if not guard.acquire():
        notified = False
        for _ in range(10):
            if guard.notify_existing():
                notified = True
                break
            time.sleep(0.2)
        if not notified:
            try:
                ctypes.windll.user32.MessageBoxW(
                    None,
                    "飞书考勤提醒已在运行，请查看系统托盘。",
                    "飞书考勤提醒",
                    0x40,
                )
            except Exception:  # noqa: BLE001
                print("飞书考勤提醒已在运行，请查看系统托盘。")
        return 0
    if not CONFIG_PATH.exists():
        bundle_dir = Path(getattr(sys, "_MEIPASS", BASE_DIR))
        example_candidates = [EXAMPLE_CONFIG_PATH, bundle_dir / "config.example.json"]
        example_source = next((path for path in example_candidates if path.exists()), None)
        if example_source is not None:
            try:
                shutil.copyfile(example_source, CONFIG_PATH)
            except Exception as exc:  # noqa: BLE001
                messagebox.showerror("配置创建失败", f"无法从模板创建配置文件：\n{exc}")
                return 2
        else:
            messagebox.showerror("配置不存在", f"找不到配置文件：\n{CONFIG_PATH}")
            return 2
    root = tk.Tk()
    app = AttendanceReminderApp(root)
    app._single_instance_guard = guard
    guard.start_signal_server(lambda: app._call_ui(app.show_window))
    if app.tray_error:
        try:
            root.after(500, lambda: messagebox.showwarning(
                "系统托盘不可用", f"{app.tray_error}\n\n窗口最小化后无法驻留托盘，请检查 pystray 安装。"
            ))
        except Exception:  # noqa: BLE001
            pass
    try:
        root.mainloop()
    finally:
        try:
            app.service.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            guard.release()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
