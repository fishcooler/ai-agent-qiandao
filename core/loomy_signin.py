#!/usr/bin/env python3
"""Loomy（讯飞星火）每日积分领取适配器。

原理（全部只读，不含任何账号信息）：
  - 登录态 = Loomy 客户端写入 %APPDATA%\\Loomy\\Local Storage\\leveldb 的
    loomy-auth-session 记录（客户端自己加密落盘，本脚本只做格式提取，不解密
    任何密码——token 由客户端为已登录用户生成，本脚本仅在使用它的官方域名上使用）；
  - 每日签到 = POST https://loomy.xunfei.cn/api/workspace/points/daily-check-in
    {"businessDate":"YYYY-MM-DD"}（businessDate 必须是本地当天，服务端幂等，
    重复领取返回 claimed 状态，不产生副作用）；
  - 查询   = GET  https://loomy.xunfei.cn/api/workspace/auth/points-summary
    （返回 permanent/daily 积分与 dailyCheckIn 状态）。

安全：
  - 只访问 loomy.xunfei.cn 官方域名，TLS 校验开启；
  - token 只在内存中使用，不落盘、不打印（stdout 只输出汇总 JSON）；
  - 幂等：先查 summary，status=claimed 直接报告不重复领取。

输出约定（与 checkin.py 对齐）：stdout 最后一行单行 JSON：
  {"result":"CLAIMED|ALREADY|AUTH_REJECTED|ERROR","report":"...","needs_attention":bool}
退出码：0=正常（含已领取/待登录），1=运行异常。
"""
import json
import os
import re
import sys
import urllib.error
import urllib.request

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE = "https://loomy.xunfei.cn"
LEVELDB = os.path.join(os.environ.get("APPDATA", ""), "Loomy", "Local Storage", "leveldb")
TIMEOUT = 20


def emit(result, report, needs_attention=False):
    print(json.dumps({"result": result, "report": report,
                      "needs_attention": needs_attention}, ensure_ascii=False))


def extract_session():
    """从 leveldb .log 文件提取 loomy-auth-session 的 token（内存使用，不打印）。"""
    if not os.path.isdir(LEVELDB):
        return None
    best = None
    for name in sorted(os.listdir(LEVELDB)):
        if not name.endswith(".log"):
            continue
        try:
            data = open(os.path.join(LEVELDB, name), "rb").read()
        except OSError:
            continue
        for m in re.finditer(rb"loomy-auth-session", data):
            window = data[m.end():m.end() + 4096]
            start = window.find(b"{")
            if start < 0:
                continue
            depth = 0
            end = -1
            for i in range(start, len(window)):
                b = window[i:i + 1]
                if b == b"{":
                    depth += 1
                elif b == b"}":
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
            if end > 0:
                try:
                    obj = json.loads(window[start:end].decode("utf-8"))
                    if isinstance(obj, dict) and isinstance(obj.get("session"), str) \
                            and len(obj["session"]) >= 20:
                        best = obj["session"]  # leveldb 顺序遍历，最后一个是最新的
                except Exception:
                    pass
    return best


def api(path, token, method="GET", body=None):
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Loomy/1.0",
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
    }
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        return e.code, raw[:200]
    except Exception as e:  # noqa: BLE001
        return None, "%s: %s" % (type(e).__name__, e)


def summarize(summary):
    d = (summary or {}).get("data") or {}
    ci = d.get("dailyCheckIn") or {}
    perm, daily = d.get("permanent"), d.get("daily")
    return ci, perm, daily


def main():
    argv = sys.argv[1:]
    mode = argv[0] if argv else "auto"
    token = extract_session()
    if not token:
        emit("AUTH_REJECTED", "未找到 Loomy 登录态（请打开 Loomy 客户端登录一次）", True)
        return 0

    if mode == "doctor":
        st, body = api("/api/workspace/auth/points-summary", token)
        ci, perm, daily = summarize(body if isinstance(body, dict) else None)
        if st == 200 and isinstance(ci, dict):
            emit("OK", "登录态有效；permanent=%s daily=%s 签到status=%s(领取日%s)"
                 % (perm, daily, ci.get("status"), ci.get("businessDate")))
        else:
            emit("AUTH_REJECTED", "points-summary 返回 %s（登录态可能过期，请重新打开客户端）" % st, True)
        return 0

    # auto：查询 → 已领直接返回；否则领取
    st, body = api("/api/workspace/auth/points-summary", token)
    if st != 200 or not isinstance(body, dict):
        emit("AUTH_REJECTED", "查询积分失败（HTTP %s），登录态可能过期" % st, True)
        return 0
    ci, perm, daily = summarize(body)
    status = (ci or {}).get("status")
    bdate = (ci or {}).get("businessDate")
    if status == "claimed":
        emit("ALREADY", "今日已领取 %s 积分（累计 permanent %s / daily %s）" % (ci.get("amount"), perm, daily))
        return 0
    if status == "inactive":
        emit("INACTIVE", "今日无可领取的签到奖励（status=inactive，资格可能不适用）")
        return 0

    # businessDate 取本地今天（客户端同款格式 YYYY-MM-DD）
    import datetime as _dt
    today = _dt.date.today().isoformat()
    st2, body2 = api("/api/workspace/points/daily-check-in", token, "POST",
                     {"businessDate": today})
    if st2 == 200 and isinstance(body2, dict):
        ci2 = ((body2.get("data") or {}).get("dailyCheckIn") or {})
        if ci2.get("status") == "claimed" and ci2.get("businessDate") == today:
            emit("CLAIMED", "每日签到成功 +%s 积分（permanent %s / daily %s）"
                 % (ci2.get("amount"), perm, daily))
            return 0
        # 日期变更/资格失效：服务端可能返回 inactive
        if ci2.get("status") == "inactive":
            emit("INACTIVE", "服务端返回无资格（inactive）")
            return 0
        emit("ERROR", "领取响应异常：%s" % json.dumps(body2, ensure_ascii=False)[:200])
        return 1
    emit("ERROR", "领取请求失败 HTTP %s %s" % (st2, str(body2)[:120]))
    return 1


if __name__ == "__main__":
    sys.exit(main())
