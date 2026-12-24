#!/usr/bin/env python3
"""国内 AI 平台每日签到总控。

设计原则（对应「工具必须安全稳定、不能泄露账号信息」）：
  1. 不接触密码 —— 每个平台只读取本机客户端自己写出的登录态，由各 adapter 自行解密；
  2. 不落明文 —— 本文件不缓存、不打印任何 token，写日志前还会再做一次脱敏；
  3. 不外传 —— 只调用各平台官方域名，没有中转服务器、没有统计上报；
  4. 幂等 —— 每个 adapter 都先查状态再领取，重复运行不会多领，也不会误报失败；
  5. 不吞错 —— 单个平台失败不影响其它平台，结果逐条落盘，异常也留痕。

用法：
  python checkin.py            # 全部签到（计划任务调用这个）
  python checkin.py --only qoder
  python checkin.py --list
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime

import wake

BASE = os.path.dirname(os.path.abspath(__file__))
VENDOR = os.path.join(BASE, "vendor", "workbuddy-auto-signin-1.8.9")
LOG_DIR = os.path.join(BASE, "logs")
CONFIG = os.path.join(BASE, "config.json")

# 任何形似凭据的长串都不允许进入日志（adapter 已自带脱敏，这里是最后一道防线）
_SECRET_PATTERNS = [
    re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"\b[A-Za-z0-9_\-]{40,}\b"),
]


def redact(text):
    out = str(text)
    for pat in _SECRET_PATTERNS:
        out = pat.sub(lambda m: ("Bearer [REDACTED]" if m.group(0).lower().startswith("bearer")
                                 else "[REDACTED]"), out)
    return out


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_config():
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f)


def last_json(stdout, stderr):
    """adapter 约定：最后一次输出是单行 JSON；兼容前后有杂讯的情况。"""
    for stream in (stdout, stderr):
        for line in reversed([ln.strip() for ln in (stream or "").splitlines() if ln.strip()]):
            if line.startswith("{") and line.endswith("}"):
                try:
                    return json.loads(line)
                except json.JSONDecodeError:
                    continue
    return None


def resolve_runner(spec):
    """runner=python 用当前解释器；runner=node 用本机 node（零依赖脚本）。"""
    if spec.get("runner", "python") == "node":
        return [os.environ.get("CHECKIN_NODE") or "node"]
    # PyInstaller 下 sys.executable 是桌面程序本身。通过隐藏的适配器入口
    # 启动独立子进程，既保留原脚本的退出码/JSON 约定，也不要求同事安装 Python。
    if getattr(sys, "frozen", False):
        return [sys.executable, "--run-adapter"]
    return [sys.executable]


def resolve_env_value(v):
    """config.json 里 env 值支持三种写法：普通字符串 / %VAR% 引用 / glob: 模式。"""
    if v.startswith("glob:"):
        import glob as _glob
        hits = sorted(_glob.glob(os.path.expandvars(v[5:])), reverse=True)
        return hits[0] if hits else ""
    return os.path.expandvars(v) if "%" in v else (os.path.join(BASE, v) if not os.path.isabs(v) else v)


def run_platform(name, spec):
    workdir = os.path.join(BASE, spec.get("dir") or VENDOR)
    script = spec["script"] if os.path.isabs(spec["script"]) else os.path.join(workdir, spec["script"])
    argv = resolve_runner(spec) + [script] + spec.get("args", [])
    env = dict(os.environ)
    for k, v in (spec.get("env") or {}).items():
        resolved = resolve_env_value(v)
        if resolved:
            env[k] = resolved
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    worker_log = None
    if getattr(sys, "frozen", False) and spec.get("runner", "python") != "node":
        # windowed 子进程没有 stdout 管道；让隐藏 worker 写临时文件，再按原协议解析。
        fd, worker_log = tempfile.mkstemp(prefix="ai-checkin-worker-", suffix=".log")
        os.close(fd)
        env["CHECKIN_WORKER_LOG"] = worker_log
    started = datetime.now()
    try:
        proc = subprocess.run(
            argv, cwd=workdir, env=env, timeout=spec.get("timeout", 300),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        stdout = proc.stdout.decode("utf-8", "replace")
        stderr = proc.stderr.decode("utf-8", "replace")
        code = proc.returncode
    except subprocess.TimeoutExpired:
        stdout, stderr, code = "", "超时", -9
    except Exception as exc:  # noqa: BLE001
        stdout, stderr, code = "", "%s: %s" % (type(exc).__name__, exc), -1

    if worker_log:
        try:
            with open(worker_log, encoding="utf-8", errors="replace") as handle:
                worker_output = handle.read()
            stdout = worker_output + ("\n" + stdout if stdout else "")
        except OSError:
            pass
        finally:
            try:
                os.unlink(worker_log)
            except OSError:
                pass

    payload = last_json(stdout, stderr) or {}
    result = payload.get("result") or ("ERROR" if code >= 0 else "TIMEOUT")
    report = payload.get("report") or (stderr.strip().splitlines()[-1] if stderr.strip() else "")
    return {
        "platform": name,
        "result": result,
        "report": redact(report)[:300],
        "needs_attention": bool(payload.get("needs_attention")) or code not in (0,),
        "exit_code": code,
        "seconds": round((datetime.now() - started).total_seconds(), 1),
        "raw_keys": sorted(k for k in payload.keys() if k not in ("accessToken", "token")),
    }


# 需要人处理但不算运行故障：登录态过期，等你打开客户端登录一次就好，
# 不让它把计划任务每天标成红色（否则真正故障会被噪音淹没）。
PENDING_RESULTS = {"AUTH_REJECTED", "AUTH_ERROR", "NO_AUTH"}

# 不是本地故障、不用唤醒、也不算失败：活动资格不适用（如 Qoder 免费体验版被排除），
# 或被平台临时风控/暂缓（RISK_BLOCKED，例如豆包 710010702）——只能等官方恢复。
SKIPPED_RESULTS = {"INACTIVE", "NO_ACTIVITY", "SKIPPED", "RISK_BLOCKED",
                   "UPGRADE_REQUIRED", "ACCOUNT_RESTRICTED"}

# 这些结果说明「本机登录态」有问题，值得临时唤醒客户端让它自己续期后重试一次
WAKE_TRIGGERS = {"AUTH_REJECTED", "AUTH_ERROR", "NO_AUTH"}
GOOD_RESULTS = {"CLAIMED", "OK", "ALREADY", "DRY_RUN"}


def run_with_wake(name, spec, row, lines):
    """签到失败且是登录态问题 → 临时启动客户端续期 → 重试一次 → 关掉自己启的那份。"""
    if row["result"] not in WAKE_TRIGGERS or not spec.get("wake"):
        return row
    wakespec = dict(wake.PLATFORMS.get(name) or {})
    if isinstance(spec.get("wake"), dict):
        wakespec.update(spec["wake"])
    try:
        res = wake.wake_cycle(wakespec)
    except Exception as exc:  # noqa: BLE001
        lines.append("[%s] %-10s %-13s 唤醒客户端时异常：%s" % (now(), name, "WAKE_ERROR",
                                                           type(exc).__name__))
        return row
    lines.append("[%s] %-10s %-13s %s" % (now(), name, "WAKE", res.get("detail", "")))
    if res.get("action") in ("missing_exe", "launch_failed"):
        return row
    if res.get("action") == "already_running":
        time.sleep(int(wakespec.get("settle_seconds", 20)))     # 给它续期的时间，绝不关闭
    retry = run_platform(name, spec)
    retry["wake"] = res.get("action")
    return retry


def write_log(lines):
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, "checkin-%s.log" % datetime.now().strftime("%Y%m%d"))
    with open(path, "a", encoding="utf-8") as f:
        for line in lines:
            f.write(line + "\n")
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    platforms = [(n, s) for n, s in cfg["platforms"].items() if s.get("enabled")]
    if args.only:
        # 忽略大小写、支持子串（--only CodeArts / --only codearts / --only art 都行）
        want = args.only.strip().lower()
        platforms = [(n, s) for n, s in platforms if want in n.lower()]
        if not platforms:
            known = ", ".join(n for n, s in cfg["platforms"].items() if s.get("enabled"))
            print(json.dumps({"error": "没有匹配的平台：%s（可选：%s）" % (args.only, known)},
                             ensure_ascii=False))
            return 2
    if args.list:
        for name, spec in cfg["platforms"].items():
            print("%-14s enabled=%-5s %s" % (name, spec.get("enabled"), spec.get("note", "")))
        return 0

    lines = ["", "=" * 64, "[%s] 开始签到（%d 个平台）" % (now(), len(platforms))]
    rc = 0
    ok = pending = skipped = failed = 0
    for name, spec in platforms:
        row = run_with_wake(name, spec, run_platform(name, spec), lines)
        tag = ""
        if row["result"] in PENDING_RESULTS:
            tag, pending = "  ← 待你登录一次", pending + 1
        elif row["result"] in GOOD_RESULTS:
            ok += 1
        elif row["result"] in SKIPPED_RESULTS:
            tag = ("  ← 平台临时风控，待官方恢复" if row["result"] == "RISK_BLOCKED"
                   else "  ← 请升级客户端后再试" if row["result"] == "UPGRADE_REQUIRED"
                   else "  ← 账号异常，请到官方客户端申诉/等待恢复" if row["result"] == "ACCOUNT_RESTRICTED"
                   else "  ← 活动资格不适用，跳过")
            skipped += 1
        else:
            failed += 1
            rc = 1
        lines.append("[%s] %-10s %-13s %5.1fs  %s%s" % (
            now(), row["platform"], row["result"], row["seconds"], row["report"], tag))
    lines.append("[%s] 结束：%d 正常 / %d 待登录 / %d 跳过 / %d 失败，退出码 %d"
                 % (now(), ok, pending, skipped, failed, rc))

    path = write_log(lines)
    summary = {"at": now(), "log": path, "results": [ln for ln in lines if ln.startswith("[")]}
    try:
        print(json.dumps(summary, ensure_ascii=False))
    except Exception:  # pythonw 下 stdout 为 None
        pass
    return rc


if __name__ == "__main__":
    sys.exit(main())
