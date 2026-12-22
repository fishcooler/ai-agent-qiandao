#!/usr/bin/env python3
"""按需唤醒客户端：只在签到因为「登录态失效」失败时，临时启动对应 IDE，
让它自己把凭据续期，签完再关掉。

三条铁律（避免伤到正在干活的你）：
  1. 客户端**已经在运行**就绝不关它 —— 只等一会儿让客户端自己续期，然后重试一次；
  2. 只关**本次自己启动的**进程（按启动前后 PID 差集判定，并校验镜像名，防 PID 复用误杀）；
  3. 先礼后兵：taskkill 不带 /F 发 WM_CLOSE，宽限期结束仍在才强杀。

用法（自测）：
  python wake.py --list                    # 各平台是否在跑、exe 是否存在
  python wake.py --test codearts           # 启一次、等凭据文件更新、再关掉
"""

import argparse
import ctypes
import ctypes.wintypes as wt
import glob
import json
import os
import subprocess
import sys
import time

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(argv, timeout=20):
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout,
                           creationflags=CREATE_NO_WINDOW)
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return -1, "", ""


def _tool(name):
    """系统工具用绝对路径，避免计划任务环境下 PATH 不同于交互式 shell 而找不到。"""
    path = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", name)
    return path if os.path.exists(path) else name


# ---- 进程枚举：直接调 Toolhelp32，不依赖 tasklist/PATH，计划任务环境下同样可靠 ----
_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE = ctypes.c_void_p(-1).value


class _PROCESSENTRY32(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)), ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
        ("szExeFile", ctypes.c_char * 260),
    ]


def list_processes():
    """返回 {镜像名小写: [pid, ...]}；失败抛 RuntimeError。"""
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snap == _INVALID_HANDLE:
        raise RuntimeError("CreateToolhelp32Snapshot 失败")
    result = {}
    try:
        entry = _PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(entry)
        ok = k32.Process32First(snap, ctypes.byref(entry))
        while ok:
            name = entry.szExeFile.decode("mbcs", "replace").lower()
            result.setdefault(name, []).append(int(entry.th32ProcessID))
            ok = k32.Process32Next(snap, ctypes.byref(entry))
    finally:
        k32.CloseHandle(snap)
    return result


def running_pids(images):
    """返回 {镜像名: [pid,...]}，镜像名大小写不敏感。"""
    table = list_processes()
    out = {}
    for image in images:
        key = image.lower()
        pids = table.get(key) or table.get(key + ".exe") or []
        out[image] = pids
    return out


def is_running(images):
    try:
        return any(running_pids(images).values())
    except RuntimeError:
        return False


def snapshot(images):
    try:
        return {pid for pids in running_pids(images).values() for pid in pids}
    except RuntimeError:
        return set()


