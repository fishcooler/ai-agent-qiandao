#!/usr/bin/env python3
"""AI 签到助手：Windows WebView2 高保真桌面入口。"""
from __future__ import annotations

import os
import runpy
import sys


def _run_adapter_worker() -> None:
    """给无控制台子进程提供日志文件，避免 windowed 模式 stdout=None。"""
    target = sys.argv[2]
    sys.argv = [target] + sys.argv[3:]
    log_path = os.environ.get("CHECKIN_WORKER_LOG")
    stream = open(log_path or os.devnull, "w", encoding="utf-8", errors="replace")
    sys.stdout = stream
    sys.stderr = stream
    try:
        runpy.run_path(target, run_name="__main__")
    finally:
        stream.flush()


if getattr(sys, "frozen", False) and len(sys.argv) > 2 and sys.argv[1] == "--run-adapter":
    _run_adapter_worker()
    raise SystemExit(0)

import base64
import json
import logging
import re
import subprocess
import threading
import time
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path

import webview
from PIL import Image
import pystray

from engine import APP_NAME, DATA_DIR, LOG_DIR, ROOT, STATE_FILE, TOOL_INFO, CheckinEngine, result_text

VERSION = "1.3.3"
GOOD = {"CLAIMED", "OK", "ALREADY", "DRY_RUN"}
PENDING = {"AUTH_REJECTED", "AUTH_ERROR", "NO_AUTH"}
SKIPPED = {"INACTIVE", "NO_ACTIVITY", "SKIPPED", "RISK_BLOCKED",
           "UPGRADE_REQUIRED", "ACCOUNT_RESTRICTED"}
_ICON_CACHE: dict[str, tuple[int, str]] = {}
_ICON_LOCK = threading.Lock()
LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    filename=str(LOG_DIR / "app.log"), level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s", encoding="utf-8",
)
log = logging.getLogger("app")


def _public_result(row: dict) -> str:
    last = row.get("last") or {}
    if last.get("date") != datetime.now().strftime("%Y-%m-%d"):
        return ""
    result = last.get("result") or ""
    if result == "OK" and any(word in str(last.get("report", "")) for word in ("已签到", "无需重复")):
        return "ALREADY"
    return result


def _completed_days() -> dict[str, str]:
    """从真实日志恢复每天的签到状态：full=全部完成，partial=运行过但未全部成功。"""
    days: dict[str, str] = {}
    if not LOG_DIR.exists():
        return days
    for path in LOG_DIR.glob("checkin-*.log"):
        match = re.fullmatch(r"checkin-(\d{8})\.log", path.name)
        if not match:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        summaries = [tuple(map(int, item)) for item in re.findall(
            r"结束：(\d+) 正常 / (\d+) 待登录 / (\d+) 跳过 / (\d+) 失败", text)]
        if not summaries:
            continue
        # 一天可能补跑多次（例如 12/23 早上 7 成功、晚上单独重试豆包失败）。
        # 不能只看最后一次，否则早上真实成功会被晚上的单平台重试覆盖。
        full = any(ok >= 5 and pending == 0 and failed == 0 and skipped == 0
                   for ok, pending, skipped, failed in summaries)
        ran = any(ok > 0 for ok, _pending, _skipped, _failed in summaries)
        if full:
            days[datetime.strptime(match.group(1), "%Y%m%d").strftime("%Y-%m-%d")] = "full"
        elif ran:
            days[datetime.strptime(match.group(1), "%Y%m%d").strftime("%Y-%m-%d")] = "partial"
    return days


def _streaks(days: set[str]) -> tuple[int, int]:
    if not days:
        return 0, 0
    parsed = sorted(datetime.strptime(value, "%Y-%m-%d").date() for value in days)
    longest = current = 1
    for previous, day in zip(parsed, parsed[1:]):
        current = current + 1 if day - previous == timedelta(days=1) else 1
        longest = max(longest, current)
    today = datetime.now().date()
    cursor = today if today in parsed else today - timedelta(days=1)
    streak = 0
    values = set(parsed)
    while cursor in values:
        streak += 1
        cursor -= timedelta(days=1)
    return streak, longest


