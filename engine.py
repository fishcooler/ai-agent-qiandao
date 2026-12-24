#!/usr/bin/env python3
"""AI 签到助手的扫描、签到、状态与定时任务核心。

界面只与本模块交互。所有账号凭据仍由原来的适配器在本机内存中处理，
本模块只保存安装状态、签到结果和不敏感的设置。
"""

from __future__ import annotations

import copy
import glob
import json
import os
import re
import sys
import threading
import time
import winreg
from datetime import datetime
from pathlib import Path


APP_NAME = "AI签到助手"
ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
CORE_DIR = ROOT / "core"
NODE_EXE = ROOT / "runtime" / "node.exe"
DATA_DIR = Path(os.environ.get("AI_CHECKIN_DATA_DIR") or (
    Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "AICheckinHelper"
))
SETTINGS_FILE = DATA_DIR / "settings.json"
STATE_FILE = DATA_DIR / "state.json"
LOG_DIR = DATA_DIR / "logs"

sys.path.insert(0, str(CORE_DIR))
import checkin  # noqa: E402
import wake  # noqa: E402

checkin.LOG_DIR = str(LOG_DIR)
checkin.CONFIG = str(CORE_DIR / "config.json")
if NODE_EXE.exists():
    os.environ["CHECKIN_NODE"] = str(NODE_EXE)
    # 部分上游适配器直接调用 "node"，因此子进程 PATH 也必须包含内置运行时。
    os.environ["PATH"] = str(NODE_EXE.parent) + os.pathsep + os.environ.get("PATH", "")


TOOL_INFO = {
    "workbuddy": {"label": "腾讯 WorkBuddy", "reward": "每日 100 积分及成长奖励",
                  "short_reward": "100 积分/天", "daily_points": 100, "aliases": ("workbuddy",)},
    "dumate": {"label": "百度搭子 DuMate", "reward": "每日 500 积分",
               "short_reward": "500 积分/天", "daily_points": 500,
               "aliases": ("dumate", "百度搭子", "杜搭子")},
    "trae": {"label": "字节 Trae CN", "reward": "会员 150 积分/天，非会员 50 积分/天",
             "short_reward": "150 / 50 积分/天", "daily_points": 150,
             "aliases": ("trae cn",)},
    "codearts": {"label": "华为 CodeArts Agent", "reward": "非会员每日 50 积分",
                 "short_reward": "50 积分/天", "daily_points": 50,
                 "aliases": ("codearts agent", "码道")},
    "loomy": {"label": "讯飞 Loomy", "reward": "每日 5000 积分",
              "short_reward": "5000 积分/天", "daily_points": 5000, "aliases": ("loomy",)},
    "doubao": {"label": "豆包桌面", "reward": "每日 200 积分",
               "short_reward": "200 积分/天", "daily_points": 200, "aliases": ("doubao", "豆包")},
    "officeace": {"label": "华为 OfficeAce 果办", "reward": "每日 50 积分",
                  "short_reward": "50 积分/天", "daily_points": 50, "aliases": ("officeace", "果办")},
    "teleagent": {"label": "电信 TeleAgent", "reward": "每日 100 积分",
                  "short_reward": "100 积分/天", "daily_points": 100,
                  "aliases": ("teleagent",), "requires_install": True},
    "raccoon": {"label": "商汤小浣熊", "reward": "每日 300 积分",
                "short_reward": "300 积分/天", "daily_points": 300,
                "aliases": ("raccoon", "小浣熊", "商汤小浣熊"), "requires_install": True},
    "scnet": {"label": "SCNet 计算服务", "reward": "每日 3000 万 Tokens",
              "short_reward": "3000 万 Tokens/天", "daily_points": 0,
              "aliases": ("scnet", "超算互联网", "计算服务"), "requires_install": True},
    "autoclaw": {"label": "AutoClaw", "reward": "启动客户端自动签到，奖励以客户端为准",
                 "short_reward": "客户端自动签到", "daily_points": 0,
                 "aliases": ("autoclaw", "auto claw"), "requires_install": True},
}