def launch(exe, args=None):
    """启动客户端，返回 Popen（失败返回 None）。GUI 程序必须留在同一用户会话里。"""
    if not exe or not os.path.exists(exe):
        return None
    try:
        return subprocess.Popen([exe] + (args or []), close_fds=True,
                                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
    except OSError:
        return None


def wait_ready(ready_file, since_ts, settle_seconds=45, poll=3):
    """等到凭据文件被客户端重写（mtime > 启动时刻），或超时。返回是否等到。

    ready_file 支持 "*" 通配（同一客户端多账号/多 owner 目录时用，如 TeleAgent），
    命中的任一文件变新即算续期完成。
    """
    if not ready_file:
        time.sleep(settle_seconds)
        return False
    deadline = time.time() + settle_seconds
    wildcard = "*" in ready_file
    while time.time() < deadline:
        try:
            if wildcard:
                paths = glob.glob(ready_file)
            else:
                paths = [ready_file]
            for path in paths:
                try:
                    if os.path.getmtime(path) > since_ts - 1:
                        return True
                except OSError:
                    pass
        except OSError:
            pass
        time.sleep(poll)
    return False


def close(proc, images, before, grace=12, wait_spawn=20):
    """关掉本次启动的实例。

    不能用 Popen 的 returncode 判断死活：Electron 应用常会「拉起真正的主进程后自己退出」，
    父进程没了不代表应用没起来。所以一律按「启动前不存在的 PID」来认领，逐个关闭。
    """
    deadline = time.time() + wait_spawn
    spawned = set()
    while time.time() < deadline:
        spawned = snapshot(images) - before
        if spawned:
            break
        time.sleep(0.5)
    if not spawned:
        return "already_gone"

    # 第一轮：礼貌关闭（taskkill 不带 /F 时对 GUI 进程发 WM_CLOSE）
    for pid in sorted(spawned):
        _run([_tool("taskkill.exe"), "/PID", str(pid), "/T"], timeout=15)
    deadline = time.time() + grace
    while time.time() < deadline:
        if not (snapshot(images) - before):
            return "graceful"
        time.sleep(1)

    # 第二轮：宽限期过了还在，才强制结束（只针对本次启动的那批 PID）
    left = snapshot(images) - before
    for pid in sorted(left):
        _run([_tool("taskkill.exe"), "/PID", str(pid), "/F", "/T"], timeout=15)
    time.sleep(2)
    if snapshot(images) - before:
        return "still_running"
    return "forced"


def wake_cycle(spec, do_close=True):
    """执行一次「启动 → 等凭据更新 → （可选）关闭」，返回结果 dict（不含任何凭据）。"""
    images = spec.get("images") or []
    exe = os.path.expandvars(spec.get("exe") or "")
    ready_file = os.path.expandvars(spec.get("ready_file") or "")
    settle = int(spec.get("settle_seconds", 45))

    if is_running(images):
        return {"action": "already_running", "detail": "客户端已在运行，只等待其自行续期，不关闭"}
    if not exe or not os.path.exists(exe):
        return {"action": "missing_exe", "detail": "未找到客户端可执行文件：%s" % exe}

    before = snapshot(images)
    started_at = time.time()
    proc = launch(exe)
    if proc is None:
        return {"action": "launch_failed", "detail": "启动失败"}
    refreshed = wait_ready(ready_file, started_at, settle)
    detail = "已启动并等待凭据更新" if refreshed else "已启动，但 %ds 内未见凭据文件更新" % settle
    if do_close:
        how = close(proc, images, before)
        detail += "；已关闭（%s）" % {"graceful": "正常退出", "forced": "超时强制结束",
                                       "still_running": "仍在运行，请手动关闭",
                                       "already_gone": "未发现新进程"}.get(how, how)
    return {"action": "woken", "refreshed": refreshed, "detail": detail}


PLATFORMS = {
    "workbuddy": {
        "images": ["WorkBuddy", "WorkBuddy-app"],
        "exe": r"%LOCALAPPDATA%\Programs\WorkBuddy\WorkBuddy.exe",
        "ready_file": r"%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth\workbuddy-desktop.info",
        "settle_seconds": 60,
    },
    "trae": {
        "images": ["Trae CN"],
        "exe": r"%LOCALAPPDATA%\Programs\Trae CN\Trae CN.exe",
        "ready_file": r"%APPDATA%\Trae CN\User\globalStorage\storage.json",
        "settle_seconds": 60,
    },
    "dumate": {
        "images": ["DuMate"],
        "exe": r"%LOCALAPPDATA%\Programs\DuMate\DuMate.exe",
        "ready_file": r"%APPDATA%\qianfan-desktop-app\auth.json",
        "settle_seconds": 50,
    },
    "codearts": {
        "images": ["codearts-agent"],
        "exe": r"%ProgramFiles%\CodeArts Agent\codearts-agent.exe",
        "ready_file": r"%APPDATA%\codearts-agent\User\globalStorage\state.vscdb",
        "settle_seconds": 60,
    },
    "loomy": {
        "images": ["Loomy"],
        "exe": r"%ProgramFiles%\Loomy\Loomy.exe",
        "ready_file": r"%APPDATA%\Loomy\Local Storage\leveldb",
        "settle_seconds": 60,
    },
    "doubao": {
        "images": ["Doubao"],
        "exe": r"%LOCALAPPDATA%\Doubao\Application\Doubao.exe",
        "ready_file": r"%LOCALAPPDATA%\Doubao\User Data\Default\Network\Cookies",
        "settle_seconds": 50,
    },
    "officeace": {
        "images": ["OfficeAce", "OfficeAceServiceHost"],
        "exe": r"%LOCALAPPDATA%\Programs\OfficeAce\OfficeAce.exe",
        "ready_file": r"%USERPROFILE%\.office-claw\secure-config-nodejs",
        "settle_seconds": 90,
    },
    "teleagent": {
        "images": ["TeleAgent"],
        "exe": r"%ProgramFiles%\TeleAgent\TeleAgent.exe",
        "ready_file": r"%USERPROFILE%\.local\share\TeleAgent\users\*\app-auth\token.json",
        "settle_seconds": 60,
    },
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--test", default="")
    args = ap.parse_args()

    if args.list:
        rows = []
        for name, spec in PLATFORMS.items():
            exe = os.path.expandvars(spec["exe"])
            rows.append({
                "platform": name,
                "running": is_running(spec["images"]),
                "exe_exists": os.path.exists(exe),
                "exe": exe,
            })
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    if args.test:
        spec = PLATFORMS.get(args.test.lower())
        if not spec:
            print("未知平台，可选：%s" % ", ".join(PLATFORMS))
            return 2
        print(json.dumps(wake_cycle(spec), ensure_ascii=False))
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
