#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地考勤打卡提醒。

轮询逻辑（每个打卡时刻 T，来自飞书考勤接口返回的班次打卡时间）：
  * T-1 分钟：查询；未打卡 -> 发送绿色卡片（即将打卡提醒）
  * T+1 分钟：查询；未打卡 -> 发送红色卡片（已超时未打卡）
  * T+5、T+10、T+15 ... 分钟（5*N，N=1,2,3...）：继续查询，仍未打卡 -> 每次发送红色卡片
  * 一旦检测到已打卡 -> 停止该打卡时刻的提醒
  * 到达下一个打卡时刻 -> 停止上一个打卡时刻的提醒，交给下一个打卡时刻判断
  * 最后一个打卡时刻：默认在当天 24:00 停止（可在 config.json 里关闭）

考勤查询：lark-cli attendance user_tasks query（用户身份 user_access_token）
消息发送：lark-cli im +messages-send（应用机器人身份，发送交互卡片）
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import logging
import logging.handlers
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

if getattr(sys, "frozen", False):
    # PyInstaller 打包后：配置/日志/状态放在 exe 所在目录（而不是临时解压目录）
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"

# 已打卡的结果
CLOCKED_RESULTS = {"Normal", "Early", "Late", "SystemCheck"}
NO_NEED_CHECK = "NoNeedCheck"
TERMINAL_PHASES = {"done", "stopped", "skipped"}

# 防止同一状态文件被多个提醒服务进程同时使用（进程退出时系统自动释放互斥体）
_SERVICE_MUTEX_HANDLES: list[tuple[Any, Any]] = []


def acquire_service_instance_lock(state_path: Path) -> bool:
    """Windows 命名互斥体单实例检测：已有提醒服务在用同一状态文件时返回 False。"""
    if os.name != "nt":
        return True
    try:
        digest = hashlib.sha256(str(state_path.resolve()).lower().encode("utf-8")).hexdigest()[:20]
        mutex_name = f"Local\\FeishuAttendanceReminderService_{digest}"
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool
        handle = kernel32.CreateMutexW(None, False, mutex_name)
        err = ctypes.get_last_error()
        if not handle:
            return True
        if err == 183:  # ERROR_ALREADY_EXISTS
            try:
                kernel32.CloseHandle(handle)
            except Exception:  # noqa: BLE001
                pass
            return False
        _SERVICE_MUTEX_HANDLES.append((kernel32, handle))
        return True
    except Exception:  # noqa: BLE001
        # 无法调用系统 API 时不阻断启动
        return True

KIND_LABEL = {"in": "上班打卡", "out": "下班打卡"}
RESULT_LABEL = {
    "NoNeedCheck": "无需打卡",
    "SystemCheck": "系统打卡",
    "Normal": "正常",
    "Early": "早退",
    "Late": "迟到",
    "Lack": "缺卡",
    "Todo": "未打卡",
}


# --------------------------------------------------------------------------- #
# 时间 / 通用工具
# --------------------------------------------------------------------------- #
def resolve_tz(name: str):
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:  # pragma: no cover - Windows 无 tzdata 时的兜底
        return timezone(timedelta(hours=8), name)


def day_int_from_epoch(epoch: float, tz) -> int:
    return int(datetime.fromtimestamp(epoch, tz).strftime("%Y%m%d"))


def day_int_to_date(day: int) -> date:
    s = str(day)
    return date(int(s[0:4]), int(s[4:6]), int(s[6:8]))


def fmt_dt(epoch: float, tz, fmt: str = "%Y-%m-%d %H:%M") -> str:
    return datetime.fromtimestamp(epoch, tz).strftime(fmt)


def fmt_hm(epoch: float, tz) -> str:
    return datetime.fromtimestamp(epoch, tz).strftime("%H:%M")