# 仅用于判断“是否发现登录数据”，不读取文件内容，更不能视为登录态有效。
AUTH_HINTS = {
    "workbuddy": (
        r"%USERPROFILE%\.workbuddy\auth\*.info",
        r"%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth\*.info",
    ),
    "dumate": (
        r"%APPDATA%\qianfan-desktop-app\app.json",
        r"%APPDATA%\qianfan-desktop-app\Cookies",
        r"%APPDATA%\qianfan-desktop-app\Default\Network\Cookies",
    ),
    "trae": (r"%APPDATA%\Trae CN\User\globalStorage\storage.json",),
    "codearts": (r"%APPDATA%\codearts-agent\User\globalStorage\state.vscdb",),
    "loomy": (r"%APPDATA%\Loomy\Local Storage\leveldb",),
    "doubao": (r"%LOCALAPPDATA%\Doubao\User Data\Default\Network\Cookies",),
    "officeace": (r"%USERPROFILE%\.office-claw\secure-config-nodejs",),
    "teleagent": (r"%USERPROFILE%\.local\share\TeleAgent\users\*\app-auth\token.json",),
    "raccoon": (r"%USERPROFILE%\.office-raccoon\agent\config\auth.json",),
    "scnet": (r"%APPDATA%\scnet-client\config.json",),
    "autoclaw": (r"%APPDATA%\AutoClaw-official\accounts\*\account-profile.json",),
}

EXTRA_EXES = {
    "workbuddy": (r"%LOCALAPPDATA%\Programs\WorkBuddy\versions\*\WorkBuddy-app.exe",),
    "dumate": (r"%LOCALAPPDATA%\Programs\百度搭子\DuMate.exe",),
    "trae": (r"%ProgramFiles%\Trae CN\Trae CN.exe",),
    "codearts": (r"%LOCALAPPDATA%\Programs\CodeArts Agent\codearts-agent.exe",),
    "loomy": (r"%LOCALAPPDATA%\Programs\Loomy\Loomy.exe",),
    "doubao": (r"%ProgramFiles%\Doubao\Application\Doubao.exe",),
    "officeace": (r"%ProgramFiles%\OfficeAce\OfficeAce.exe",),
    "teleagent": (r"%LOCALAPPDATA%\Programs\TeleAgent\TeleAgent.exe",),
    "raccoon": (
        r"%ProgramFiles%\@raccoonoffice-desktop\商汤小浣熊.exe",
        r"%LOCALAPPDATA%\Programs\@raccoonoffice-desktop\商汤小浣熊.exe",
    ),
    "scnet": (r"%ProgramFiles%\scnet-client\计算服务.exe",),
    "autoclaw": (r"%LOCALAPPDATA%\Programs\AutoClaw2\AutoClaw2.exe",),
}

GOOD_RESULTS = set(checkin.GOOD_RESULTS)
PENDING_RESULTS = {"AUTH_REJECTED", "AUTH_ERROR", "NO_AUTH"}
SKIPPED_RESULTS = set(checkin.SKIPPED_RESULTS)

DEFAULT_SETTINGS = {
    "auto_enabled": True,
    "time": "10:00",
    "startup": True,
    "retry": True,
    "retry_minutes": 40,
    "tools": {},
}


def _load_json(path: Path, fallback):
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        return value if isinstance(value, type(fallback)) else fallback
    except (OSError, ValueError, TypeError):
        return copy.deepcopy(fallback)


def _atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
    os.replace(temp, path)


def _expand(pattern: str) -> str:
    return os.path.expandvars(pattern)


def _first_existing(patterns) -> str:
    for pattern in patterns:
        expanded = _expand(pattern)
        hits = sorted(glob.glob(expanded), reverse=True) if "*" in expanded else [expanded]
        for hit in hits:
            if os.path.exists(hit):
                return os.path.abspath(hit)
    return ""


def _any_existing(patterns) -> bool:
    return bool(_first_existing(patterns))


