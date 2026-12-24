#!/usr/bin/env python3
"""华为云码道 CodeArts Agent 每日签到（官方活动「每日签到得积分」）。

安全设计：
  - 不接触密码：登录态来自本机 CodeArts 客户端写出的会话（Chromium safeStorage 加密），
    Windows 上用当前用户的 DPAPI 主密钥解开，AES-256-GCM 那一步交给本机 Node 的 crypto；
  - 令牌只在内存中短暂存在，不落盘、不打印，日志里出现的只会是固定原因码；
  - 只访问 snap-access.cn-north-4.myhuaweicloud.com，无中转、无上报。

接口（见 codearts2api 的逆向文档）：
  GET  /v1/ops/delivery?channel=IDE         查询活动（每日签到 campaign）
  POST /v1/ops/claim                        领取 {campaignId, channel:"IDE", idempotentKey}
  POST /v1/ops/confirm                      确认 {campaignId}
  鉴权：AK/SK SDK-HMAC-SHA256 签名 + X-Security-Token + Agent-Type: PromptCenter

用法：
  python codearts_signin.py            # 查询并领取
  python codearts_signin.py status     # 只查询
  python codearts_signin.py doctor     # 只检查本机登录态能否解密、是否过期
"""

import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HOST = "https://snap-access.cn-north-4.myhuaweicloud.com"
PROFILE = os.path.join(os.environ.get("APPDATA", ""), "codearts-agent")
LOCAL_STATE = os.path.join(PROFILE, "Local State")
DB = os.path.join(PROFILE, "User", "globalStorage", "state.vscdb")
SECRET_KEY = 'secret://{"extensionId":"huaweicloud.authentication","key":"HuaweiCloudSession"}'
DAILY_CAMPAIGN_HINTS = ("每日签到", "每日领取", "每日登录")
DAILY_CAMPAIGN_TYPES = ("USER_LOGIN",)
REQUEST_TIMEOUT = 25

NODE_AES = r"""
const crypto = require('crypto');
let raw = '';
process.stdin.on('data', c => raw += c);
process.stdin.on('end', () => {
  try {
    const p = JSON.parse(raw);
    const d = crypto.createDecipheriv('aes-256-gcm',
      Buffer.from(p.key, 'base64'), Buffer.from(p.nonce, 'base64'));
    d.setAuthTag(Buffer.from(p.tag, 'base64'));
    process.stdout.write(Buffer.concat([d.update(Buffer.from(p.ct, 'base64')), d.final()]).toString('utf8'));
  } catch (e) { process.stdout.write('ERROR:' + e.message); }
});
"""


