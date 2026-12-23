#!/usr/bin/env python3
"""豆包桌面客户端每日签到适配器（只读 cookie，绝不写回客户端任何文件）。

原理：豆包客户端是 Chromium 壳，登录态在 LOCALAPPDATA 下 Doubao/User Data 的
Cookies SQLite（v24 库）。用 Local State 的 os_crypt.encrypted_key（DPAPI 解出
AES-256-GCM key）在内存中解 cookie，拼请求头调官方域名 www.doubao.com 的活动接口：
  POST /alice/ug/campaign/v3/detail/      查询签到状态（只读）
  POST /alice/ug/campaign/landing/checkin 执行签到
安全：不存储任何凭据；cookie 只在进程内存；stdout 末行输出单行 JSON 摘要。

用法：
  python doubao_signin.py doctor   # 只验证 cookie 解密与登录态，不发签到请求
  python doubao_signin.py auto     # 未签则签，已签返回 ALREADY
风控：活动接口返回 710010702 时记为 RISK_BLOCKED（今日跳过），不当作本地故障、不重试。
退出码：0 正常（含待登录提示）；1 异常。
"""
import base64
import ctypes
import ctypes.wintypes
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

LOCALAPPDATA = os.environ.get("LOCALAPPDATA", "")
USER_DATA = os.path.join(LOCALAPPDATA, "Doubao", "User Data")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) DoubaoDesktop/2.32.6 Chrome/147.0.7727.149 Safari/537.36")
GROUP = "pc_incentive_task_mvp_v3"
CODE_LOGOUT = 710012001  # 登录已过期
CODE_RISK_BLOCKED = 710010702  # 豆包活动官方风控（额度活动也会返回此码，不能当作无活动）
RISK_REPORT = ("豆包活动接口返回 710010702（官方临时风控），今日暂未签到；"
               "请隔几小时或明天再试，反复点击可能延长限制")

COMMON_QUERY = {
    "version_code": "20800",
    "language": "zh",
    "device_platform": "web",
    "doubao_device_platform": "web",
    "aid": "497858",
    "real_aid": "497858",
    "pkg_type": "release_version",
    "pc_version": "2.32.6",
    "doubao_pc_version": "5.72.66",
    "samantha_web": "1",
    "web_platform": "desktop",
    "use-olympus-account": "1",
    "web_tab_id": "0",
    "device_id": "",
    "region": "",
    "sys_region": "",
    "web_id": "760000000000000001",
    "tea_uuid": "70000000000000001",
}


def emit(payload):
    print(json.dumps(payload, ensure_ascii=False))


class AuthError(Exception):
    pass


class RiskBlocked(Exception):
    pass


def emit_risk():
    emit({"result": "RISK_BLOCKED", "report": RISK_REPORT, "needs_attention": False})
    return 0