def result_text(result: str) -> str:
    if result in {"CLAIMED", "OK"}:
        return "签到成功"
    if result == "ALREADY":
        return "今日已签"
    if result == "DRY_RUN":
        return "试运行成功"
    if result in PENDING_RESULTS:
        return "需要登录"
    if result in SKIPPED_RESULTS:
        if result == "RISK_BLOCKED":
            return "临时风控"
        if result == "UPGRADE_REQUIRED":
            return "需要升级客户端"
        if result == "ACCOUNT_RESTRICTED":
            return "账号异常"
        if result == "SKIPPED":
            return "暂时跳过"
        return "活动不可用"
    if result == "TIMEOUT":
        return "运行超时"
    return "签到失败"


class CheckinEngine:
    """线程安全的签到执行器；回调事件均由后台工作线程发出。"""

    def __init__(self, callback=None):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.callback = callback
        self.config = checkin.load_config()
        self.settings = self._load_settings()
        self.state = _load_json(STATE_FILE, {"tools": {}, "auto": {}})
        self.state.setdefault("tools", {})
        self.state.setdefault("auto", {})
        self.tools = {}
        self._run_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._scan_lock = threading.Lock()

    def _emit(self, event: str, payload) -> None:
        if self.callback:
            try:
                self.callback(event, payload)
            except Exception:
                pass

    def _load_settings(self):
        stored = _load_json(SETTINGS_FILE, DEFAULT_SETTINGS)
        merged = copy.deepcopy(DEFAULT_SETTINGS)
        merged.update({key: value for key, value in stored.items() if key != "tools"})
        merged["tools"] = stored.get("tools") if isinstance(stored.get("tools"), dict) else {}
        return merged

    def save_settings(self, settings) -> None:
        merged = copy.deepcopy(DEFAULT_SETTINGS)
        merged.update({key: value for key, value in settings.items() if key != "tools"})
        merged["tools"] = dict(settings.get("tools") or {})
        _atomic_json(SETTINGS_FILE, merged)
        self.settings = merged

    def _save_state(self) -> None:
        with self._state_lock:
            _atomic_json(STATE_FILE, self.state)

    @staticmethod
    def set_startup(enabled: bool) -> None:
        """写当前用户启动项，不需要管理员权限。"""
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                if getattr(sys, "frozen", False):
                    command = f'"{sys.executable}" --minimized'
                else:
                    pythonw = Path(sys.executable).with_name("pythonw.exe")
                    command = f'"{pythonw}" "{Path(__file__).resolve().parent / "app.py"}" --minimized'
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, command)
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass

    @staticmethod
    def _registry_candidates(name: str):
        """从卸载注册表补充非标准安装目录，只读取软件的公开安装信息。"""
        aliases = TOOL_INFO[name]["aliases"]
        expected = {
            "workbuddy": ("WorkBuddy.exe", "WorkBuddy-app.exe"),
            "dumate": ("DuMate.exe",), "trae": ("Trae CN.exe",),
            "codearts": ("codearts-agent.exe",), "loomy": ("Loomy.exe",),
            "doubao": ("Doubao.exe",), "officeace": ("OfficeAce.exe",),
            "teleagent": ("TeleAgent.exe",),
            "raccoon": ("商汤小浣熊.exe",),
            "scnet": ("计算服务.exe",),
            "autoclaw": ("AutoClaw2.exe",),
        }[name]
        uninstall = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
        seen = set()
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for view in (0, winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(hive, uninstall, 0, winreg.KEY_READ | view) as root:
                        for index in range(winreg.QueryInfoKey(root)[0]):
                            try:
                                subname = winreg.EnumKey(root, index)
                                with winreg.OpenKey(root, subname) as item:
                                    try:
                                        display = str(winreg.QueryValueEx(item, "DisplayName")[0])
                                    except OSError:
                                        continue
                                    if not any(alias in display.lower() for alias in aliases):
                                        continue
                                    values = {}
                                    for field in ("DisplayIcon", "InstallLocation"):
                                        try:
                                            values[field] = str(winreg.QueryValueEx(item, field)[0])
                                        except OSError:
                                            pass
                                    icon = values.get("DisplayIcon", "")
                                    quoted = re.match(r'^\s*"([^"]+)"', icon)
                                    if quoted:
                                        icon = quoted.group(1)
                                    else:
                                        icon = icon.split(",")[0].strip()
                                    if icon.lower().endswith(".exe") and icon not in seen:
                                        seen.add(icon)
                                        yield icon
                                    location = values.get("InstallLocation", "")
                                    for basename in expected:
                                        candidate = os.path.join(location, basename) if location else ""
                                        if candidate and candidate not in seen:
                                            seen.add(candidate)
                                            yield candidate
                            except OSError:
                                continue
                except OSError:
                    continue

    def scan_tools(self):
        with self._scan_lock:
            found = {}
            for name in TOOL_INFO:
                spec = wake.PLATFORMS.get(name) or {}
                candidates = [spec.get("exe", "")] + list(EXTRA_EXES.get(name, ()))
                exe = _first_existing(path for path in candidates if path)
                if not exe:
                    exe = _first_existing(self._registry_candidates(name))
                if exe:
                    # 让唤醒机制也使用本次实际扫描到的位置。
                    spec["exe"] = exe
                auth_found = _any_existing(AUTH_HINTS.get(name, ()))
                requires_install = bool(TOOL_INFO[name].get("requires_install"))
                row = {
                    "name": name,
                    "label": TOOL_INFO[name]["label"],
                    "reward": TOOL_INFO[name]["reward"],
                    "short_reward": TOOL_INFO[name].get("short_reward", TOOL_INFO[name]["reward"]),
                    "daily_points": TOOL_INFO[name].get("daily_points", 0),
                    "exe": exe,
                    "installed": bool(exe),
                    "auth_found": auth_found,
                    # TeleAgent 卸载后 token 仍可能残留；只有可执行文件存在才算可用，避免幽灵签到项。
                    "available": bool(exe) if requires_install else (bool(exe) or auth_found),
                    "requires_install": requires_install,
                    "auto_enabled": self.settings["tools"].get(name, True),
                }
                previous = self.state["tools"].get(name) or {}
                if previous.get("date") == datetime.now().strftime("%Y-%m-%d"):
                    row["last"] = previous
                found[name] = row
            self.tools = found
            self._emit("scan_finished", found)
            return found

    def available_names(self):
        return [name for name, row in self.tools.items() if row.get("available")]

    @property
    def is_running(self) -> bool:
        return self._run_lock.locked()

    def should_auto_run(self, now: datetime | None = None) -> str:
        now = now or datetime.now()
        if not self.settings.get("auto_enabled"):
            return ""
        try:
            hour, minute = map(int, self.settings.get("time", "10:00").split(":"))
            scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        except (ValueError, TypeError):
            return ""
        if now < scheduled:
            return ""
        auto = self.state["auto"]
        today = now.strftime("%Y-%m-%d")
        if auto.get("last_attempt") != today:
            return "auto"
        retry_at = float(auto.get("retry_at") or 0)
        if (self.settings.get("retry") and auto.get("retry_attempt") != today
                and retry_at > 0 and now.timestamp() >= retry_at):
            return "retry"
        return ""

    def run_checkin(self, names=None, trigger: str = "manual") -> bool:
        if not self._run_lock.acquire(blocking=False):
            self._emit("notice", "另一轮签到正在进行，请稍候。")
            return False
        started = datetime.now()
        today = started.strftime("%Y-%m-%d")
        try:
            if not self.tools:
                self.scan_tools()
            if names is None:
                names = [name for name in self.available_names()
                         if trigger == "manual" or self.settings["tools"].get(name, True)]
            else:
                requested = list(names)
                names = [name for name in requested if self.tools.get(name, {}).get("available")]
                if len(names) < len(requested):
                    missing = [TOOL_INFO.get(name, {}).get("label", name)
                               for name in requested if name not in names]
                    self._emit("notice", "以下工具未安装或不可用，已跳过：%s" % "、".join(missing))
            names = [name for name in names
                     if name in self.config["platforms"] and self.config["platforms"][name].get("enabled")]
            if trigger in {"auto", "retry"}:
                auto = self.state["auto"]
                auto["last_attempt"] = today
                if trigger == "retry":
                    auto["retry_attempt"] = today
                auto["retry_at"] = 0
                self._save_state()
            self._emit("checkin_started", {"names": names, "trigger": trigger})
            if not names:
                summary = {"ok": 0, "pending": 0, "skipped": 0, "failed": 0,
                           "total": 0, "trigger": trigger, "at": checkin.now()}
                self._emit("checkin_finished", summary)
                return True

            lines = ["", "=" * 64, "[%s] 开始%s签到（%d 个平台）" % (
                checkin.now(), "自动" if trigger in {"auto", "retry"} else "手动", len(names))]
            summary = {"ok": 0, "pending": 0, "skipped": 0, "failed": 0,
                       "total": len(names), "trigger": trigger, "at": checkin.now()}
            for name in names:
                spec = copy.deepcopy(self.config["platforms"][name])
                if not spec.get("enabled"):
                    continue
                spec.setdefault("env", {})
                if "CHECKIN_BASE_DIR" in spec["env"]:
                    spec["env"]["CHECKIN_BASE_DIR"] = str(LOG_DIR / "daily-auto-checkin")
                if name == "workbuddy":
                    spec["env"]["WORKBUDDY_ACCOUNTS_DIR"] = str(DATA_DIR / "workbuddy-accounts")
                    spec["env"]["WORKBUDDY_SIGNIN_LOG"] = str(LOG_DIR / "workbuddy-signin.log")
                self._emit("tool_started", {"name": name, "trigger": trigger})
                try:
                    row = checkin.run_with_wake(name, spec, checkin.run_platform(name, spec), lines)
                except Exception as exc:  # 单个适配器异常不影响其它平台
                    row = {"platform": name, "result": "ERROR",
                           "report": checkin.redact("%s: %s" % (type(exc).__name__, exc)),
                           "seconds": 0, "needs_attention": True}
                result = row.get("result", "ERROR")
                if result in PENDING_RESULTS:
                    summary["pending"] += 1
                    tag = "  ← 请打开客户端并登录"
                elif result in GOOD_RESULTS:
                    summary["ok"] += 1
                    tag = ""
                elif result in SKIPPED_RESULTS:
                    summary["skipped"] += 1
                    tag = ("  ← 平台临时风控，待官方恢复" if result == "RISK_BLOCKED"
                           else "  ← 请升级客户端后再试" if result == "UPGRADE_REQUIRED"
                           else "  ← 账号异常，请到官方客户端申诉" if result == "ACCOUNT_RESTRICTED"
                           else "  ← 活动不可用")
                else:
                    summary["failed"] += 1
                    tag = "  ← 失败"
                lines.append("[%s] %-10s %-13s %5.1fs  %s%s" % (
                    checkin.now(), name, result, row.get("seconds", 0), row.get("report", ""), tag))
                record = {"date": today, "at": checkin.now(), "result": result,
                          "report": row.get("report", ""), "trigger": trigger}
                self.state["tools"][name] = record
                self._save_state()
                if name in self.tools:
                    self.tools[name]["last"] = record
                self._emit("tool_finished", {"name": name, "row": row, "trigger": trigger})

            lines.append("[%s] 结束：%d 正常 / %d 待登录 / %d 跳过 / %d 失败" % (
                checkin.now(), summary["ok"], summary["pending"], summary["skipped"], summary["failed"]))
            checkin.write_log(lines)
            summary["at"] = checkin.now()
            summary["log"] = str(LOG_DIR / ("checkin-%s.log" % started.strftime("%Y%m%d")))
            if trigger in {"auto", "retry"}:
                auto = self.state["auto"]
                if summary["failed"] == 0 and summary["pending"] == 0:
                    auto["last_success"] = today
                    auto["retry_at"] = 0
                elif (summary["failed"] > 0 and self.settings.get("retry")
                      and trigger == "auto"):
                    auto["retry_at"] = time.time() + int(self.settings.get("retry_minutes", 40)) * 60
                self._save_state()
            self._emit("checkin_finished", summary)
            return summary["failed"] == 0
        except Exception as exc:
            self._emit("error", "签到运行异常：%s" % checkin.redact(str(exc)))
            return False
        finally:
            self._run_lock.release()
