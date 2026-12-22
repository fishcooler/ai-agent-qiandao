#!/usr/bin/env python3
"""OfficeAce（华为云 AgentArts 桌面客户端）每日签到适配器。

只读本机客户端自己的凭据存储，内存解密，调官方订阅面接口签到。
绝不写回客户端任何文件；refresh_token 一次性，绝不消费——STS 过期时如实报错，
让 wake.py 打开客户端自己续期。

凭据链路（全部实测）：
  1. %USERPROFILE%\\.office-claw\\secure-config-nodejs\\.oauth-profile-encryption-key
     格式 "OC-DPAPI-1\\n<base64>" → DPAPI 解出 43 字符 b64url 字符串 k43
  2. AES key = sha256(k43)（32 字节）
  3. oauth-<uid>.json 信封 {version,trackedGrant,alg,iv,tag,data}，
     iv/tag/data 均为 base64url（无填充）→ AES-256-GCM 解出凭据 JSON
  4. 凭据 JSON: /credential{access,secret,sts_token,project_id,expires_at,
     refresh_token,refresh_expires_at} + /credentialV3{...} + dpop + modelInfo

签到协议（来自 ref-single/magpie-officeace 逆向）：
  订阅面基址 SUBSCRIPTION_BASE = officeace.cn-southwest-2.huaweicloud-agentarts.com
  POST /v1/subscription/bonus/claim    签到（V11-HMAC-SHA256 签名）
  GET  /v1/subscription                额度（V11 签名）
  V11 签名要点：密钥派生 HMAC(HMAC(access,secret), scope+\\x01) 取前 32B hex 作 hex-key；
  头 x-subscription-type:v2 + X-Sdk-Date + X-Security-Token + host(+content-type)；
  canonical URI 末尾补 /；UA 用完整 Chrome（网关按产品名 UA 拦 403 TM.00000001）。
  2xx 且 bonus_skus 空 = 今日已领（幂等，报 ALREADY）；bonus_skus 非空 = 本次领取。

stdout 末行单行 JSON：{"result": ..., "report": ..., "needs_attention": ...}
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SEC_DIR = os.path.expandvars(r"%USERPROFILE%\.office-claw\secure-config-nodejs")
KEY_FILE = os.path.join(SEC_DIR, ".oauth-profile-encryption-key")
SUBSCRIPTION_BASE = "https://officeace.cn-southwest-2.huaweicloud-agentarts.com"
BONUS_CLAIM_PATH = "/v1/subscription/bonus/claim"
SUBSCRIPTION_PATH = "/v1/subscription"
REGION = "cn-southwest-2"
SERVICE = "apic"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TIMEOUT = 30


def _num(v):
    """服务端数字字段实测是字符串（如 sku_value='500'），统一转 float。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip())
        except ValueError:
            return None
    return None


# ── DPAPI ────────────────────────────────────────────────────────────

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint), ("pbData", ctypes.c_void_p)]


def dpapi_unprotect(data: bytes) -> bytes:
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.c_void_p))
    blob_out = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(blob_out.pbData))


# ── 凭据解密 ─────────────────────────────────────────────────────────

def _b64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _node_aes_gcm(key: bytes, iv: bytes, tag: bytes, data: bytes) -> bytes:
    env = os.environ.copy()
    env["_K"] = base64.b64encode(key).decode()
    env["_I"] = base64.b64encode(iv).decode()
    env["_T"] = base64.b64encode(tag).decode()
    env["_D"] = base64.b64encode(data).decode()
    src = (
        'const c=require("crypto");const f=s=>Buffer.from(s,"base64");'
        'const d=c.createDecipheriv("aes-256-gcm",f(process.env._K),f(process.env._I));'
        "d.setAuthTag(f(process.env._T));"
        "process.stdout.write(Buffer.concat([d.update(f(process.env._D)),d.final()]))"
    )
    r = subprocess.run(["node", "-e", src], capture_output=True, env=env, timeout=20)
    if r.returncode != 0:
        raise RuntimeError("node AES-GCM decrypt failed")
    return r.stdout