# ---------------------------------------------------------------- 登录态

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes) -> bytes:
    src = _Blob(len(data), ctypes.create_string_buffer(data, len(data)))
    dst = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(src), None, None, None, None, 0x01, ctypes.byref(dst)):
        raise OSError("DPAPI 解密失败")
    try:
        return ctypes.string_at(dst.pbData, dst.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(dst.pbData)


def _aes_gcm(key: bytes, payload: bytes) -> str:
    nonce, body = payload[3:15], payload[15:]
    req = json.dumps({
        "key": base64.b64encode(key).decode(),
        "nonce": base64.b64encode(nonce).decode(),
        "ct": base64.b64encode(body[:-16]).decode(),
        "tag": base64.b64encode(body[-16:]).decode(),
    }).encode()
    try:
        out = subprocess.run(["node", "-e", NODE_AES], input=req,
                             capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("调用 node 解密失败（%s）" % type(exc).__name__)
    text = out.stdout.decode("utf-8", "replace")
    if text.startswith("ERROR:"):
        raise RuntimeError("AES-GCM 解密失败")
    return text


def load_session() -> dict:
    if not os.path.exists(DB):
        raise FileNotFoundError("未找到 CodeArts 客户端数据，请先安装并登录码道 CodeArts")
    with open(LOCAL_STATE, encoding="utf-8") as f:
        enc_key = base64.b64decode(json.load(f)["os_crypt"]["encrypted_key"])
    if enc_key[:5] != b"DPAPI":
        raise RuntimeError("登录态不是本机 DPAPI 格式，无法在当前用户下解密")
    key = _dpapi(enc_key[5:])
    con = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
    try:
        row = con.execute("SELECT value FROM ItemTable WHERE key=?", (SECRET_KEY,)).fetchone()
    finally:
        con.close()
    if not row:
        raise LookupError("未找到华为云登录会话，请打开码道 CodeArts 并登录")
    payload = bytes(json.loads(row[0])["data"])
    if payload[:3] != b"v10":
        raise RuntimeError("未知的登录态加密前缀")
    return json.loads(_aes_gcm(key, payload))


def session_state(sess: dict) -> dict:
    """只返回判断所需的信息，不携带任何凭据。"""
    exp = sess.get("expires_at") or ""
    expired = True
    if exp:
        try:
            expired = datetime.now(timezone.utc) > datetime.strptime(
                exp.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S.%f%z")
        except ValueError:
            expired = True
    return {"expired": expired, "expires_at": exp,
            "has_ak": bool(sess.get("accessKey")),
            "has_sts": bool(sess.get("securitytoken"))}


# ---------------------------------------------------------------- 签名与请求

def _sha256_hex(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _hmac_hex(key: str, msg: str) -> str:
    return hmac.new(key.encode(), msg.encode(), hashlib.sha256).hexdigest()


def _canonical_uri(path: str) -> str:
    segs = [urllib.parse.quote(s, safe="") for s in path.split("/")]
    out = "/".join(segs)
    return out if out.endswith("/") else out + "/"


def _canonical_query(raw: str) -> str:
    if not raw:
        return ""
    pairs = urllib.parse.parse_qsl(raw, keep_blank_values=True)
    pairs.sort()
    return "&".join("%s=%s" % (urllib.parse.quote(k, safe=""), urllib.parse.quote(v, safe=""))
                    for k, v in pairs)


def signed_request(method: str, path: str, query: str, body: dict, sess: dict):
    """按华为云 SDK-HMAC-SHA256 规范签名并发送，返回 (status, 解析后的响应)。"""
    url = HOST + path + (("?" + query) if query else "")
    raw_body = json.dumps(body).encode() if body is not None else b""
    payload_hash = _sha256_hex(raw_body)

    headers = {
        "Content-Type": "application/json",
        "X-Language": "zh-cn",
        "Agent-Type": "PromptCenter",
        "X-Sdk-Date": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
        "X-Sdk-Content-Sha256": payload_hash,
        "Host": urllib.parse.urlsplit(HOST).netloc,
    }
    if sess.get("securitytoken"):
        headers["X-Security-Token"] = str(sess["securitytoken"])

    lower = {k.lower(): v for k, v in headers.items()}
    keys = sorted(lower)
    canonical_headers = "".join("%s:%s\n" % (k, lower[k].strip()) for k in keys)
    signed_headers = ";".join(keys)
    canonical_request = "\n".join([method, _canonical_uri(path), _canonical_query(query),
                                   canonical_headers, signed_headers, payload_hash])
    string_to_sign = "\n".join(["SDK-HMAC-SHA256", headers["X-Sdk-Date"],
                                _sha256_hex(canonical_request.encode())])
    signature = _hmac_hex(str(sess["secretKey"]), string_to_sign)
    headers["Authorization"] = ("SDK-HMAC-SHA256 Access=%s, SignedHeaders=%s, Signature=%s"
                                % (sess["accessKey"], signed_headers, signature))

    req = urllib.request.Request(url, data=(raw_body or None), headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            text = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        status = exc.code
    except (urllib.error.URLError, OSError) as exc:
        return -1, {"error": type(exc).__name__}
    try:
        return status, json.loads(text)
    except ValueError:
        return status, {"raw": text[:300]}


# ---------------------------------------------------------------- 签到

def _is_daily(item: dict) -> bool:
    """识别每日签到活动。

    实测（2026-11-04）：活动是 campaignId=34 / type=USER_LOGIN / title=「每日签到领100积分」，
    不是旧文档里写的「活动 ID = 1」——所以按 type + 标题双条件识别，不依赖具体 ID。
    """
    if str(item.get("type") or "").upper() in DAILY_CAMPAIGN_TYPES:
        return True
    name = str(item.get("title") or item.get("name") or "")
    return any(h in name for h in DAILY_CAMPAIGN_HINTS)


def _campaign_id(item: dict):
    for field in ("id", "campaignId", "campaign_id", "campaignID"):
        if item.get(field) not in (None, ""):
            return item[field]
    return None


def run(action: str = "auto") -> tuple:
    try:
        sess = load_session()
    except (FileNotFoundError, LookupError, RuntimeError, OSError, ValueError) as exc:
        return 2, {"result": "NO_AUTH", "report": "读取 CodeArts 登录态失败：%s" % exc,
                   "needs_attention": True}
    st = session_state(sess)
    if st["expired"]:
        return 1, {"result": "AUTH_REJECTED",
                   "report": "CodeArts 登录态已于 %s 过期，请打开一次码道 CodeArts 客户端完成自动续期"
                             % (st["expires_at"] or "未知时间"),
                   "expires_at": st["expires_at"], "needs_attention": True}
    if action == "doctor":
        return 0, {"result": "OK", "report": "登录态可解密且未过期（%s）" % st["expires_at"],
                   "expires_at": st["expires_at"], "needs_attention": False}

    status, body = signed_request("GET", "/v1/ops/delivery", "channel=IDE", None, sess)
    if status in (-1, 401, 403):
        return 1, {"result": "AUTH_REJECTED", "http": status,
                   "report": "CodeArts 鉴权被拒（HTTP %s），请打开客户端重新登录" % status,
                   "needs_attention": True}
    if status != 200 or body.get("code") not in (0, None):
        return 1, {"result": "ERROR", "http": status,
                   "report": "查询活动失败：code=%s" % body.get("code"),
                   "needs_attention": True}

    items = ((body.get("data") or {}).get("items")) or []
    daily = [it for it in items if _is_daily(it)]
    if not daily:
        return 0, {"result": "INACTIVE", "report": "当前账号没有可参与的每日签到活动",
                   "needs_attention": False}
    item = daily[0]
    state = str(item.get("status") or "").upper()
    money = item.get("pendingTotalAmount") or item.get("benefitAmount") or "?"
    # 关键：CLAIMED 表示「领取已成功、只差确认」。旧逻辑仍会执行 confirm，
    # 而 confirm 一旦超时/报错就把已经到手的签到判成 ERROR（12/24 的实际问题）。
    if state in ("CONFIRMED", "CONSUMED"):
        return 0, {"result": "ALREADY", "report": "今日已签到（%s 积分）" % money,
                   "needs_attention": False}
    if state == "CLAIMED":
        return 0, {"result": "ALREADY",
                   "report": "今日已领取（%s 积分），等待服务端确认；按成功处理" % money,
                   "needs_attention": False}
    if action == "status":
        return 0, {"result": "OK", "report": "活动状态 %s，可领取额度 %s" % (state or "?", money),
                   "needs_attention": False}

    cid = _campaign_id(item)
    if state != "ELIGIBLE" or not item.get("claimable"):
        return 0, {"result": "SKIPPED",
                   "report": "活动当前不可领取（状态 %s，额度 %s），不视为失败" % (state or "?", money),
                   "needs_attention": False}

    key = "claim_%s_%d" % (cid, int(time.time() * 1000))
    status, claim = signed_request("POST", "/v1/ops/claim", "",
                                   {"campaignId": cid, "channel": "IDE", "idempotentKey": key}, sess)
    if status != 200 or claim.get("code") not in (0, None):
        return 1, {"result": "ERROR", "http": status,
                   "report": "领取失败：code=%s" % claim.get("code"), "needs_attention": True}

    # 领取成功后，confirm 只是服务端流水确认，失败不应推翻已成功的领取。
    confirm_error = ""
    try:
        cstatus, conf = signed_request("POST", "/v1/ops/confirm", "", {"campaignId": cid}, sess)
        if cstatus != 200 or conf.get("code") not in (0, None):
            confirm_error = "HTTP %s / code=%s" % (cstatus, conf.get("code"))
    except Exception as exc:  # noqa: BLE001
        confirm_error = "%s: %s" % (type(exc).__name__, exc)

    report = "签到成功，积分 +%s" % money
    if confirm_error:
        report += "（确认暂未完成：%s；服务端会稍后处理）" % confirm_error
    return 0, {"result": "CLAIMED", "report": report, "needs_attention": False}


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else "auto"
    try:
        code, out = run(action)
    except Exception as exc:  # noqa: BLE001
        code, out = 2, {"result": "ERROR", "report": "脚本运行异常（%s）" % type(exc).__name__,
                        "needs_attention": True}
    print(json.dumps(out, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