def _weekly_rate() -> float:
    totals = [0, 0]
    cutoff = datetime.now().date() - timedelta(days=6)
    for path in LOG_DIR.glob("checkin-*.log"):
        match = re.fullmatch(r"checkin-(\d{8})\.log", path.name)
        if not match:
            continue
        day = datetime.strptime(match.group(1), "%Y%m%d").date()
        if day < cutoff:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for ok, pending, skipped, failed in re.findall(
                r"结束：(\d+) 正常 / (\d+) 待登录 / (\d+) 跳过 / (\d+) 失败", text):
            good = int(ok)
            total = good + int(pending) + int(skipped) + int(failed)
            totals[0] += good
            totals[1] += total
    return round(totals[0] * 100 / totals[1], 1) if totals[1] else 0.0


def _report_points(report: str, fallback: int) -> int:
    """从适配器报告里取本次实际到账积分；取不到才用工具配置的每日上限。"""
    text = str(report or "")
    patterns = (
        # 先取主签到奖励，避免把“领旅行礼物 +6 积分”之类的附带奖励当成日签到积分。
        r"成功领取\s*(\d+(?:\.\d+)?)\s*积分",
        r"签到成功[，,：:\s]*积分\s*[+＋]\s*(\d+(?:\.\d+)?)",
        r"每日签到成功\s*[+＋]\s*(\d+(?:\.\d+)?)\s*积分",
        r"每日签到有礼\s*[+＋]\s*(\d+(?:\.\d+)?)",
        r"今日奖励\s*(\d+(?:\.\d+)?)\s*积分",
        r"已领取[（(]?\s*(\d+(?:\.\d+)?)\s*积分",
        r"领取\s*(\d+(?:\.\d+)?)\s*积分",
        r"每日可领\s*(\d+(?:\.\d+)?)\s*积分",
        r"奖励\s*(\d+(?:\.\d+)?)\s*积分",
        r"积分\s*[+＋]\s*(\d+(?:\.\d+)?)",
        r"\+\s*(\d+(?:\.\d+)?)\s*积分",
        r"(\d+(?:\.\d+)?)\s*积分",
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            value = float(match.group(1))
            return int(value) if value.is_integer() else value
    return int(fallback or 0)


def _desktop_icon(exe: str) -> str:
    """读取客户端自带的桌面图标，按程序路径与修改时间缓存为 PNG data URI。"""
    if not exe:
        return ""
    path = Path(exe)
    try:
        stamp = path.stat().st_mtime_ns
    except OSError:
        return ""
    key = str(path).casefold()
    with _ICON_LOCK:
        cached = _ICON_CACHE.get(key)
    if cached and cached[0] == stamp:
        return cached[1]
    uri = ""
    icon = bitmap = stream = None
    try:
        import clr
        clr.AddReference("System.Drawing")
        from System.Drawing import Icon
        from System.Drawing.Imaging import ImageFormat
        from System.IO import MemoryStream
        icon = Icon.ExtractAssociatedIcon(str(path))
        if icon is not None:
            bitmap = icon.ToBitmap()
            stream = MemoryStream()
            bitmap.Save(stream, ImageFormat.Png)
            uri = "data:image/png;base64," + base64.b64encode(bytes(stream.ToArray())).decode("ascii")
    except Exception as exc:
        log.debug("读取客户端图标失败：%s (%s)", path, exc)
    finally:
        for item in (stream, bitmap, icon):
            if item is not None:
                try:
                    item.Dispose()
                except Exception:
                    pass
    with _ICON_LOCK:
        _ICON_CACHE[key] = (stamp, uri)
    return uri


class DesktopApi:
    """暴露给本地 WebView 的窄接口；不接收命令、路径或任意代码。"""

    def __init__(self, app: "CheckinApp"):
        # 必须以私有属性保存，否则 pywebview 会在页面加载时递归遍历
        # app.window.native.AccessibilityObject...，导致 WebView2 卡死。
        self._app = app

    def get_dashboard(self) -> dict:
        return self._app.dashboard()

    def run_checkin(self, names=None) -> dict:
        if names is not None:
            if not isinstance(names, list) or any(name not in TOOL_INFO for name in names):
                return {"ok": False, "message": "工具参数无效"}
        return {"ok": self._app.start_run(names, "manual")}

    def scan_tools(self) -> dict:
        self._app.start_scan()
        return {"ok": True}

    def open_tool(self, name: str) -> dict:
        if name not in TOOL_INFO:
            return {"ok": False, "message": "未知工具"}
        row = self._app.engine.tools.get(name) or {}
        exe = row.get("exe")
        if not exe or not Path(exe).is_file():
            return {"ok": False, "message": "未找到客户端，请先安装或打开客户端"}
        subprocess.Popen([exe], cwd=str(Path(exe).parent), close_fds=True)
        return {"ok": True}

    def set_tool_enabled(self, name: str, enabled: bool) -> dict:
        if name not in TOOL_INFO:
            return {"ok": False}
        settings = dict(self._app.engine.settings)
        settings["tools"] = dict(settings.get("tools") or {})
        settings["tools"][name] = bool(enabled)
        self._app.engine.save_settings(settings)
        self._app.push_dashboard()
        return {"ok": True}

    def save_auto(self, values: dict) -> dict:
        if not isinstance(values, dict):
            return {"ok": False, "message": "设置格式无效"}
        settings = dict(self._app.engine.settings)
        value = str(values.get("time", "10:00"))
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
            return {"ok": False, "message": "时间格式应为 HH:MM"}
        settings["time"] = value
        settings["auto_enabled"] = bool(values.get("auto_enabled", True))
        settings["startup"] = bool(values.get("startup", True))
        settings["retry"] = bool(values.get("retry", True))
        self._app.engine.save_settings(settings)
        try:
            self._app.engine.set_startup(settings["startup"])
        except OSError as exc:
            log.warning("设置开机启动失败：%s", exc)
            return {"ok": False, "message": "开机启动项写入失败，其它设置已保存"}
        self._app.push_dashboard()
        return {"ok": True, "message": "自动任务已保存"}

    def get_logs(self) -> dict:
        return {"lines": self._app.recent_logs()}

    def open_log_folder(self) -> dict:
        subprocess.Popen(["explorer", str(LOG_DIR)], close_fds=True)
        return {"ok": True}

    def hide_window(self) -> None:
        self._app.hide_to_tray()

    def quit_app(self) -> None:
        self._app.quit_app()


class CheckinApp:
    def __init__(self, minimized: bool = False):
        self.window = None
        self.tray = None
        self.tray_thread = None
        self.closing = False
        self.first_hide = True
        self.scanning = False
        self.started_minimized = minimized
        self._push_lock = threading.Lock()
        self._push_event = threading.Event()
        self._ui_ready = threading.Event()
        self._initial_scan_started = False
        self.engine = CheckinEngine(self._on_engine_event)
        self.api = DesktopApi(self)
        self._push_thread = threading.Thread(target=self._push_loop, daemon=True, name="dashboard-push")
        self._push_thread.start()
        try:
            image = Image.open(ROOT / "assets" / "icon.png").convert("RGBA")
        except Exception:
            image = Image.new("RGBA", (64, 64), "#6366F1")
        self.tray_image = image

    def _on_engine_event(self, event: str, payload) -> None:
        log.info("engine %s %s", event, payload)
        if event == "checkin_finished" and self.tray:
            ok = payload.get("ok", 0)
            pending = payload.get("pending", 0)
            failed = payload.get("failed", 0)
            message = f"{ok} 个正常，{pending} 个待登录，{failed} 个失败"
            try:
                self.tray.notify(message, APP_NAME)
            except Exception:
                pass
        self.push_dashboard()

    def push_dashboard(self) -> None:
        """排队推送界面数据；绝不在 JS API 回调线程里同步调用 evaluate_js。"""
        if not self.window or self.closing:
            return
        self._push_event.set()

    def _ui_loaded(self) -> bool:
        if not self._ui_ready.is_set():
            return False
        ready = getattr(self.window.events, "_pywebviewready", None) if self.window else None
        return ready is None or ready.is_set()

    def _push_loop(self) -> None:
        while not self.closing:
            self._push_event.wait(0.5)
            if not self._push_event.is_set():
                continue
            # 页面未就绪时保留事件，loaded 后会立即重试。
            if not self._ui_loaded():
                time.sleep(0.1)
                continue
            self._push_event.clear()
            # 让当前 JS API 回调先返回，避免 UI 线程等待自身。
            time.sleep(0.03)
            self._push_now()

    def _push_now(self) -> None:
        if not self.window or self.closing:
            return
        try:
            data = json.dumps(self.dashboard(), ensure_ascii=False).replace("</", "<\\/")
            with self._push_lock:
                if self._ui_loaded():
                    self.window.evaluate_js(
                        f"window.onBackendData && window.onBackendData({data})")
        except Exception as exc:
            log.debug("界面推送失败：%s", exc)

    def _on_loaded(self) -> None:
        """页面就绪后再启动首次扫描，不能在 webview.start 前同步 eval。"""
        if self.closing:
            return
        self._ui_ready.set()
        self.push_dashboard()
        if not self._initial_scan_started:
            self._initial_scan_started = True
            self.start_scan()

    def _startup_fallback(self) -> None:
        # 极少数情况下 loaded 事件不触发，仍要保证首次扫描和托盘功能可用。
        time.sleep(3)
        if not self.closing and not self._initial_scan_started:
            self._on_loaded()

    def dashboard(self) -> dict:
        tools = []
        for name, info in TOOL_INFO.items():
            row = dict(self.engine.tools.get(name) or {})
            last = dict(row.get("last") or {})
            available = bool(row.get("available"))
            enabled = bool(self.engine.settings.get("tools", {}).get(name, True))
            result = _public_result(row) if available else ""
            if not available:
                display = "扫描中" if self.scanning else (
                    "未安装" if not row.get("installed") else "未就绪")
            else:
                display = result_text(result) if result else "待签到"
            points = (_report_points(last.get("report"), info.get("daily_points", 0))
                      if result in GOOD else 0)
            tools.append({
                "name": name, "label": info["label"], "reward": info["reward"],
                "short_reward": info.get("short_reward", info["reward"]),
                "daily_points": info.get("daily_points", 0),
                "installed": bool(row.get("installed")), "auth_found": bool(row.get("auth_found")),
                "available": available, "has_exe": bool(row.get("exe")),
                "icon": _desktop_icon(str(row.get("exe") or "")),
                "result": result, "display": display,
                "points": points,
                "report": str(last.get("report") or ""), "at": str(last.get("at") or ""),
                "enabled": enabled, "active": enabled and available,
            })
        active = [tool for tool in tools if tool["active"]]
        good = sum(tool["result"] in GOOD for tool in active)
        pending = sum(tool["result"] in PENDING for tool in active)
        skipped = sum(tool["result"] in SKIPPED for tool in active)
        failed = sum(bool(tool["result"]) and tool["result"] not in GOOD
                     and tool["result"] not in PENDING and tool["result"] not in SKIPPED
                     for tool in active)
        total = len(active)
        unavailable = sum(tool["enabled"] and not tool["available"] for tool in tools)
        days = _completed_days()
        today = datetime.now().strftime("%Y-%m-%d")
        if good and good == total and pending == failed == skipped == 0:
            days[today] = "full"
        elif good and days.get(today) != "full":
            days[today] = "partial"
        streak, longest = _streaks(set(days))
        reward = sum(tool["points"] for tool in active if tool["result"] in GOOD)
        now = datetime.now()
        next_time = self.engine.settings.get("time", "10:00") if self.engine.settings.get("auto_enabled") else "--:--"
        recent = self.recent_logs(8)
        return {
            "version": VERSION, "app_name": APP_NAME,
            "user": os.environ.get("USERNAME") or "本机用户",
            "greeting": "早上好" if now.hour < 12 else ("下午好" if now.hour < 18 else "晚上好"),
            "tools": tools, "running": self.engine.is_running, "scanning": self.scanning,
            "good": good, "pending": pending, "failed": failed, "skipped": skipped,
            "total": total, "unavailable": unavailable,
            "percent": round(good * 100 / total) if total else 0,
            "streak": streak, "longest": longest, "weekly_rate": _weekly_rate(),
            "reward": reward, "next_time": next_time,
            "settings": {
                "time": self.engine.settings.get("time", "10:00"),
                "auto_enabled": bool(self.engine.settings.get("auto_enabled")),
                "startup": bool(self.engine.settings.get("startup")),
                "retry": bool(self.engine.settings.get("retry")),
                "retry_minutes": int(self.engine.settings.get("retry_minutes", 40)),
            },
            "day_status": days, "days": sorted(days), "recent": recent,
            "log_dir": str(LOG_DIR), "data_dir": str(DATA_DIR),
        }

    def recent_logs(self, limit: int = 120) -> list[str]:
        path = LOG_DIR / ("checkin-%s.log" % datetime.now().strftime("%Y%m%d"))
        if not path.exists():
            return []
        try:
            lines = [line.strip() for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
            return lines[-limit:][::-1]
        except OSError:
            return []

    def start_scan(self) -> None:
        if self.scanning:
            return
        self.scanning = True
        self.push_dashboard()

        def work():
            try:
                self.engine.scan_tools()
            except Exception:
                log.exception("扫描工具失败")
            finally:
                self.scanning = False
                self.push_dashboard()

        threading.Thread(target=work, daemon=True, name="scan-tools").start()

    def start_run(self, names=None, trigger: str = "manual") -> bool:
        if self.engine.is_running:
            return False

        def work():
            try:
                self.engine.run_checkin(names, trigger)
            except Exception:
                log.exception("签到失败")
            finally:
                self.push_dashboard()

        threading.Thread(target=work, daemon=True, name="checkin").start()
        self.push_dashboard()
        return True

    def auto_loop(self) -> None:
        # 保留内核的晚到补跑、每日一次及失败重试语义。
        time.sleep(2)
        while not self.closing:
            try:
                trigger = self.engine.should_auto_run()
                if trigger and not self.engine.is_running and not self.scanning:
                    self.start_run(None, trigger)
            except Exception:
                log.exception("定时任务异常")
            time.sleep(15)

    def _ensure_tray(self) -> None:
        if self.tray:
            return
        menu = pystray.Menu(
            pystray.MenuItem("打开 AI 签到助手", self._tray_open, default=True),
            pystray.MenuItem("立即签到", self._tray_checkin),
            pystray.MenuItem("退出", self._tray_quit),
        )
        self.tray = pystray.Icon("ai-checkin-helper", self.tray_image, APP_NAME, menu)
        self.tray_thread = threading.Thread(target=self.tray.run, daemon=True, name="tray")
        self.tray_thread.start()

    def _tray_open(self, _icon=None, _item=None) -> None:
        if self.window:
            self.window.show()
            self.window.restore()

    def _tray_checkin(self, _icon=None, _item=None) -> None:
        self.start_run(None, "manual")

    def _tray_quit(self, _icon=None, _item=None) -> None:
        self.quit_app()

    def hide_to_tray(self) -> None:
        self._ensure_tray()
        if self.window:
            self.window.hide()
        if self.first_hide and self.tray:
            self.first_hide = False
            try:
                self.tray.notify("助手仍在托盘运行，自动签到不受影响。右键图标可退出。", APP_NAME)
            except Exception:
                pass

    def on_closing(self) -> bool:
        if self.closing:
            return True
        self.hide_to_tray()
        return False  # pywebview：False 表示取消关闭。

    def quit_app(self) -> None:
        self.closing = True
        self._push_event.set()
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                pass
        if self.window:
            self.window.destroy()

    def run(self) -> None:
        self.window = webview.create_window(
            APP_NAME, url=str(ROOT / "ui" / "index.html"), js_api=self.api,
            width=1280, height=860, min_size=(1080, 720), resizable=True,
            hidden=self.started_minimized, background_color="#F3F5FB",
            text_select=False, zoomable=False,
        )
        self.window.events.closing += self.on_closing
        self.window.events.loaded += self._on_loaded
        self._ensure_tray()
        threading.Thread(target=self.auto_loop, daemon=True, name="auto-loop").start()
        threading.Thread(target=self._startup_fallback, daemon=True, name="startup-fallback").start()
        try:
            webview.start(gui="edgechromium", debug=False, http_server=False)
        except Exception:
            log.exception("WebView2 启动失败")
            raise


def main() -> None:
    import multiprocessing
    multiprocessing.freeze_support()
    mutex = None
    if os.name == "nt":
        import ctypes
        mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\AICheckinHelper-7D7D9D5A")
        if ctypes.windll.kernel32.GetLastError() == 183:
            if "--minimized" not in sys.argv:
                ctypes.windll.user32.MessageBoxW(None, "AI 签到助手已经在运行，请从右下角托盘打开。", APP_NAME, 0x40)
            return
    try:
        CheckinApp(minimized="--minimized" in sys.argv).run()
    finally:
        if mutex:
            ctypes.windll.kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    main()