def load_credential() -> dict:
    """解密 oauth-<uid>.json，返回凭据 JSON；uid 从目录里唯一 oauth-*.json 取。"""
    key_raw = open(KEY_FILE, "rb").read()
    head, b64part = key_raw.split(b"\n", 1)
    if not head.startswith(b"OC-DPAPI-1"):
        raise RuntimeError("加密钥信封格式未知: %r" % head[:20])
    k43 = dpapi_unprotect(base64.b64decode(b64part))
    key = hashlib.sha256(k43).digest()

    oauths = [f for f in os.listdir(SEC_DIR) if f.startswith("oauth-") and f.endswith(".json")]
    if len(oauths) != 1:
        raise RuntimeError("找到 %d 个 oauth 凭据文件，预期 1 个" % len(oauths))
    env = json.load(open(os.path.join(SEC_DIR, oauths[0])))
    if env.get("alg") != "aes-256-gcm":
        raise RuntimeError("凭据信封算法未知: %r" % env.get("alg"))
    plain = _node_aes_gcm(key, _b64u(env["iv"]), _b64u(env["tag"]), _b64u(env["data"]))
    return json.loads(plain)


# ── V11-HMAC-SHA256 签名 ─────────────────────────────────────────────

def _xsd_date(now: datetime) -> str:
    return now.strftime("%Y%m%dT%H%M%SZ")


def _url_enc(s: str) -> str:
    return urllib.request.quote(s, safe="")


def sign_v11_request(method: str, url: str, cred: dict, body: bytes = b"") -> dict:
    """构造 V11 签名头。cred: access/secret/security_token/project_id(可选)。"""
    now = datetime.now(timezone.utc)
    xdate = _xsd_date(now)
    from urllib.parse import urlsplit, parse_qsl

    u = urlsplit(url)
    path = "/".join(_url_enc(p) for p in u.path.split("/"))
    if not path.endswith("/"):
        path += "/"
    qpairs = sorted(parse_qsl(u.query, keep_blank_values=True))
    canonical_query = "&".join("%s=%s" % (_url_enc(k), _url_enc(v)) for k, v in qpairs)

    lower = {
        "x-subscription-type": "v2",
        "x-sdk-date": xdate,
        "x-security-token": str(cred.get("sts_token") or cred.get("securityToken") or "").strip(),
        "host": u.netloc,
    }
    if method == "POST":
        lower["content-type"] = "application/json;charset=utf8"
    pid = cred.get("project_id") or cred.get("projectId")
    if pid:
        lower["x-project-id"] = str(pid)

    signed_headers = sorted(lower)
    canonical_headers = "".join("%s:%s\n" % (h, lower[h]) for h in signed_headers)
    payload_hash = hashlib.sha256(body).hexdigest()
    canonical_request = "\n".join([
        method, path, canonical_query, canonical_headers,
        ";".join(signed_headers), payload_hash,
    ])
    scope = "%s/%s/%s" % (xdate[:8], REGION, SERVICE)
    string_to_sign = "\n".join([
        "V11-HMAC-SHA256", xdate, scope,
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ])
    access = cred.get("access") or cred.get("access_key") or ""
    secret = cred.get("secret") or ""
    u1 = hmac.new(access.encode(), secret.encode(), hashlib.sha256).digest()
    derived = hmac.new(u1, scope.encode() + b"\x01", hashlib.sha256).digest()[:32].hex()
    sig = hmac.new(derived.encode(), string_to_sign.encode(), hashlib.sha256).hexdigest()
    headers = dict(lower)
    headers["Authorization"] = (
        "V11-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s"
        % (access, scope, ";".join(signed_headers), sig)
    )
    headers["User-Agent"] = UA  # 不参与签名
    return headers


def _http(method: str, url: str, headers: dict, body: bytes = b"") -> tuple[int, str]:
    req = urllib.request.Request(url, data=body if body else None, method=method)
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


# ── 状态机 ───────────────────────────────────────────────────────────

def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def sts_expired(cred: dict) -> bool:
    exp = _parse_iso(cred.get("expires_at") or cred.get("expiresAt") or "")
    return exp is not None and exp <= datetime.now(timezone.utc)


def pick_sts(cred_json: dict) -> dict:
    """优先 V3 凭据（较新），否则 credential。"""
    for key in ("credentialV3", "credential"):
        c = cred_json.get(key)
        if isinstance(c, dict) and c.get("access") and c.get("sts_token"):
            return c
    raise RuntimeError("凭据 JSON 中无可用 STS（credential/credentialV3 均缺失）")