def next_slot(T: int, step: int, after: float) -> int:
    """返回 T + step*n（n>=1）中严格大于 after 的最早时刻。"""
    n = int((after - T) // step)
    if n < 1:
        n = 1
    slot = T + step * n
    while slot <= after:
        slot += step
    return slot


def result_label(result: Optional[str]) -> str:
    if not result:
        return "未知"
    zh = RESULT_LABEL.get(result, result)
    return f"{zh}（{result}）"


# --------------------------------------------------------------------------- #
# 飞书 CLI 封装
# --------------------------------------------------------------------------- #
class FeishuError(RuntimeError):
    pass


class FeishuClient:
    """考勤查询走 lark-cli；发送消息优先使用配置的 App ID / App Secret 直连飞书开放平台。

    当 send_app_id / send_app_secret 同时非空时走 HTTP API；都为空时回退到旧版
    lark-cli --profile 发送方式。
    """

    def __init__(self, cfg: dict, logger: logging.Logger):
        self.cfg = cfg
        self.logger = logger
        self.cli = self._resolve_cli()
        self._cache: dict[int, tuple[float, list]] = {}
        self._tenant_tokens: dict[tuple[str, str], tuple[str, float]] = {}
        self.logger.info("使用 lark-cli: %s", self.cli)

    def _resolve_cli(self) -> str:
        candidate = str(self.cfg.get("lark_cli") or "lark-cli")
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
        raise FeishuError(
            "找不到 lark-cli，请确认已安装并在 PATH 中，或在 config.json 的 lark_cli 填绝对路径"
        )

    def _run(
        self,
        args: list[str],
        stdin_data: Optional[str] = None,
        timeout: int = 90,
        profile: Optional[str] = None,
    ) -> dict:
        env = dict(os.environ)
        env["NO_COLOR"] = "1"
        env.setdefault("PYTHONIOENCODING", "utf-8")
        full_args = list(args)
        if profile:
            full_args = ["--profile", str(profile)] + full_args
        try:
            proc = subprocess.run(
                [self.cli] + full_args,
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
            raise FeishuError(f"lark-cli 超时（{timeout}s）: {' '.join(full_args[:4])}") from exc
        except OSError as exc:
            raise FeishuError(f"无法启动 lark-cli: {exc}") from exc

        out = (proc.stdout or "").strip()
        payload: Optional[dict] = None
        if out:
            try:
                payload = json.loads(out)
            except json.JSONDecodeError:
                payload = None
        if isinstance(payload, dict) and payload.get("ok") is True:
            return payload
        detail = ""
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                detail = f"{err.get('code', '')} {err.get('message', '')}".strip()
            else:
                detail = str(err or payload)
        if not detail:
            detail = (proc.stderr or "").strip()[:400] or out[:400] or f"exit={proc.returncode}"
        raise FeishuError(detail)

    # ---- 飞书开放平台直连（发送应用 App ID / App Secret） -------------- #
    def _app_credentials(self) -> tuple[str, str]:
        app_id = str(self.cfg.get("send_app_id") or "").strip()
        app_secret = str(self.cfg.get("send_app_secret") or "").strip()
        return app_id, app_secret

    def use_direct_send(self) -> bool:
        app_id, app_secret = self._app_credentials()
        return bool(app_id and app_secret)

    def _api_base(self) -> str:
        return str(self.cfg.get("feishu_api_base") or "https://open.feishu.cn").rstrip("/")

    def _http_json(
        self,
        method: str,
        url: str,
        payload: Optional[dict] = None,
        token: Optional[str] = None,
        timeout: int = 30,
    ) -> dict:
        headers = {"Content-Type": "application/json; charset=utf-8", "Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                pass
            detail = body[:500]
            try:
                err = json.loads(body)
                msg = err.get("msg") or err.get("message") or ""
                code = err.get("code")
                if code is not None or msg:
                    detail = f"{code} {msg}".strip()
            except Exception:  # noqa: BLE001
                pass
            raise FeishuError(f"HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise FeishuError(f"请求飞书开放平台失败: {exc.reason}") from exc
        except TimeoutError as exc:
            raise FeishuError("请求飞书开放平台超时") from exc
        try:
            result = json.loads(body) if body else {}
        except json.JSONDecodeError as exc:
            raise FeishuError("飞书开放平台返回了无法解析的内容") from exc
        if not isinstance(result, dict):
            raise FeishuError("飞书开放平台返回格式异常")
        code = result.get("code")
        if code not in (0, None):
            msg = result.get("msg") or result.get("message") or ""
            raise FeishuError(f"飞书接口错误 {code}: {msg}".strip())
        return result

    def _get_tenant_access_token(self) -> str:
        app_id, app_secret = self._app_credentials()
        if not app_id or not app_secret:
            raise FeishuError("请先配置发送应用的 App ID 和 App Secret")
        key = (app_id, app_secret)
        now = time.time()
        cached = self._tenant_tokens.get(key)
        if cached and now < cached[1]:
            return cached[0]
        result = self._http_json(
            "POST",
            f"{self._api_base()}/open-apis/auth/v3/tenant_access_token/internal",
            payload={"app_id": app_id, "app_secret": app_secret},
            timeout=20,
        )
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        token = result.get("tenant_access_token") or data.get("tenant_access_token")
        if not token:
            raise FeishuError("获取 tenant_access_token 失败：返回中没有 token")
        try:
            expire = int(result.get("expire") or data.get("expire") or 7200)
        except (TypeError, ValueError):
            expire = 7200
        self._tenant_tokens[key] = (str(token), now + max(60, expire - 120))
        return str(token)

    def _send_card_via_app_credentials(self, card: dict, idempotency_key: str) -> dict:
        token = self._get_tenant_access_token()
        url = f"{self._api_base()}/open-apis/im/v1/messages?receive_id_type=open_id"
        payload = {
            "receive_id": str(self.cfg["receive_open_id"]),
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
            "uuid": idempotency_key[:50],
        }
        result = self._http_json("POST", url, payload=payload, token=token, timeout=30)
        return {"ok": True, "identity": "app", "data": result.get("data") or {}}

    def verify_user(self, open_id: str) -> str:
        """用发送应用的 tenant_access_token 查询 open_id 对应姓名（需通讯录读取权限）。"""
        token = self._get_tenant_access_token()
        quoted = urllib.parse.quote(str(open_id), safe="")
        url = f"{self._api_base()}/open-apis/contact/v3/users/{quoted}?user_id_type=open_id"
        result = self._http_json("GET", url, token=token, timeout=20)
        user = (result.get("data") or {}).get("user") or {}
        return str(user.get("name") or user.get("en_name") or "")

    def resolve_user_by_user_id(self, user_id: str) -> dict:
        """用当前发送应用的 tenant_access_token，按企业内 user_id 换取该应用下的 open_id。

        需要应用具备通讯录读取权限（如 contact:user.base:readonly）。
        """
        token = self._get_tenant_access_token()
        quoted = urllib.parse.quote(str(user_id), safe="")
        url = f"{self._api_base()}/open-apis/contact/v3/users/{quoted}?user_id_type=user_id"
        result = self._http_json("GET", url, token=token, timeout=20)
        user = (result.get("data") or {}).get("user") or {}
        return {
            "open_id": str(user.get("open_id") or ""),
            "name": str(user.get("name") or user.get("en_name") or ""),
        }

    # ---- 考勤 ---------------------------------------------------------- #
    def query_day(self, day: int, force: bool = False, now: Optional[float] = None) -> list:
        """查询某一天(YYYYMMDD)的考勤任务结果（带短缓存）。"""
        now = time.time() if now is None else float(now)
        ttl = float(self.cfg.get("query_cache_seconds", 15))
        cached = self._cache.get(day)
        if cached and not force and (now - cached[0]) < ttl:
            return cached[1]
        data = {
            "user_ids": [str(self.cfg["employee_id"])],
            "check_date_from": int(day),
            "check_date_to": int(day),
        }
        payload = self._run(
            [
                "attendance",
                "user_tasks",
                "query",
                "--employee-type",
                str(self.cfg.get("employee_type", "employee_id")),
                "--as",
                str(self.cfg.get("attendance_identity", "user")),
                "--data",
                json.dumps(data, ensure_ascii=False, separators=(",", ":")),
            ],
            profile=self.cfg.get("attendance_profile") or None,
        )
        results = (payload.get("data") or {}).get("user_task_results") or []
        if not isinstance(results, list):
            results = []
        self._cache[day] = (now, results)
        return results

    # ---- 发消息 -------------------------------------------------------- #
    def send_card(self, card: dict, idempotency_key: str) -> dict:
        if self.use_direct_send():
            return self._send_card_via_app_credentials(card, idempotency_key)
        args = [
            "im",
            "+messages-send",
            "--as",
            str(self.cfg.get("send_identity", "bot")),
            "--user-id",
            str(self.cfg["receive_open_id"]),
            "--msg-type",
            "interactive",
            "--idempotency-key",
            idempotency_key,
            "--content",
            "-",
        ]
        # 卡片 JSON 走 stdin，避免中文在 Windows 命令行里的编码问题
        return self._run(
            args,
            stdin_data=json.dumps(card, ensure_ascii=False),
            profile=self.cfg.get("send_profile") or None,
        )


# --------------------------------------------------------------------------- #
# 考勤安排解析
# --------------------------------------------------------------------------- #
def build_events(results: list, monitor_in: bool = True, monitor_out: bool = True) -> list[dict]:
    """把 user_task_results 拍平成一个个需要监控的打卡时刻。"""
    events: list[dict] = []
    for res in results or []:
        try:
            day = int(res.get("day"))
        except (TypeError, ValueError):
            continue
        records = res.get("records") or []
        for seg_idx, rec in enumerate(records):
            for kind, enabled in (("in", monitor_in), ("out", monitor_out)):
                if not enabled:
                    continue
                time_key = "check_in_shift_time" if kind == "in" else "check_out_shift_time"
                result_key = "check_in_result" if kind == "in" else "check_out_result"
                raw = rec.get(time_key)
                if raw in (None, ""):
                    continue
                try:
                    t = int(raw)
                except (TypeError, ValueError):
                    continue
                # 该次打卡无需打卡（例如某些班次的下班）
                if rec.get(result_key) == NO_NEED_CHECK:
                    continue
                events.append(
                    {
                        "key": f"{day}-{t}-{kind}",
                        "day": day,
                        "time": t,
                        "kind": kind,
                        "segment": seg_idx,
                        "shift_in": str(rec.get("check_in_shift_time") or ""),
                        "shift_out": str(rec.get("check_out_shift_time") or ""),
                        "scheduled_result": rec.get(result_key),
                    }
                )
    events.sort(key=lambda e: (e["time"], 0 if e["kind"] == "in" else 1))
    unique, seen = [], set()
    for ev in events:
        if ev["key"] in seen:
            continue
        seen.add(ev["key"])
        unique.append(ev)
    return unique


# --------------------------------------------------------------------------- #
# 卡片
# --------------------------------------------------------------------------- #
def build_card(
    cfg: dict,
    tz,
    event: dict,
    now: float,
    style: str,
    status: Optional[str],
    red_count: int = 0,
    overdue_minutes: int = 0,
) -> dict:
    label = KIND_LABEL.get(event["kind"], "打卡")
    time_str = fmt_dt(event["time"], tz)
    now_str = fmt_dt(now, tz, "%Y-%m-%d %H:%M:%S")
    status_text = result_label(status)
    lead = int(cfg.get("lead_seconds", 60))

    if style == "green":
        title = f"⏰ {label}提醒：还有 1 分钟"
        template = "green"
        lines = [
            f"**打卡时间：** {time_str}",
            f"**当前状态：** {status_text}",
            f"**提醒类型：** 打卡前 {lead} 秒",
        ]
        advice = f"距离{label}还有 **1 分钟**，请提前准备，及时打卡。"
        note = "绿色卡片 · 打卡前提醒"
    else:
        title = f"🚨 {label}未打卡"
        template = "red"
        lines = [
            f"**打卡时间：** {time_str}",
            f"**当前状态：** {status_text}",
            f"**已超过：** 约 {overdue_minutes} 分钟",
            f"**提醒次数：** 第 {red_count} 次",
        ]
        advice = (
            f"系统尚未检测到你的{label}记录，请立即打卡；"
            "如已打卡仍收到提醒，请检查考勤结果或提交补卡。"
        )
        note = "红色卡片 · 超时未打卡提醒"

    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
            {"tag": "hr"},
            {"tag": "div", "text": {"tag": "lark_md", "content": advice}},
            {
                "tag": "note",
                "elements": [
                    {"tag": "plain_text", "content": f"发送时间 {now_str} · {note}"}
                ],
            },
        ],
    }


# --------------------------------------------------------------------------- #
# 提醒引擎
# --------------------------------------------------------------------------- #
class ReminderEngine:
    def __init__(
        self,
        cfg: dict,
        client: Any,
        state_path: Path,
        now_fn: Optional[Callable[[], float]] = None,
        dry_run: bool = False,
        logger: Optional[logging.Logger] = None,
    ):
        self.cfg = cfg
        self.client = client
        self.state_path = Path(state_path)
        self.now_fn = now_fn or time.time
        self.dry_run = dry_run
        self.logger = logger or logging.getLogger("reminder")
        self.tz = resolve_tz(str(cfg.get("timezone", "Asia/Shanghai")))

        self.monitor_in = bool(cfg.get("monitor_check_in", True))
        self.monitor_out = bool(cfg.get("monitor_check_out", True))
        self.lead = int(cfg.get("lead_seconds", 60))
        self.overdue = int(cfg.get("overdue_seconds", 60))
        self.step = int(float(cfg.get("repeat_every_minutes", 5)) * 60)
        self.grace = int(cfg.get("catchup_grace_seconds", 600))

        self.state: dict = self._load_state()
        self.events_today: list[dict] = []
        self.events_tomorrow: list[dict] = []
        self.events_today_day: Optional[int] = None
        self.schedule_fetched_at = 0.0
        self.schedule_loaded = False

    # ---- 状态持久化 ---------------------------------------------------- #
    def _load_state(self) -> dict:
        if self.state_path.exists():
            try:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("events"), dict):
                    data.setdefault("meta", {})
                    return data
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("状态文件读取失败，将重新开始: %s", exc)
        return {"meta": {"version": 1}, "events": {}}

    def _save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.state_path)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("状态文件保存失败: %s", exc)

    # ---- 考勤安排 ------------------------------------------------------ #
    def _day_allowed(self, day: int) -> bool:
        """根据 excluded_dates / reminder_dates / reminder_weekdays 过滤需要提醒的日期。

        excluded_dates 中的日期始终不提醒（优先级最高，对应 GUI 中右键设为“不进行提醒”的淡红色日期）。
        reminder_dates 中的日期始终提醒（优先级高于星期勾选，对应 GUI 中左键点击开启的日期）。
        reminder_weekdays 非空时，对应 ISO 星期（1=周一 .. 7=周日）的日期也会提醒；
        与 reminder_dates 同时设置时取并集。
        仅设置 reminder_dates（星期为空）时，只在 reminder_dates 中的日期提醒；
        两者都为空时所有日期都提醒。
        """
        try:
            the_date = day_int_to_date(day)
        except Exception:  # noqa: BLE001
            return False
        day_str = the_date.strftime("%Y-%m-%d")
        excluded = {str(x).strip() for x in (self.cfg.get("excluded_dates") or [])}
        if day_str in excluded:
            return False
        allowed_dates = {str(x).strip() for x in (self.cfg.get("reminder_dates") or [])}
        if day_str in allowed_dates:
            return True
        allowed_weekdays = set()
        weekdays = self.cfg.get("reminder_weekdays") or []
        if weekdays:
            for x in weekdays:
                try:
                    v = int(x)
                except (TypeError, ValueError):
                    continue
                if 1 <= v <= 7:
                    allowed_weekdays.add(v)
        if allowed_weekdays:
            return the_date.isoweekday() in allowed_weekdays
        if allowed_dates:
            return False
        return True

    def _refresh_schedule(self, now: float, today: int) -> None:
        refresh = float(self.cfg.get("schedule_refresh_seconds", 1800))
        if (
            self.schedule_loaded
            and self.events_today_day == today
            and (now - self.schedule_fetched_at) < refresh
        ):
            return

        today_allowed = self._day_allowed(today)
        if today_allowed:
            results = self.client.query_day(today, force=True, now=now)
            events = build_events(results, self.monitor_in, self.monitor_out)
        else:
            events = []

        tomorrow_events: list[dict] = []
        if not self.cfg.get("stop_last_event_at_day_end", True):
            tomorrow = day_int_to_date(today) + timedelta(days=1)
            tomorrow_day = int(tomorrow.strftime("%Y%m%d"))
            if self._day_allowed(tomorrow_day):
                try:
                    res2 = self.client.query_day(tomorrow_day, force=True, now=now)
                    tomorrow_events = build_events(res2, self.monitor_in, self.monitor_out)
                except Exception as exc:  # noqa: BLE001
                    self.logger.warning("获取次日考勤安排失败: %s", exc)

        # 换日：把过去仍未结束的状态收尾
        changed = False
        for st in self.state["events"].values():
            if int(st.get("day", 0)) < today and st.get("phase") not in TERMINAL_PHASES:
                st["phase"] = "stopped"
                st["last_action"] = "day_rollover"
                st["updated_at"] = now
                changed = True
        if changed:
            self._save_state()

        self.events_today = events
        self.events_tomorrow = tomorrow_events
        self.events_today_day = today
        self.schedule_fetched_at = now
        self.schedule_loaded = True
        times = ", ".join(
            f"{KIND_LABEL[e['kind']]} {fmt_hm(e['time'], self.tz)}" for e in events
        )
        if not today_allowed:
            self.logger.info("今日（%s）不在提醒日期/星期范围内，跳过提醒", today)
        else:
            self.logger.info("今日考勤安排（%s）: %s", today, times or "无打卡任务")

    def _purge(self, now: float, today: int) -> None:
        keep_after = int(
            (day_int_to_date(today) - timedelta(days=7)).strftime("%Y%m%d")
        )
        remove = [k for k, v in self.state["events"].items() if int(v.get("day", 0)) < keep_after]
        if remove:
            for k in remove:
                self.state["events"].pop(k, None)
            self._save_state()

    def _cutoff(self, ev: dict) -> float:
        """该打卡时刻停止提醒的时间点。

        取以下时间的较早者：下一个打卡时刻 / 当天结束（或跨夜时的次日首次打卡）/
        T + max_overdue_minutes（延迟提醒最长时间上限，0 或负数 = 不限制）。
        """
        later = [e["time"] for e in self.events_today if e["time"] > ev["time"]]
        if later:
            cutoff = float(min(later))
        elif not self.cfg.get("stop_last_event_at_day_end", True) and [
            e for e in self.events_tomorrow if e["time"] > ev["time"]
        ]:
            later2 = [e["time"] for e in self.events_tomorrow if e["time"] > ev["time"]]
            cutoff = float(min(later2))
        else:
            d = datetime.fromtimestamp(ev["time"], self.tz).date()
            nd = d + timedelta(days=1)
            cutoff = datetime(nd.year, nd.month, nd.day, tzinfo=self.tz).timestamp()
        try:
            limit_minutes = float(self.cfg.get("max_overdue_minutes", 180) or 0)
        except (TypeError, ValueError):
            limit_minutes = 0.0
        if limit_minutes > 0:
            limit_cutoff = float(ev["time"]) + limit_minutes * 60.0
            # 即使上限很小，也保证 T+超时 时刻的首次红卡仍会发送
            limit_cutoff = max(limit_cutoff, float(ev["time"]) + self.overdue + 1.0)
            cutoff = min(cutoff, limit_cutoff)
        return cutoff

    # ---- 当日打卡状态查询 ---------------------------------------------- #
    def _query_status(self, ev: dict, now: float) -> Optional[str]:
        results = self.client.query_day(ev["day"], force=False, now=now)
        time_key = "check_in_shift_time" if ev["kind"] == "in" else "check_out_shift_time"
        result_key = "check_in_result" if ev["kind"] == "in" else "check_out_result"
        target = ev["shift_in"] if ev["kind"] == "in" else ev["shift_out"]
        for res in results or []:
            try:
                if int(res.get("day")) != ev["day"]:
                    continue
            except (TypeError, ValueError):
                continue
            records = res.get("records") or []
            for rec in records:
                if str(rec.get(time_key) or "") == target:
                    return rec.get(result_key)
            if ev["segment"] < len(records):
                return records[ev["segment"]].get(result_key)
        return None  # 班次已不存在（排班被改）

    # ---- 处理动作 ------------------------------------------------------ #
    def _finish(self, st: dict, now: float, phase: str, action: str) -> bool:
        st["phase"] = phase
        st["last_action"] = action
        st["updated_at"] = now
        self._save_state()
        return True

    def _fail(self, st: dict, now: float, message: str) -> bool:
        st["retry_after"] = now + float(self.cfg.get("retry_backoff_seconds", 20))
        st["updated_at"] = now
        self.logger.warning("事件 %s: %s（稍后重试）", st.get("key"), message)
        self._save_state()
        return False

    def _idem(self, ev: dict, suffix: str) -> str:
        return f"{ev['day']}-{ev['time']}-{ev['kind']}-{suffix}"[:50]

    def _send(self, ev: dict, card: dict, idem: str) -> None:
        if self.dry_run:
            self.logger.info(
                "[DRY-RUN] 不实际发送卡片：template=%s title=%s",
                card["header"]["template"],
                card["header"]["title"]["content"],
            )
            return
        self.client.send_card(card, idem)

    def _handle_pre(self, ev: dict, st: dict, now: float, cutoff: float) -> bool:
        try:
            status = self._query_status(ev, now)
        except Exception as exc:  # noqa: BLE001
            return self._fail(st, now, f"查询考勤失败: {exc}")
        if status is None:
            self.logger.info("%s 在考勤结果中已不存在（班次可能变更），停止提醒", ev["key"])
            return self._finish(st, now, "stopped", "event_not_found")
        st["last_result"] = status
        st["last_query_at"] = now
        if status in CLOCKED_RESULTS or status == NO_NEED_CHECK:
            self.logger.info("事件 %s 状态为 %s，无需提醒", ev["key"], status)
            action = f"already_clocked:{status}" if status in CLOCKED_RESULTS else "no_need_check"
            return self._finish(st, now, "done", action)
        card = build_card(self.cfg, self.tz, ev, now, "green", status)
        try:
            self._send(ev, card, self._idem(ev, "pre"))
        except Exception as exc:  # noqa: BLE001
            return self._fail(st, now, f"发送绿色卡片失败: {exc}")
        st["phase"] = "pre_done"
        st["green_count"] = int(st.get("green_count") or 0) + 1
        st["last_action"] = "green_pre"
        st["updated_at"] = now
        st["retry_after"] = 0
        self.logger.info(
            "事件 %s（%s %s）打卡前提醒：绿色卡片已发送",
            ev["key"],
            KIND_LABEL[ev["kind"]],
            fmt_hm(ev["time"], self.tz),
        )
        self._save_state()
        return True

    def _handle_overdue(self, ev: dict, st: dict, now: float, cutoff: float) -> bool:
        try:
            status = self._query_status(ev, now)
        except Exception as exc:  # noqa: BLE001
            return self._fail(st, now, f"查询考勤失败: {exc}")
        if status is None:
            self.logger.info("%s 在考勤结果中已不存在（班次可能变更），停止提醒", ev["key"])
            return self._finish(st, now, "stopped", "event_not_found")
        st["last_result"] = status
        st["last_query_at"] = now
        if status in CLOCKED_RESULTS or status == NO_NEED_CHECK:
            self.logger.info("事件 %s 状态为 %s，停止提醒", ev["key"], status)
            action = f"clocked:{status}" if status in CLOCKED_RESULTS else "no_need_check"
            return self._finish(st, now, "done", action)

        count = int(st.get("red_count") or 0) + 1
        overdue_minutes = max(0, int((now - ev["time"]) // 60))
        card = build_card(
            self.cfg, self.tz, ev, now, "red", status,
            red_count=count, overdue_minutes=overdue_minutes,
        )
        try:
            self._send(ev, card, self._idem(ev, "overdue"))
        except Exception as exc:  # noqa: BLE001
            return self._fail(st, now, f"发送红色卡片失败: {exc}")

        st["red_count"] = count
        st["updated_at"] = now
        st["retry_after"] = 0
        nxt = next_slot(ev["time"], self.step, now)
        st["next_followup_at"] = nxt
        if nxt >= cutoff:
            st["phase"] = "stopped"
            st["last_action"] = "red_overdue_then_stop"
        else:
            st["phase"] = "tracking"
            st["last_action"] = "red_overdue"
        self.logger.info(
            "事件 %s 超时未打卡：第 %d 次红色卡片已发送（状态 %s，下次查询 %s）",
            ev["key"],
            count,
            status,
            "已达停止时间" if nxt >= cutoff else fmt_dt(nxt, self.tz, "%H:%M:%S"),
        )
        self._save_state()
        return True

    def _handle_followup(self, ev: dict, st: dict, now: float, cutoff: float) -> bool:
        try:
            status = self._query_status(ev, now)
        except Exception as exc:  # noqa: BLE001
            return self._fail(st, now, f"查询考勤失败: {exc}")
        if status is None:
            self.logger.info("%s 在考勤结果中已不存在（班次可能变更），停止提醒", ev["key"])
            return self._finish(st, now, "stopped", "event_not_found")
        st["last_result"] = status
        st["last_query_at"] = now
        if status in CLOCKED_RESULTS or status == NO_NEED_CHECK:
            self.logger.info("事件 %s 状态为 %s，停止提醒", ev["key"], status)
            action = f"clocked:{status}" if status in CLOCKED_RESULTS else "no_need_check"
            return self._finish(st, now, "done", action)

        due_slot = int(float(st.get("next_followup_at") or now))
        slot_index = max(1, int(round((due_slot - ev["time"]) / self.step)))
        count = int(st.get("red_count") or 0) + 1
        overdue_minutes = max(0, int((now - ev["time"]) // 60))
        card = build_card(
            self.cfg, self.tz, ev, now, "red", status,
            red_count=count, overdue_minutes=overdue_minutes,
        )
        try:
            self._send(ev, card, self._idem(ev, f"f{slot_index}"))
        except Exception as exc:  # noqa: BLE001
            return self._fail(st, now, f"发送红色卡片失败: {exc}")

        st["red_count"] = count
        st["updated_at"] = now
        st["retry_after"] = 0
        nxt = next_slot(ev["time"], self.step, now)
        st["next_followup_at"] = nxt
        if nxt >= cutoff:
            st["phase"] = "stopped"
            st["last_action"] = "red_followup_then_stop"
        else:
            st["phase"] = "tracking"
            st["last_action"] = "red_followup"
        self.logger.info(
            "事件 %s 持续未打卡：第 %d 次红色卡片已发送（状态 %s，下次查询 %s）",
            ev["key"],
            count,
            status,
            "已达停止时间" if nxt >= cutoff else fmt_dt(nxt, self.tz, "%H:%M:%S"),
        )
        self._save_state()
        return True

    # ---- 单个事件状态机 ------------------------------------------------ #
    def _process_event(self, ev: dict, now: float) -> bool:
        st = self.state["events"].get(ev["key"])
        if st is None:
            st = {
                "key": ev["key"],
                "day": ev["day"],
                "time": ev["time"],
                "kind": ev["kind"],
                "segment": ev["segment"],
                "phase": "pending",
                "green_count": 0,
                "red_count": 0,
                "next_followup_at": 0,
                "retry_after": 0,
                "last_result": "",
                "last_action": "",
                "created_at": now,
                "updated_at": now,
            }
            self.state["events"][ev["key"]] = st
            # 新打卡点一创建就落盘，GUI 的“今日打卡安排”才能看到尚未到点的后续打卡
            self._save_state()
        if st["phase"] in TERMINAL_PHASES:
            return False
        if now < float(st.get("retry_after") or 0):
            return False

        T = int(ev["time"])
        cutoff = self._cutoff(ev)
        phase = st["phase"]

        if phase == "pending":
            if now < T - self.lead:
                return False
            if now >= cutoff:
                return self._finish(st, now, "stopped", "cutoff_before_start")
            if now < T:
                return self._handle_pre(ev, st, now, cutoff)
            if now < T + self.overdue:
                return False
            if now <= T + self.overdue + self.grace:
                return self._handle_overdue(ev, st, now, cutoff)
            self.logger.info("事件 %s 的提醒窗口已过（脚本启动较晚），跳过", ev["key"])
            return self._finish(st, now, "skipped", "missed_window")

        if phase == "pre_done":
            if now >= cutoff:
                return self._finish(st, now, "stopped", "cutoff")
            if now < T + self.overdue:
                return False
            if now > T + self.overdue + self.grace:
                return self._finish(st, now, "skipped", "missed_overdue_window")
            return self._handle_overdue(ev, st, now, cutoff)

        if phase == "tracking":
            if now >= cutoff:
                return self._finish(st, now, "stopped", "cutoff")
            nxt_due = float(st.get("next_followup_at") or 0)
            if nxt_due <= 0 or nxt_due >= cutoff:
                return self._finish(st, now, "stopped", "cutoff")
            if now < nxt_due:
                return False
            return self._handle_followup(ev, st, now, cutoff)

        self.logger.warning("事件 %s 处于未知阶段 %r，跳过", ev["key"], phase)
        return self._finish(st, now, "skipped", "unknown_phase")

    # ---- 主循环的一轮 -------------------------------------------------- #
    def tick(self, now: Optional[float] = None) -> None:
        now = self.now_fn() if now is None else float(now)
        today = day_int_from_epoch(now, self.tz)
        try:
            self._refresh_schedule(now, today)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("刷新考勤安排失败: %s", exc)
        self._purge(now, today)
        for ev in list(self.events_today):
            try:
                self._process_event(ev, now)
            except Exception:  # noqa: BLE001
                self.logger.exception("处理事件 %s 时出现异常", ev.get("key"))


# --------------------------------------------------------------------------- #
# 配置 / 日志 / 入口
# --------------------------------------------------------------------------- #
def load_config(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not cfg.get("employee_id"):
        raise SystemExit("config.json 缺少 employee_id")
    if not cfg.get("receive_open_id"):
        raise SystemExit("config.json 缺少 receive_open_id")
    return cfg


def setup_logging(log_dir: Path, verbose: bool = False) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("reminder")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers.clear()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler = logging.handlers.TimedRotatingFileHandler(
        str(log_dir / "attendance_reminder.log"),
        when="midnight",
        backupCount=14,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    if sys.stdout is not None:
        stream = logging.StreamHandler(sys.stdout)
        stream.setFormatter(fmt)
        logger.addHandler(stream)
    logger.addHandler(file_handler)
    logger.propagate = False
    return logger


def main(argv: Optional[list[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass

    parser = argparse.ArgumentParser(description="本地考勤打卡提醒（飞书）")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="配置文件路径")
    parser.add_argument("--once", action="store_true", help="只执行一轮检查后退出")
    parser.add_argument("--dry-run", action="store_true", help="不实际发送卡片，只写日志")
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    args = parser.parse_args(argv)

    logger = setup_logging(BASE_DIR / "logs", verbose=args.verbose)
    config_path = Path(args.config).resolve()
    try:
        cfg = load_config(config_path)
    except SystemExit as exc:
        logger.error("配置校验失败：%s（配置文件：%s）", exc, config_path)
        return 2
    except Exception as exc:  # noqa: BLE001
        logger.error("读取配置失败：%s（配置文件：%s）", exc, config_path)
        return 2
    state_name = "state.dryrun.json" if args.dry_run else "state.json"
    state_path = BASE_DIR / state_name
    if not acquire_service_instance_lock(state_path):
        logger.error(
            "检测到已有提醒服务在运行（状态文件 %s），本次不重复启动。", state_path
        )
        return 3
    try:
        client = FeishuClient(cfg, logger)
    except Exception as exc:  # noqa: BLE001
        logger.error("初始化 lark-cli 失败: %s", exc)
        return 2

    engine = ReminderEngine(
        cfg,
        client,
        state_path=state_path,
        dry_run=args.dry_run,
        logger=logger,
    )
    logger.info(
        "考勤提醒启动：员工=%s 接收人=%s 模式=%s",
        cfg.get("employee_id"),
        cfg.get("receive_open_id"),
        "DRY-RUN" if args.dry_run else "正式",
    )

    if args.once:
        engine.tick()
        return 0

    tick_seconds = float(cfg.get("tick_seconds", 10))
    while True:
        started = time.time()
        try:
            engine.tick()
        except Exception:  # noqa: BLE001
            logger.exception("本轮检查异常")
        elapsed = time.time() - started
        time.sleep(max(0.5, tick_seconds - elapsed))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("已停止")
        sys.exit(0)