class DoubaoSignin:
    def __init__(self, user_data=USER_DATA):
        self.user_data = user_data
        self._key = None

    # ---------- cookie 解密 ----------

    def _dpapi_unprotect(self, blob):
        class BLOB(ctypes.Structure):
            _fields_ = [("cbData", ctypes.wintypes.DWORD),
                        ("pbData", ctypes.POINTER(ctypes.c_char))]

        buf = ctypes.create_string_buffer(blob, len(blob))
        b = BLOB(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        out = BLOB()
        ok = ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(b), None, None, None, None, 0, ctypes.byref(out))
        if not ok:
            raise OSError("CryptUnprotectData failed err=%d" % ctypes.GetLastError())
        data = ctypes.string_at(out.pbData, out.cbData)
        ctypes.windll.kernel32.LocalFree(out.pbData)
        return data

    def _aes_key(self):
        if self._key is None:
            path = os.path.join(self.user_data, "Local State")
            last = None
            for _ in range(6):
                try:
                    with open(path, encoding="utf-8") as f:
                        state = json.load(f)
                    break
                except OSError as e:
                    last = e
                    time.sleep(1.0)
            else:
                raise AuthError("无法读取 %s（正被客户端占用）：%s" % (path, last))
            enc = base64.b64decode(state["os_crypt"]["encrypted_key"])
            if enc[:5] != b"DPAPI":
                raise AuthError("Local State encrypted_key 前缀异常")
            key = self._dpapi_unprotect(enc[5:])
            if len(key) != 32:
                raise AuthError("AES key 长度异常: %d" % len(key))
            self._key = key
        return self._key

    def _aes_gcm_decrypt(self, enc):
        """v10/v11: 3字节前缀 + 12B nonce + body + 16B tag；AES 步骤委托 node crypto。"""
        nonce, body, tag = enc[3:15], enc[15:-16], enc[-16:]
        script = (
            "const c=require('crypto');const k=Buffer.from(process.env.K_B64,'base64');"
            "const n=Buffer.from(process.env.N_B64,'base64');"
            "const b=Buffer.from(process.env.B_B64,'base64');"
            "const t=Buffer.from(process.env.T_B64,'base64');"
            "const d=c.createDecipheriv('aes-256-gcm',k,n);d.setAuthTag(t);"
            "process.stdout.write(Buffer.concat([d.update(b),d.final()]).toString('base64'))"
        )
        env = dict(os.environ,
                   K_B64=base64.b64encode(self._aes_key()).decode(),
                   N_B64=base64.b64encode(nonce).decode(),
                   B_B64=base64.b64encode(body).decode(),
                   T_B64=base64.b64encode(tag).decode())
        r = subprocess.run(["node", "-e", script], capture_output=True,
                           env=env, timeout=30)
        if r.returncode != 0:
            raise AuthError("node AES-GCM 失败: %s" % r.stderr.decode("utf-8", "replace")[:120])
        return base64.b64decode(r.stdout)

    @staticmethod
    def _copy_with_retry(src, dst, attempts=6, delay=1.0):
        """Chromium 在启动/退出瞬间会独占 Cookies 库，导致写入方 PermissionError。

        这不是配置问题：稍等重试即可。重试仍失败时给出明确路径，便于排查。
        """
        last = None
        for _ in range(attempts):
            try:
                shutil.copy2(src, dst)
                return
            except OSError as e:
                last = e
                time.sleep(delay)
        raise AuthError("无法读取 %s（正被客户端占用，已重试 %d 次）：%s"
                        % (src, attempts, last))

    def load_cookie(self):
        """复制 Cookies 库到临时目录解出 cookie 串；返回 (cookie_str, n_cookies)。"""
        src = None
        for rel in (("Default", "Network", "Cookies"), ("Default", "Cookies")):
            cand = os.path.join(self.user_data, *rel)
            if os.path.exists(cand):
                src = cand
                break
        if not src:
            raise AuthError("未找到豆包 Cookies 库（客户端可能从未启动）")
        tmp = tempfile.mkdtemp(prefix="doubao_ck_")
        dst = os.path.join(tmp, "Cookies")
        self._copy_with_retry(src, dst)
        for ext in ("-journal", "-wal"):
            if os.path.exists(src + ext):
                self._copy_with_retry(src + ext, dst + ext)
        jar = {}
        try:
            con = sqlite3.connect(dst)
            try:
                ver = con.execute("select value from meta where key='version'").fetchone()
                v24 = ver and int(ver[0]) >= 24
                rows = con.execute(
                    "select host_key, name, value, encrypted_value from cookies "
                    "where host_key like '%doubao%'").fetchall()
            finally:
                con.close()
            for host, name, plain, enc in rows:
                val = plain
                if not val and enc:
                    try:
                        val = self._aes_gcm_decrypt(enc)
                        if v24 and len(val) > 32:
                            val = val[32:]  # v24: 前 32B 是 host sha256
                    except Exception:
                        continue
                if isinstance(val, bytes):
                    try:
                        val = val.decode("ascii")
                    except UnicodeDecodeError:
                        continue
                if val:
                    jar[name] = val
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if "sessionid" not in jar:
            raise AuthError("cookie 中无 sessionid（未登录或解密失败）")
        return "; ".join("%s=%s" % (k, v) for k, v in jar.items()), len(jar)

    # ---------- 官方 API ----------

    def _post(self, cookie, path, body):
        url = ("https://www.doubao.com" + path + "?" +
               urllib.parse.urlencode(COMMON_QUERY))
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(),
            headers={"Cookie": cookie,
                     "Content-Type": "application/json",
                     "Accept": "application/json, text/plain, */*",
                     "Referer": "https://www.doubao.com/pc/agent-explore",
                     "Origin": "https://www.doubao.com",
                     "User-Agent": UA},
            method="POST")
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    def _detail(self, cookie):
        body = self._post(cookie, "/alice/ug/campaign/v3/detail/",
                          {"campaign_group_code": GROUP})
        code = body.get("code")
        if code == CODE_LOGOUT:
            raise AuthError("登录已过期")
        if code == CODE_RISK_BLOCKED:
            raise RiskBlocked("detail")
        if code != 0:
            raise RuntimeError("detail code=%s msg=%s" % (code, str(body.get("msg"))[:80]))
        data = body.get("data") or {}
        sign = None
        for t in data.get("tasks") or []:
            if t.get("task_kind") == "daily_signin":
                sign = t.get("daily_checkin") or {}
                break
        if sign is None:
            raise RuntimeError("detail 无 daily_signin 任务（活动可能下线）")
        return sign

    # ---------- 入口 ----------

    def doctor(self):
        cookie, n = self.load_cookie()
        sign = self._detail(cookie)
        print("cookie 条数: %d（含 sessionid）" % n)
        print("登录态: OK")
        print("今日已签: %s 连续: %s 天 今日奖励: %s" % (
            sign.get("checked_in_today"), sign.get("continuous_days"),
            (sign.get("reward") or {}).get("reward_amount")))
        return True

    def auto(self):
        cookie, n = self.load_cookie()
        try:
            sign = self._detail(cookie)
        except RiskBlocked:
            return emit_risk()
        total = (sign.get("reward") or {}).get("reward_amount")
        if sign.get("checked_in_today"):
            emit({"result": "ALREADY",
                  "report": "豆包今日已签到（连续%s天/今日奖励%s积分）" % (
                      sign.get("continuous_days"), total),
                  "needs_attention": False})
            return 0
        body = self._post(cookie, "/alice/ug/campaign/landing/checkin",
                          {"scene": GROUP})
        code = body.get("code")
        if code == CODE_LOGOUT:
            raise AuthError("登录已过期")
        if code == CODE_RISK_BLOCKED:
            return emit_risk()
        if code != 0:
            raise RuntimeError("checkin code=%s msg=%s" % (code, str(body.get("msg"))[:80]))
        data = body.get("data") or {}
        if data.get("idempotent"):
            emit({"result": "ALREADY",
                  "report": "豆包今日已签到（幂等返回）",
                  "needs_attention": False})
            return 0
        reward = data.get("reward") or {}
        amount = reward.get("reward_amount", total)
        emit({"result": "CLAIMED",
              "report": "豆包签到成功 +%s 积分（连续%s天）" % (
                  amount, data.get("continuous_days", sign.get("continuous_days"))),
              "needs_attention": False})
        return 0


def main():
    if len(os.sys.argv) < 2:
        os.sys.argv.append("auto")
    cmd = os.sys.argv[1]
    try:
        s = DoubaoSignin()
        if cmd == "doctor":
            ok = s.doctor()
            return 0 if ok else 1
        if cmd == "auto":
            return s.auto()
        print("未知命令:", cmd)
        return 1
    except RiskBlocked:
        return emit_risk()
    except AuthError as e:
        print("待登录/鉴权失败:", e)
        emit({"result": "AUTH_REJECTED", "report": "豆包待登录：%s" % e,
              "needs_attention": True})
        return 0
    except Exception as e:
        print("异常:", repr(e))
        emit({"result": "ERROR", "report": "豆包异常：%r" % e,
              "needs_attention": True})
        return 1


if __name__ == "__main__":
    sys.exit(main())