def run_checkin(cred: dict) -> dict:
    headers = sign_v11_request("POST", SUBSCRIPTION_BASE + BONUS_CLAIM_PATH, cred, b"")
    status, text = _http("POST", SUBSCRIPTION_BASE + BONUS_CLAIM_PATH, headers, b"")
    if status < 200 or status >= 300:
        detail = text.strip()[:160]
        if status in (401, 403):
            return {"result": "AUTH_REJECTED", "report": "STS 签名被拒 HTTP %d： %s" % (status, detail)}
        return {"result": "ERROR", "report": "签到接口异常 HTTP %d：%s" % (status, detail)}
    if not text.strip():
        return {"result": "CLAIMED", "report": "已领取（空响应）"}
    try:
        j = json.loads(text)
    except ValueError:
        return {"result": "CLAIMED", "report": "已领取（响应无法解析）"}
    skus = []
    for s in j.get("bonus_skus") or []:
        pts = _num(s.get("points"))
        if pts is not None and pts > 0:
            skus.append((s.get("activity_name") or "活动奖励", pts))
    if not skus:
        return {"result": "ALREADY", "report": "今日已签到（服务端幂等确认）"}
    credit = int(sum(p for _, p in skus))
    detail = "；".join("%s +%d" % (n, p) for n, p in skus)
    return {"result": "CLAIMED", "report": "签到成功 +%d 积分（%s）" % (credit, detail)}


def fetch_quota(cred: dict) -> str:
    headers = sign_v11_request("GET", SUBSCRIPTION_BASE + SUBSCRIPTION_PATH, cred)
    status, text = _http("GET", SUBSCRIPTION_BASE + SUBSCRIPTION_PATH, headers)
    if status != 200:
        return "额度查询 HTTP %d" % status
    try:
        j = json.loads(text)
    except ValueError:
        return ""
    parts = []
    for sku in j.get("skus") or []:
        plan = sku.get("sku_name") or ""
        exp = (sku.get("expired_time") or "")[:10]
        if plan:
            parts.append("%s%s" % (plan, "（至 %s）" % exp if exp else ""))
        for q in sku.get("quotas") or []:
            if q.get("sku_attr_code") == "officeace_points":
                total = _num(q.get("sku_value"))
                used = _num(q.get("current_value")) or 0.0
                if total is not None:
                    parts.append("积分余 %.0f/%.0f" % (max(0.0, total - used), total))
    for b in j.get("bonus_skus") or []:
        pts = _num(b.get("points"))
        if pts is not None:
            name = b.get("activity_name") or "活动"
            parts.append("%s +%d" % (name, pts))
    return "；".join(parts)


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
        cred_json = load_credential()
    except Exception as e:
        return emit({"result": "NO_AUTH", "report": "读不到/解不开 OfficeAce 凭据：%s" % e})
    user = cred_json.get("userName") or cred_json.get("user_id") or "?"
    try:
        sts = pick_sts(cred_json)
    except Exception as e:
        return emit({"result": "NO_AUTH", "report": "%s：%s" % (user, e)})
    if sts_expired(sts) and cmd != "status":
        exp = sts.get("expires_at") or sts.get("expiresAt")
        return emit({
            "result": "AUTH_REJECTED",
            "report": "登录态 STS 已于 %s 过期（refresh_token 一次性、不代续期），请打开一次 OfficeAce 客户端自动续期" % exp,
        })
    if cmd == "status":
        exp = sts.get("expires_at") or sts.get("expiresAt")
        ref_exp = cred_json.get("credential", {}).get("refresh_expires_at") or \
            cred_json.get("credentialV3", {}).get("refresh_expires_at")
        print("账号: %s  STS到期: %s  refresh到期: %s" % (user, exp, ref_exp))
        if "--quota" in argv:
            print("额度: %s" % (fetch_quota(sts) or "（无数据）"))
        return 0
    if cmd == "quota":
        print(fetch_quota(sts) or "（无额度数据）")
        return 0
    result = run_checkin(sts)
    extra = ""
    if result["result"] in ("CLAIMED", "ALREADY"):
        extra = fetch_quota(sts)
    return emit(result, extra)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
