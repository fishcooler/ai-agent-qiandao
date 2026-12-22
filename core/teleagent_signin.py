#!/usr/bin/env python3
"""TeleAgent（中国电信 TeleAI 星辰 · 智能体工作台）每日登录积分适配器。

只读本机客户端自己的登录态，内存解密，调官方“积分福利社”接口领取每日 100 积分。
绝不写回客户端任何文件、不做任何续期——token 过期就如实报错，由 wake.py 打开客户端自行续期。

凭据链路（全部实测 2026-12-22）：
  1. 数据目录不是 %APPDATA%，而是 Electron --user-data-dir：
     %USERPROFILE%\\.local\\share\\TeleAgent
     （用户数据在 users\\<ownerDir>\\ 下，ownerDir 来自 current-owner.json）
  2. users\\<owner>\\app-auth\\token.json
     {"version":1,"encryptedToken":"djEw...","encrypted":true,
      "scheme":"safe_storage","encryptedMeta":"djEw..."}
     base64 解码后以 b"v10" 开头 → 剥掉 3 字节 → AES-256-GCM
     （nonce=前 12B，tag=后 16B），密钥来自 <userDataDir>\\Local State 的
     os_crypt.encrypted_key（剥 "DPAPI" 前缀后 CryptUnprotectData）。
  3. encryptedToken 明文 = 客户端 x-token（JWT，7 天滚动）；
     encryptedMeta 明文 = {token, tokenIssuedAt, tokenExpiresAt,
     absoluteExpiresAt, generation}，时间戳为毫秒 epoch。

签到协议（来自 app.asar 端点表 pt.* 与福利社组件实测）：
  BASE = https://agent.teleai.com.cn/superCowork/sapi   认证头：x-token: <jwt>
  （注意：Authorization: Bearer / token / x-auth-token 均为 401 code=4001）
  GET ?/user/portal/companyStore/v3/checkDayTask?theme=light
      → data.activity_data[]，其中 action_type=="api" 的那条就是每日登录积分，
        action_status=="completed" 即今日已领；
        jump_url 形如 /superCowork/sapi/user/portal/companyStore/checkTask?type=daily_login
  GET  <jump_url 去掉 /superCowork/sapi 前缀>   ← 领奖（幂等）
  GET  /user/portal/companyStore/userCenter     → current_points_balance 等
  GET  /user/portal/points/detail               → 积分明细（每日登录 100/天）

stdout 末行单行 JSON：{"result": ..., "report": ..., "needs_attention": ...}
"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

UD = os.environ.get("TELEAGENT_HOME") or os.path.expandvars(r"%USERPROFILE%\.local\share\TeleAgent")
API = "https://agent.teleai.com.cn/superCowork/sapi"
SAPI_PREFIX = "/superCowork/sapi"
TIMEOUT = 25
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
NODE = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"

_GCM_JS = (
    "const c=require('crypto');"
    "const k=Buffer.from(process.env.K,'base64'),d=Buffer.from(process.env.B,'base64'),"
    "n=Buffer.from(process.env.N,'base64'),t=Buffer.from(process.env.T,'base64');"
    "const p=c.createDecipheriv('aes-256-gcm',k,n);p.setAuthTag(t);"
    "process.stdout.write(Buffer.concat([p.update(d),p.final()]));"
)


# ---------------------------------------------------------------- 解密

class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(blob: bytes) -> bytes:
    """当前用户 DPAPI 解密（Electron safeStorage 在 Windows 上就是它）。"""
    buf = ctypes.create_string_buffer(blob, len(blob))
    ib = _BLOB(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    ob = _BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(ib), None, None, None, None, 0, ctypes.byref(ob)):
        raise OSError("CryptUnprotectData 失败 err=%d" % ctypes.GetLastError())
    data = ctypes.string_at(ob.pbData, ob.cbData)
    ctypes.windll.kernel32.LocalFree(ob.pbData)
    return data


def _gcm(key: bytes, payload: bytes) -> bytes:
    """AES-256-GCM 解密（借 node 的 crypto，本地零依赖）。"""
    if len(payload) < 28:
        raise ValueError("GCM 密文过短（%d 字节）" % len(payload))
    env = dict(os.environ,
               K=base64.b64encode(key).decode(),
               N=base64.b64encode(payload[:12]).decode(),
               B=base64.b64encode(payload[12:-16]).decode(),
               T=base64.b64encode(payload[-16:]).decode())
    r = subprocess.run([NODE, "-e", _GCM_JS], capture_output=True, env=env)
    if r.returncode != 0:
        raise ValueError("AES-GCM 解密失败（Electron 版本或密钥不匹配）")
    return r.stdout


def _v10_decode(key: bytes, b64: str) -> bytes:
    blob = base64.b64decode(b64)
    if blob[:3] == b"v10":
        blob = blob[3:]
    return _gcm(key, blob)


def _local_state_key() -> bytes:
    path = os.path.join(UD, "Local State")
    st = json.loads(open(path, encoding="utf-8").read())
    enc = base64.b64decode(st["os_crypt"]["encrypted_key"])
    if enc[:5] != b"DPAPI":
        raise ValueError("Local State 密钥不是 DPAPI 包裹格式（%r）" % enc[:5])
    return _dpapi(enc[5:])


def _owner_dir() -> str:
    """当前登录账号的数据目录（users\\<ownerDir>）。"""
    cand = os.path.join(UD, "current-owner.json")
    if os.path.exists(cand):
        try:
            owner = json.loads(open(cand, encoding="utf-8").read()).get("ownerDir")
            if owner and os.path.isdir(os.path.join(UD, "users", owner)):
                return owner
        except Exception:
            pass
    base = os.path.join(UD, "users")
    files = []
    for name in os.listdir(base) if os.path.isdir(base) else []:
        p = os.path.join(base, name, "app-auth", "token.json")
        if os.path.exists(p):
            files.append((os.path.getmtime(p), name))
    if not files:
        raise FileNotFoundError("找不到 TeleAgent 登录态（users\\*\\app-auth\\token.json）")
    return max(files)[1]


def load_session() -> dict:
    owner = _owner_dir()
    tok_path = os.path.join(UD, "users", owner, "app-auth", "token.json")
    raw = json.loads(open(tok_path, encoding="utf-8").read())
    key = _local_state_key()
    token = _v10_decode(key, raw["encryptedToken"]).decode("utf-8")
    meta = {}
    if raw.get("encryptedMeta"):
        try:
            meta = json.loads(_v10_decode(key, raw["encryptedMeta"]).decode("utf-8"))
        except Exception:
            meta = {}
    return {"owner": owner, "token": token, "meta": meta}


# ---------------------------------------------------------------- HTTP

def _http(path: str, token: str) -> tuple[int, dict]:
    url = path if path.startswith("http") else API + path
    req = urllib.request.Request(url, headers={
        "x-token": token,
        "User-Agent": UA,
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = r.read().decode("utf-8", "replace")
            status = r.status
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        status = e.code
    try:
        return status, json.loads(body)
    except ValueError:
        return status, {"_raw": body[:300]}


def _strip_html(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", s or "")).strip()


def _ms(v) -> str:
    try:
        return datetime.fromtimestamp(float(v) / 1000.0, timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "?"


def day_activity(token: str) -> dict | None:
    """每日登录积分活动条目（v3/checkDayTask 里 action_type=api 且 link 指向 checkTask）。"""
    status, j = _http("/user/portal/companyStore/v3/checkDayTask?theme=light", token)
    if status != 200 or j.get("code") != 200:
        raise _ApiError(status, j)
    acts = ((j.get("data") or {}).get("activity_data") or [])
    api_acts = [a for a in acts
                if a.get("visible") and a.get("action_type") == "api"
                and "checkTask" in (a.get("jump_url") or "")]
    if not api_acts:
        return None
    a = api_acts[0]
    return {
        "title": _strip_html(a.get("activity_title")),
        "subtitle": _strip_html(a.get("activity_subtitle")),
        "action_text": _strip_html(a.get("action_text")),
        "status": a.get("action_status") or "",
        "jump_url": a.get("jump_url") or "",
    }


class _ApiError(Exception):
    def __init__(self, status, payload):
        self.status = status
        self.payload = payload or {}
        self.code = self.payload.get("code") if isinstance(self.payload, dict) else None
        msg = self.payload.get("msg") or self.payload.get("message") or self.payload.get("_raw") or ""
        super().__init__("HTTP %s code=%s %s" % (status, self.code, str(msg)[:120]))


def claim(token: str, jump_url: str) -> dict:
    path = jump_url[len(SAPI_PREFIX):] if jump_url.startswith(SAPI_PREFIX) else jump_url
    status, j = _http(path, token)
    if status != 200 or j.get("code") != 200:
        raise _ApiError(status, j)
    return j


def fetch_points(token: str) -> str:
    try:
        status, j = _http("/user/portal/companyStore/userCenter", token)
    except Exception:
        return ""
    if status != 200 or j.get("code") != 200:
        return ""
    d = j.get("data") or {}
    parts = []
    bal = d.get("current_points_balance")
    if bal is not None:
        parts.append("积分余额 %s" % bal)
    for act in d.get("activities") or []:
        name = act.get("name") or ""
        if name and act.get("balance") is not None and str(act.get("balance")) != str(bal):
            parts.append("%s 可用 %s" % (name, act.get("balance")))
    plan = d.get("plan_display_name")
    if plan:
        parts.insert(0, plan)
    return "；".join(parts)


# ---------------------------------------------------------------- 主流程

def emit(result: dict, extra: str = "") -> int:
    report = result["report"]
    if extra:
        report = report + "；" + extra
    out = {
        "result": result["result"],
        "report": report,
        "needs_attention": result["result"] in ("AUTH_REJECTED", "AUTH_ERROR", "NO_AUTH"),
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out["result"] in ("CLAIMED", "ALREADY", "OK") else 1


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "auto"
    try:
        sess = load_session()
    except Exception as e:
        return emit({"result": "NO_AUTH", "report": "读不到/解不开 TeleAgent 登录态：%s（请打开一次客户端登录）" % e})

    token = sess["token"]
    meta = sess["meta"]
    exp_at = meta.get("tokenExpiresAt")
    try:
        expired = bool(exp_at) and float(exp_at) / 1000.0 < datetime.now(timezone.utc).timestamp()
    except Exception:
        expired = False

    if cmd == "status":
        print("账号目录: %s  token 到期: %s  generation: %s"
              % (sess["owner"], _ms(exp_at) if exp_at else "?", meta.get("generation")))
        try:
            act = day_activity(token)
            if act:
                print("活动: %s ／ %s ／ %s"
                      % (act["title"], act["subtitle"], act["action_text"]))
            else:
                print("活动: 当前没有每日登录积分活动")
        except _ApiError as e:
            print("活动: 查询失败 %s" % e)
        print("额度: %s" % (fetch_points(token) or "（无数据）"))
        return 0

    if expired and cmd != "force":
        return emit({"result": "AUTH_REJECTED",
                     "report": "登录态已于 %s 过期，请打开一次 TeleAgent 客户端自动续期" % _ms(exp_at)})

    try:
        act = day_activity(token)
    except _ApiError as e:
        if e.code in ("4001", 4001) or e.status in (401, 403):
            return emit({"result": "AUTH_REJECTED",
                         "report": "登录态被服务端拒绝（%s），请打开一次 TeleAgent 客户端重新登录" % e})
        return emit({"result": "AUTH_ERROR", "report": "查询每日活动失败：%s" % e})

    if act is None:
        return emit({"result": "INACTIVE", "report": "当前没有可领取的每日登录积分活动（可能已下线或未命中资格）"})

    if act["status"] == "completed":
        return emit({"result": "ALREADY", "report": "电信 TeleAgent: %s（%s）" % (act["title"], act["subtitle"])},
                    fetch_points(token))

    try:
        claim(token, act["jump_url"])
    except _ApiError as e:
        if e.code in ("4001", 4001) or e.status in (401, 403):
            return emit({"result": "AUTH_REJECTED", "report": "领奖时登录态被拒绝（%s）" % e})
        return emit({"result": "AUTH_ERROR", "report": "领取失败：%s" % e})

    try:
        after = day_activity(token)
    except _ApiError:
        after = None
    if after and after["status"] == "completed":
        return emit({"result": "CLAIMED",
                     "report": "电信 TeleAgent: %s 领取成功（%s）" % (after["title"], after["subtitle"])},
                    fetch_points(token))
    return emit({"result": "OK", "report": "已提交领取请求（服务端未回报 completed，请稍后核对）"}, fetch_points(token))


if __name__ == "__main__":
    sys.exit(main(sys.argv))
