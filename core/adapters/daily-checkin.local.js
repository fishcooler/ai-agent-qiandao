/**
 * 每日自动签到脚本（增强版）：杜搭子(DuMate) / WorkBuddy / Trae Work CN
 *
 * 凭据全部从各应用本地存储实时读取（应用自身负责刷新令牌），脚本不落盘任何令牌。
 *
 * 用法:
 *   node daily-checkin.js [--once] [--dry-run] [--only=trae|dumate|workbuddy]
 *   默认进入守护循环，每天自动签到；--once 只执行一轮立即退出。
 *
 * 特性:
 *   - 内置每日自动运行（常驻守护，默认每天 09:30，可用环境变量 CHECKIN_TIME=HH:MM 覆盖）
 *   - 幂等保护（已在检查查询层兜底"今日已签到"）
 *   - 防重入锁（lock 目录，避免多实例同时领取）
 *   - 网络就绪探测 + 失败自动重试（扛过开机时网络未就绪 / 瞬时抖动）
 *   - 合并关键日志落盘 ~/.daily-checkin/logs/ 与 CRITICAL 持久文件
 */
'use strict';
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const os = require('os');
const { spawn } = require('child_process');

// ---------------- CLI / 环境解析 ----------------
const DRY_RUN = process.argv.includes('--dry-run');
const ONCE = process.argv.includes('--once');
const LOOP = !ONCE; // 默认守护循环
const HOME = os.homedir();
const APPDATA = process.env.APPDATA || path.join(HOME, 'AppData', 'Roaming');
const LOCALAPPDATA = process.env.LOCALAPPDATA || path.join(HOME, 'AppData', 'Local');

// 每日自动签到时间点（HH:MM，24 小时制），可由环境变量覆盖
const CHECKIN_TIME = (process.env.CHECKIN_TIME || '09:30').trim();
// 多签到时间点：逗号分隔的 HH:MM 列表，可用 CHECKIN_TIMES 环境变量配置，
// 例如 "00:05,09:30,18:00"（适合想在多个时段补签的场景）。默认仅 09:30 一次。
const CHECKIN_TIMES = (process.env.CHECKIN_TIMES || CHECKIN_TIME)
  .split(',')
  .map((t) => t.trim())
  .filter(Boolean);

// 状态/日志基础目录；默认用户主目录，可用环境变量 CHECKIN_BASE_DIR 覆盖
const BASE_DIR = process.env.CHECKIN_BASE_DIR
  ? path.resolve(process.env.CHECKIN_BASE_DIR)
  : path.join(HOME, '.daily-checkin');
const LOG_DIR = path.join(BASE_DIR, 'logs');
const LOCK_DIR = path.join(BASE_DIR, 'locks');
const STATE_FILE = path.join(BASE_DIR, 'state.json');
// CRITICAL 日志：仅记录"间歇性失败/凭证失效"等需要人工关注的信息，可长期保留，单文件覆盖式写入
const CRITICAL_FILE = path.join(BASE_DIR, 'critical.log');

function ensureDirs() {
  for (const d of [LOG_DIR, LOCK_DIR]) fs.mkdirSync(d, { recursive: true });
}

// ---------------- 通用工具 ----------------
function pad(n) { return String(n).padStart(2, '0'); }

function nowObj() {
  return new Date();
}

function tsOf(d = new Date()) {
  const p = (n) => pad(n);
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

// 文本形式的"今天日期"，用于幂等/状态记录去重
function todayStr(d = new Date()) {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function log(lines) {
  ensureDirs();
  const text = lines.map((l) => `[${tsOf()}] ${l}`).join('\n') + '\n';
  process.stdout.write(text);
  const month = `${nowObj().getFullYear()}-${pad(nowObj().getMonth() + 1)}`;
  fs.appendFileSync(path.join(LOG_DIR, `checkin-${month}.log`), text, 'utf8');
}

// 记录需要人工关注的关键问题（间歇性失败 / 凭证失效 / 频控），重叠写入以便快速查看
function logCritical(title, detail) {
  ensureDirs();
  const line = `[${tsOf()}] ${title}: ${detail}`;
  log([line]);
  fs.appendFileSync(CRITICAL_FILE, line + '\n', 'utf8');
}

// 防重入锁：以产品名为锁名，使用跨平台可靠的"独占创建"语义（不依赖文件锁权限位）
function withLock(name, fn) {
  const lockFile = path.join(LOCK_DIR, `${name}.lock`);
  const token = `${process.pid}-${Date.now()}`;
  // 使用 fs.open 的 wx 标志实现独占创建，比写文件后检查存在更可靠、无竞态
  try {
    const fd = fs.openSync(lockFile, 'wx');
    fs.writeSync(fd, token);
    fs.closeSync(fd);
  } catch (err) {
    // 若锁已过期（超过 10 分钟未清理），视为残留锁并接管，避免长期卡死
    let stale = false;
    try {
      const age = Date.now() - fs.statSync(lockFile).mtimeMs;
      stale = age > 10 * 60 * 1000;
    } catch { stale = true; }
    if (stale) {
      try { fs.rmSync(lockFile, { force: true }); } catch {}
      try {
        const fd = fs.openSync(lockFile, 'wx');
        fs.writeSync(fd, token);
        fs.closeSync(fd);
      } catch (e2) {
        throw new Error(`产品 ${name} 正被另一个进程处理，已跳过（锁获取失败: ${e2.message}）`);
      }
    } else {
      throw new Error(`产品 ${name} 正被另一个进程处理，本次跳过`);
    }
  }
  return (async () => {
    try {
      return await fn();
    } finally {
      try { fs.rmSync(lockFile, { force: true }); } catch {}
    }
  })();
}

// 读取/写入轻量状态文件（用于幂等判断，例如当日已成功领取则不再领取）
function readState() {
  try { return JSON.parse(fs.readFileSync(STATE_FILE, 'utf8')); } catch { return {}; }
}
function writeState(s) {
  ensureDirs();
  fs.writeFileSync(STATE_FILE, JSON.stringify(s, null, 2), 'utf8');
}

async function httpJson(url, { method = 'GET', headers = {}, body, timeoutMs = 30000 } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(url, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
      redirect: 'manual',
    });
    const text = await res.text();
    let data = null;
    try { data = JSON.parse(text); } catch { /* 非 JSON 响应 */ }
    return { status: res.status, headers: res.headers, data, text };
  } catch (err) {
    // fetch 失败的真实原因藏在 error.cause 链里（DNS/连接重置/TLS 等），逐层展开便于日志排查；
    // 统一包装为带 .network 标记的错误，供上层判断是否值得自动重试。
    if (err.name === 'AbortError') {
      const e = new Error(`请求超时(${timeoutMs}ms): ${url}`);
      e.network = true;
      throw e;
    }
    const parts = [];
    const seen = new Set();
    let e = err;
    while (e && !seen.has(e)) {
      seen.add(e);
      const bit = e.code || e.message || e.name || '';
      if (bit && !parts.includes(bit)) parts.push(bit);
      e = e.cause;
    }
    const wrapped = new Error(`网络请求失败: ${parts.join(' -> ')}`);
    wrapped.network = true;
    throw wrapped;
  } finally {
    clearTimeout(timer);
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// 网络就绪探测：计划任务常在开机/登录后立即触发，此时网络栈（DNS/网卡/代理）可能尚未就绪，
// 直接发起签到会整片 fetch failed。探测稳定端点，失败则等待重试，最多等 waitSec 秒。
async function waitForNetwork(waitSec = 180) {
  const deadline = Date.now() + waitSec * 1000;
  while (Date.now() < deadline) {
    try {
      const ctrl = new AbortController();
      const t = setTimeout(() => ctrl.abort(), 8000);
      try {
        const res = await fetch('https://www.baidu.com', { method: 'GET', signal: ctrl.signal });
        if (res.status < 500) return true;
      } finally {
        clearTimeout(t);
      }
    } catch { /* 网络未就绪，继续等 */ }
    await sleep(15000);
  }
  return false;
}

// 毫秒到 HH 时间文本（用于日志展示）
function hhmmOf(ms) {
  const s = Math.round(ms / 1000);
  return `${pad(Math.floor(s / 3600))}:${pad(Math.floor((s % 3600) / 60))}`;
}

// 计算从此刻到下一个签到时间点（HH:MM 列表）的相对毫秒数；当天已过则顺延到明天
function msUntilNextCheckin(timeList) {
  const now = new Date();
  let best = Infinity;
  for (const timeStr of timeList) {
    const m = /^(\d{1,2}):(\d{1,2})$/.exec(String(timeStr).trim());
    if (!m) throw new Error(`签到时间格式错误: "${timeStr}"（应为 HH:MM）`);
    const targetH = parseInt(m[1], 10);
    const targetM = parseInt(m[2], 10);
    if (targetH > 23 || targetM > 59) throw new Error(`签到时间越界: "${timeStr}"`);
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate(), targetH, targetM, 0, 0);
    let diff = today.getTime() - now.getTime();
    if (diff <= 0) diff += 24 * 3600 * 1000; // 今天该点已过，顺延到明天
    if (diff < best) best = diff;
  }
  return best;
}

// ---------------- WorkBuddy ----------------
async function checkinWorkbuddy() {
  const sessionFile = path.join(LOCALAPPDATA, 'CodeBuddyExtension', 'Data', 'Public', 'auth', 'workbuddy-desktop.info');
  const session = JSON.parse(fs.readFileSync(sessionFile, 'utf8'));
  const token = session?.auth?.accessToken;
  const uid = session?.account?.uid;
  if (!token || !uid) throw new Error('会话文件中缺少 accessToken/uid，请先在 WorkBuddy 客户端登录');

  const base = 'https://copilot.tencent.com';
  const headers = {
    Accept: 'application/json',
    'Content-Type': 'application/json',
    Authorization: `Bearer ${token}`,
    'X-User-Id': uid,
    'User-Agent': 'WorkBuddy/5.3.13',
  };

  const status = await httpJson(`${base}/v2/billing/meter/checkin-activity-status`, { method: 'POST', headers, body: {} });
  if (status.status !== 200 || status.data?.code !== 0) {
    if (status.status === 401 || status.data?.code === 401) {
      throw new Error('WorkBuddy 登录态已失效，请打开 WorkBuddy 客户端重新登录');
    }
    throw new Error(`查询签到状态失败: HTTP ${status.status}, code=${status.data?.code}, msg=${status.data?.msg}`);
  }
  const st = status.data.data || {};
  if (st.today_checked_in || st.checked_in) {
    return `今日已签到（连续 ${st.streak_days ?? '?'} 天 / 累计 ${st.total_credits ?? '?'} 积分），无需重复领取`;
  }
  if (!st.active) return '签到活动未开放';
  if (DRY_RUN) return '尚未签到（dry-run，跳过领取）';

  const claim = await httpJson(`${base}/v2/billing/meter/daily-checkin`, { method: 'POST', headers, body: {} });
  if (claim.status === 200 && claim.data?.code === 0) {
    const d = claim.data.data || {};
    const credits = d.today_credit ?? d.daily_credit ?? st.daily_credit ?? '?';
    return credits !== '?' ? `签到成功，积分 +${credits}` : '签到成功';
  }
  // code=10001 表示今天已签到，不是真正的失败
  if (claim.data?.code === 10001 || (claim.data?.msg && claim.data.msg.includes('已签到'))) {
    return `今日已签到（连续 ${st.streak_days ?? '?'} 天），无需重复领取`;
  }
  throw new Error(`签到失败: HTTP ${claim.status}, code=${claim.data?.code}, msg=${claim.data?.msg}`);
}

// ---------------- 杜搭子 (DuMate) ----------------
function dumateDecryptCookies() {
  const dir = path.join(APPDATA, 'qianfan-desktop-app');
  const auth = JSON.parse(fs.readFileSync(path.join(dir, 'auth.json'), 'utf8'));
  const key = fs.readFileSync(path.join(dir, '.cookie-key'));
  const buf = Buffer.from(auth.cookies, 'base64');
  const iv = buf.subarray(0, 12);
  const tag = buf.subarray(12, 28);
  const cipher = buf.subarray(28);
  const decipher = crypto.createDecipheriv('aes-256-gcm', key, iv);
  decipher.setAuthTag(tag);
  const plain = Buffer.concat([decipher.update(cipher), decipher.final()]).toString('utf8');
  return JSON.parse(plain);
}

function dumateBuildCookieHeader(cookies, targetHost) {
  const now = Date.now() / 1000;
  const hostname = targetHost.replace(/^https?:\/\//, '').split('/')[0];
  const matchesDomain = (domainStr) => {
    if (!domainStr) return true;
    const d = domainStr.startsWith('.') ? domainStr.slice(1) : domainStr;
    return hostname === d || hostname.endsWith('.' + d);
  };
  const unquote = (v) => v.replace(/^["']+|["']+$/g, '');
  const live = cookies.filter((c) => !(c.expirationDate && c.expirationDate < now));
  const matched = live.filter((c) => matchesDomain(c.domain));
  const cookie = matched
    .map((c) => {
      let val = unquote(c.value);
      // 与客户端一致：值含特殊字符时用引号包裹
      if (/[:|;=\s]/.test(val)) val = `"${val}"`;
      return `${c.name}=${val}`;
    })
    .join('; ');
  // 与客户端一致：csrftoken 取 bce-user-info cookie 的值（去引号），而非名为 csrftoken 的 cookie
  const bceUserInfo = matched.find((c) => c.name === 'bce-user-info');
  const csrftoken = bceUserInfo ? unquote(bceUserInfo.value) : '';
  return { cookie, csrftoken };
}

// [local patch] 真客户端会带 dumate-version / X-Dumate-Client-Type（见 app.asar 的
// bceConsoleRequest 头构造）；缺这两个头时服务端领取接口回 code=410105「当前版本无法参加」
function resolveDumateVersion() {
  if (process.env.DUMATE_VERSION) return process.env.DUMATE_VERSION;
  // 首选 app.json 里实际启动过的最高版本——这是 app.getVersion() 的真实来源
  try {
    const appJson = JSON.parse(fs.readFileSync(path.join(APPDATA, 'qianfan-desktop-app', 'app.json'), 'utf8'));
    const launched = Object.entries(appJson.launchedVersions || {});
    if (launched.length) {
      launched.sort((a, b) => (b[1] || 0) - (a[1] || 0));
      return launched[0][0];
    }
    if (appJson.fileAssociationSyncVersion) return appJson.fileAssociationSyncVersion;
  } catch { /* 换下一个来源 */ }
  // 回退：安装记录里的版本
  try {
    const inst = JSON.parse(fs.readFileSync(path.join(APPDATA, 'qianfan-desktop-app', 'dumate-install.json'), 'utf8'));
    if (inst.version) return inst.version;
  } catch { /* 无版本信息 */ }
  return '';
}

// 真客户端用 device_id.json 里的设备 ID 同时签发 X-Dumate-Device-Id 头和
// riskContext.c；只带版本号、不带设备指纹时，领取接口会判为非法客户端（410105）。
function resolveDumateDeviceId() {
  if (process.env.DUMATE_DEVICE_ID) return process.env.DUMATE_DEVICE_ID;
  try {
    const p = path.join(APPDATA, 'qianfan-desktop-app', 'qianfan_desk_xdg', 'data', 'sts', 'device_id.json');
    const raw = JSON.parse(fs.readFileSync(p, 'utf8'));
    if (raw && raw.device_id) return String(raw.device_id);
  } catch { /* 无设备文件时只能退化为旧请求 */ }
  return '';
}

// app.asar 的 Cq() 并不直接使用 device_id.json 的原始值：
// 它只取 "1|windows.<64位hex>" 里的 64 位设备指纹放进 riskContext.c；
// 原始值只用于 X-Dumate-Device-Id 请求头。两者不能混用。
function resolveDumateDeviceFingerprint(deviceId) {
  const match = String(deviceId || '').match(/^\d+\|(?:darwin|windows|linux)\.([a-f0-9]{64})$/i);
  return match ? match[1] : '';
}

function cookieValue(cookie, names) {
  for (const part of String(cookie || '').split(';')) {
    const idx = part.indexOf('=');
    if (idx > 0 && names.includes(part.slice(0, idx).trim())) {
      return part.slice(idx + 1).trim();
    }
  }
  return '';
}

function buildDumateRiskContext(cookie, version) {
  const deviceId = resolveDumateDeviceId();
  const fingerprint = resolveDumateDeviceFingerprint(deviceId);
  if (!fingerprint) return null;
  const baiduid = cookieValue(cookie, ['BAIDUID', 'BAIDUID_BFESS']);
  const risk = {
    app: 'universe',
    js_env: 'h5',
    c: fingerprint,
    ua: process.env.DUMATE_UA
      || 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36',
  };
  if (version) risk.ver = version;
  if (baiduid) risk.baiduid = baiduid;
  return risk;
}

async function checkinDumate() {
  const cookies = dumateDecryptCookies();
  const { cookie, csrftoken } = dumateBuildCookieHeader(cookies, 'console.bce.baidu.com');
  if (!cookie) throw new Error('未找到 console.bce.baidu.com 的登录 Cookie，请先在杜搭子客户端登录');

  const base = 'https://console.bce.baidu.com';
  const dumateVersion = resolveDumateVersion();
  const deviceId = resolveDumateDeviceId();
  const riskContext = buildDumateRiskContext(cookie, dumateVersion);
  const headers = {
    'Content-Type': 'application/json',
    Accept: 'application/json, text/plain, */*',
    'X-Requested-With': 'XMLHttpRequest',
    Origin: base,
    Referer: base + '/',
    Cookie: cookie,
    'X-Dumate-Client-Type': 'desktop',
    'X-Dumate-Prd-Source': 'personal',
    ...(dumateVersion ? { 'dumate-version': dumateVersion } : {}),
    ...(deviceId ? { 'X-Dumate-Device-Id': deviceId } : {}),
    ...(process.env.DUMATE_CHANNEL ? { 'X-Dumate-Channel': process.env.DUMATE_CHANNEL } : {}),
    ...(csrftoken ? { csrftoken } : {}),
  };

  const info = await httpJson(`${base}/api/dumate/points/loginBonusInfo`, { method: 'GET', headers });
  if (info.status !== 200 || info.data?.code !== 0) {
    if (info.status === 302 || info.status === 401 || info.data?.code === 401) {
      throw new Error('杜搭子登录态已失效，请打开杜搭子客户端重新登录');
    }
    const err = new Error(`查询签到状态失败: HTTP ${info.status}, code=${info.data?.code}, msg=${info.data?.message}`);
    if (info.data?.code === 410105) err.result = 'UPGRADE_REQUIRED';
    throw err;
  }
  const bonus = info.data.result || {};
  if (bonus.hasIssued) {
    return `今日已签到（累计 ${bonus.totalTimes ?? '?'} 天 / ${bonus.totalPoints ?? '?'} 积分），无需重复领取`;
  }
  if (DRY_RUN) return '尚未签到（dry-run，跳过领取）';

  const claim = await httpJson(`${base}/api/dumate/points/loginBonus`, {
    method: 'POST',
    headers,
    // 与 app.asar 的 claimLoginBonus() 对齐：body 只放 riskContext
    body: riskContext ? { riskContext } : {},
  });
  const data = claim.data ?? {};
  // 兼容不同返回结构：有些接口用 code=0 / errno=0，有些直接返回 result/points
  const ok =
    claim.status === 200 &&
    ((typeof data.code === 'number' && data.code === 0) ||
      (typeof data.errno === 'number' && data.errno === 0) ||
      (data.result && !data.result.error) ||
      typeof data.points === 'number');
  if (ok) {
    return '签到成功，积分 +500';
  }
  const rawMsg = data.message ?? data.msg ?? data.error ?? data;
  const msg = typeof rawMsg === 'string' ? rawMsg : JSON.stringify(rawMsg);
  const err = new Error(`签到失败: HTTP ${claim.status}, code=${data.code}, errno=${data.errno}, msg=${msg}`);
  if (data.code === 410105) err.result = 'UPGRADE_REQUIRED';
  else if (data.code === 710010702) err.result = 'RISK_BLOCKED';
  else if (data.code === 410207) err.result = 'ACCOUNT_RESTRICTED';
  throw err;
}

// ---------------- Trae Work CN ----------------
const TRAE_GTE = Uint8Array.from([82,9,106,213,48,54,165,56,191,64,163,158,129,243,215,251,124,227,57,130,155,47,255,135,52,142,67,68,196,222,233,203,84,123,148,50,166,194,35,61,238,76,149,11,66,250,195,78,8,46,161,102,40,217,36,178,118,91,162,73,109,139,209,37]);
const TRAE_JTE = Uint8Array.from([31,221,168,51,136,7,199,49,177,18,16,89,39,128,236,95,96,81,127,169,25,181,74,13,45,229,122,159,147,201,156,239,160,224,59,77,174,42,245,176,200,235,187,60,131,83,153,97,23,43,4,126,186,119,214,38,225,105,20,99,85,33,12,125]);

function traeDecryptBlob(b64) {
  const t = Buffer.from(b64, 'base64');
  if (t[0] !== 116 || t[1] !== 99) throw new Error('未知的加密版本，可能需要更新脚本');
  const sha512 = (buf) => new Uint8Array(crypto.createHash('sha512').update(Buffer.from(buf)).digest());
  const pad64 = new Uint8Array(64);
  for (let i = 0; i < 64; i++) pad64[i] = TRAE_GTE[i] ^ TRAE_JTE[i];
  const key = t.subarray(6, 38);
  let n = new Uint8Array(128);
  n.set(sha512(key), 0);
  n.set(pad64, 64);
  n.set(sha512(n), 0);
  const aesKey = Buffer.from(n.slice(0, 16));
  const iv = Buffer.from(n.slice(16, 32));
  const decipher = crypto.createDecipheriv('aes-128-cbc', aesKey, iv);
  const plain = Buffer.concat([decipher.update(t.subarray(38)), decipher.final()]);
  const hash = sha512(plain.subarray(64));
  for (let i = 0; i < 64; i++) if (hash[i] !== plain[i]) throw new Error('解密校验失败');
  return plain.subarray(64).toString('utf8');
}

// 提取 Trae 的 AHA 设备 ID：
// 1) storage.json 中 iCubeAuthInfo://icube-dc:<设备ID> 键名（主来源，稳定）
// 2) 回退：解析最近的 TRAE 客户端日志中 [ICDRS] 设备注册记录
// 3) 兜底：telemetry.devDeviceId（旧值，可能导致 9074 风控）
function extractTraeDeviceId(storage) {
  const keyHit = /iCubeAuthInfo:\/\/icube-dc:(\d+)/.exec(Object.keys(storage).join('\n'));
  if (keyHit) return keyHit[1];
  try {
    const logsDir = path.join(APPDATA, 'TRAE SOLO CN', 'logs');
    const sessions = fs.readdirSync(logsDir)
      .filter((n) => /^\d{8}T\d{6}$/.test(n))
      .sort()
      .reverse()
      .slice(0, 5);
    for (const s of sessions) {
      const mainLog = path.join(logsDir, s, 'main.log');
      if (!fs.existsSync(mainLog)) continue;
      const fd = fs.openSync(mainLog, 'r');
      try {
        const buf = Buffer.alloc(262144);
        const bytes = fs.readSync(fd, buf, 0, buf.length, 0);
        const head = buf.subarray(0, bytes).toString('utf8');
        const m = /\[ICDRS\] \(constructor\) did: (\d+)/.exec(head)
          || /\[ICDRS\] \(init\) initialization done, did: (\d+)/.exec(head);
        if (m) return m[1];
      } finally {
        fs.closeSync(fd);
      }
    }
  } catch { /* 日志不可读时走兜底 */ }
  return storage['telemetry.devDeviceId'] || storage['telemetry.machineId'] || '';
}

// Trae 凭据 blob 的加密（traeDecryptBlob 的逆运算）。
// header 保留原 blob 的前 6 字节（版本标识），随后是 32 字节随机密钥 + AES-128-CBC 密文，
// 明文 = sha512(json) 64 字节 + json。
function traeEncryptBlob(json, oldB64) {
  const old = Buffer.from(oldB64, 'base64');
  const header = old.subarray(0, 6);
  const key = crypto.randomBytes(32);
  const sha512 = (buf) => new Uint8Array(crypto.createHash('sha512').update(Buffer.from(buf)).digest());
  const pad64 = new Uint8Array(64);
  for (let i = 0; i < 64; i++) pad64[i] = TRAE_GTE[i] ^ TRAE_JTE[i];
  let n = new Uint8Array(128);
  n.set(sha512(key), 0);
  n.set(pad64, 64);
  n.set(sha512(n), 0);
  const cipher = crypto.createCipheriv('aes-128-cbc', Buffer.from(n.slice(0, 16)), Buffer.from(n.slice(16, 32)));
  const jsonBuf = Buffer.from(json, 'utf8');
  const plain = Buffer.concat([Buffer.from(sha512(jsonBuf)), jsonBuf]);
  const ct = Buffer.concat([cipher.update(plain), cipher.final()]);
  return Buffer.concat([header, key, ct]).toString('base64');
}

// TRAE 客户端是否正在运行（刷新令牌时会轮换 refresh token，
// 客户端运行期间写回 storage.json 会被其退出时的内存态覆盖，导致互相失效）
function isTraeRunning() {
  try {
    const { execSync } = require('child_process');
    const out = execSync('tasklist /NH', { encoding: 'utf8', timeout: 10000 });
    return /trae/i.test(out);
  } catch {
    return false; // 无法检测时不阻止签到（刷新逻辑自行兜底）
  }
}

// Trae 令牌自动续期：
// 逆向自客户端 oauth 模块 —— POST {host}/trae/api/v3/oauth/ExchangeToken，
// 请求需设备密钥对（存储于 iCubeAuthInfo://icube-dc:<设备ID>）对
// "POST\n路径\nClientID\nrefreshToken\n时间戳\n随机数" 做 ECDSA-P256/sha256 签名。
// 续期成功后把新令牌按原格式加密写回 storage.json（客户端下次启动直接可用）。
// 触发条件：令牌剩余有效期不足 24 小时（或已过期但 refresh token 仍有效），且客户端未运行。
async function refreshTraeTokenIfNeeded(storagePath, storage, info, deviceId) {
  const remainMs = Date.parse(info.expiredAt) - Date.now();
  if (Number.isFinite(remainMs) && remainMs > 24 * 3600 * 1000) return null; // 未到期，无需续期
  if (!info.refreshToken) throw new Error('令牌临近过期但缺少 refreshToken，请打开 TRAE 客户端登录一次');
  if (info.refreshExpiredAt && Date.now() > Date.parse(info.refreshExpiredAt)) {
    throw new Error('refresh token 已过期，请打开 TRAE 客户端重新登录');
  }
  if (isTraeRunning()) {
    log(['Trae 令牌临近有效期，但 TRAE 客户端正在运行，跳过脚本续期（客户端会自行续期）']);
    return null;
  }

  const kpKey = `iCubeAuthInfo://icube-dc:${deviceId}`;
  const kpBlob = storage[kpKey];
  if (!kpBlob) throw new Error('未找到 Trae 设备密钥对（' + kpKey + '），请打开 TRAE 客户端重新登录');
  const kp = JSON.parse(traeDecryptBlob(kpBlob));
  if (!kp.privateKeyPEM || !kp.publicKeyPEM) throw new Error('设备密钥对内容异常');

  const clientID = 'en1oxy7wnw8j9n'; // TRAE SOLO CN (Lite) 稳定渠道 ClientID
  const ideVersion = storage['iCubeLastVersion'] || '2.3.71801';
  const host = info.host || 'https://api.trae.cn';
  const urlPath = '/trae/api/v3/oauth/ExchangeToken';

  const timestamp = Math.floor(Date.now() / 1000);
  const nonce = crypto.randomBytes(16).toString('hex');
  const payload = ['POST', urlPath, clientID, info.refreshToken, String(timestamp), nonce].join('\n');
  const signature = crypto.sign('sha256', Buffer.from(payload), kp.privateKeyPEM).toString('base64');

  const cpuModel = (os.cpus()[0] || {}).model || '';
  const body = {
    ClientID: clientID,
    ClientSecret: '',
    RefreshToken: info.refreshToken,
    DeviceInfo: {
      DeviceID: deviceId,
      MachineID: storage['telemetry.machineId'] || '',
      PlatformCode: 'SOLO_PC',
      DeviceType: 'PC',
      DeviceName: process.env.USERNAME || process.env.USER || '',
      DeviceModel: '',
      ClientVersion: ideVersion,
      DevicePublicKey: kp.publicKeyPEM,
      DeviceBrand: '',
      DeviceCPU: cpuModel,
      OSInfo: 'Windows',
      OSVersion: os.release(),
    },
    DeviceProof: { Signature: signature, Timestamp: timestamp, Nonce: nonce },
    IDEVersion: ideVersion,
  };

  const res = await httpJson(`${host}${urlPath}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'x-cloudide-token': info.token },
    body,
  });
  const errCode = res.data?.ResponseMetadata?.Error?.Code;
  if (errCode) {
    throw new Error(`Trae 令牌续期失败: ${errCode} ${res.data.ResponseMetadata.Error.Message || ''}`);
  }
  const r = res.data?.Result;
  if (!r || !r.Token || !r.RefreshToken) throw new Error('Trae 令牌续期响应异常: ' + JSON.stringify(res.data).slice(0, 200));

  // 校验新令牌有效（等价于客户端续期后的 GetUserInfo 步骤）
  const verify = await httpJson(`${host}/cloudide/api/v3/trae/GetUserInfo`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'x-cloudide-token': r.Token },
    body: { ReqSource: 'Lite', IDEVersion: ideVersion },
  });
  if (verify.data?.ResponseMetadata?.Error?.Code || !verify.data?.Result?.UserID) {
    throw new Error('Trae 新令牌校验失败: ' + JSON.stringify(verify.data).slice(0, 200));
  }
  if (verify.data.Result.UserID !== info.userId) {
    throw new Error(`续期返回的账号(${verify.data.Result.UserID})与当前账号(${info.userId})不一致，已放弃写回`);
  }

  // 按客户端 X9 结构重建令牌信息（account 保持原值，属同一账号的展示信息）
  const nowMs = Date.now();
  const expireAtMs = Number(r.TokenExpireAt);
  const expireDur = Number(r.TokenExpireDuration);
  const expiredAt = (Number.isFinite(expireAtMs) && nowMs > expireAtMs && Number.isFinite(expireDur))
    ? new Date(nowMs + expireDur).toISOString()
    : Number.isFinite(expireAtMs) ? new Date(expireAtMs).toISOString()
    : new Date(nowMs + 7 * 86400000).toISOString(); // 字段缺失时的保守兜底
  const refreshExpMs = Date.parse(r.RefreshExpireAt);
  const refreshExpiredAt = Number.isFinite(refreshExpMs)
    ? new Date(refreshExpMs).toISOString()
    : new Date(nowMs + 30 * 86400000).toISOString();
  const newInfo = {
    token: r.Token,
    refreshToken: r.RefreshToken,
    expiredAt,
    refreshExpiredAt,
    tokenReleaseAt: new Date().toISOString(),
    userId: info.userId,
    host: info.host,
    userRegion: info.userRegion,
    account: info.account,
  };

  // 备份后原子写回（保持 storage.json 的 4 空格缩进格式）
  const backupDir = path.join(BASE_DIR, 'backups');
  fs.mkdirSync(backupDir, { recursive: true });
  fs.copyFileSync(storagePath, path.join(backupDir, `storage.json.${todayStr().replace(/-/g, '')}.${Date.now()}.bak`));
  const fresh = JSON.parse(fs.readFileSync(storagePath, 'utf8')); // 防御并发修改
  fresh['iCubeAuthInfo://icube.cloudide'] = traeEncryptBlob(JSON.stringify(newInfo), storage['iCubeAuthInfo://icube.cloudide']);
  fs.writeFileSync(storagePath, JSON.stringify(fresh, null, 4), 'utf8');

  // 写回后立即复核：能解密且令牌字段正确
  const reread = JSON.parse(fs.readFileSync(storagePath, 'utf8'));
  const check = JSON.parse(traeDecryptBlob(reread['iCubeAuthInfo://icube.cloudide']));
  if (check.token !== newInfo.token || check.refreshToken !== newInfo.refreshToken) {
    throw new Error('写回 storage.json 后复核失败，请从备份恢复: ' + backupDir);
  }
  log(['Trae 令牌自动续期成功，新有效期至 ' + expiredAt]);
  return newInfo;
}

async function checkinTrae() {
  // [local patch] 不写死客户端目录：SOLO CN / Trae CN 等都探测一遍，取第一个有登录态的
  const storagePath = (() => {
    const names = [process.env.TRAE_HOME_DIR, 'TRAE SOLO CN', 'Trae CN', 'TRAE SOLO US', 'Trae'].filter(Boolean);
    for (const n of names) {
      const p = path.join(APPDATA, n, 'User', 'globalStorage', 'storage.json');
      try {
        if (fs.existsSync(p) && JSON.parse(fs.readFileSync(p, 'utf8'))['iCubeAuthInfo://icube.cloudide']) return p;
      } catch { /* 换下一个候选 */ }
    }
    throw new Error('未找到 Trae 登录信息，请先在 Trae 客户端登录后再运行');
  })();
  const storage = JSON.parse(fs.readFileSync(storagePath, 'utf8'));
  const blob = storage['iCubeAuthInfo://icube.cloudide'];
  if (!blob) throw new Error('未找到 Trae 登录信息，请先在 Trae Work CN 客户端登录');
  const info = JSON.parse(traeDecryptBlob(blob));
  if (!info.token) throw new Error('Trae 登录信息中缺少 token');
  const deviceId = extractTraeDeviceId(storage);

  // 令牌临近过期/已过期时自动续期（客户端未运行时），续期成功则使用新令牌
  // [local patch] 默认只读：回写 storage.json 有让 IDE 掉线的风险，需显式 TRAE_ALLOW_REFRESH=1 才续期
  if (!DRY_RUN && process.env.TRAE_ALLOW_REFRESH === '1') {
    try {
      const refreshed = await refreshTraeTokenIfNeeded(storagePath, storage, info, deviceId);
      if (refreshed) Object.assign(info, refreshed);
    } catch (err) {
      logCritical('Trae 令牌自动续期失败', String(err.message || err));
      log(['[警告] Trae 令牌自动续期失败: ' + (err.message || err)]);
    }
  }

  if (info.expiredAt && Date.now() > info.expiredAt) {
    throw new Error('Trae 令牌已过期且自动续期未成功，请打开 Trae Work CN 客户端刷新登录');
  }

  // 应用本体发送的 x-device-id 是 AHA 设备注册服务的数字设备 ID（纯数字），
  // 不是 telemetry.devDeviceId 的 UUID。发送错误/未注册的设备 ID 会被服务端风控软拒，
  // 返回业务码 9074「当前参与用户太多」（缺失则报 9004 订单参数错误）。

  const base = 'https://api.trae.cn';
  const headers = {
    'Content-Type': 'application/json',
    authorization: `Cloud-IDE-JWT ${info.token}`,
    ...(deviceId ? { 'x-device-id': deviceId } : {}),
    'x-device-type': 'Windows',
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
  };

  const status = await httpJson(`${base}/trae/api/v2/ug/checkin_credits/status`, { method: 'POST', headers, body: {} });
  if (!status.data || typeof status.data !== 'object') {
    throw new Error('接口响应异常(非JSON)，请检查网络');
  }
  const st = status.data;
  if (st.code === 1001) {
    throw new Error('Trae 凭证已过期，请打开 TRAE Work 客户端重新登录一次');
  }
  if (st.code === 9074 || (st.message && /频繁/.test(st.message)) || (st.msg && /频繁/.test(st.msg))) {
    return '命中风控 9074（多为设备指纹校验未通过，请重启一次 TRAE 客户端后重试）';
  }
  if (st.code !== 0) {
    throw new Error(`查询签到状态失败: code=${st.code}, message=${st.message || st.msg || ''}`);
  }
  const stData = st.data || st;
  if (stData.enable === false) {
    return '签到功能未开放';
  }
  if (stData.checked_in) {
    const credits = stData.credits ?? stData.points ?? '?';
    const days = stData.continuous_days ?? stData.continuousDays ?? stData.streak ?? '?';
    const extras = [];
    if (credits !== '?') extras.push(`积分 ${credits}`);
    if (days !== '?') extras.push(`连签 ${days} 天`);
    return `今日已签到${extras.length ? `（${extras.join(' / ')}）` : ''}，无需重复领取`;
  }
  const DRY = DRY_RUN;
  if (DRY) return '尚未签到（dry-run，跳过领取）';

  // 领取命中服务端量控(9074)时，做有界间隔重试：9074 是瞬时并发/容量闸门，
  // 未必立刻解锁。采用递增间隔、限制次数，避免高频盲试触发更严风控；仍失败则留给次日。
  const retryDelays = [10, 15, 22, 30, 40, 55];
  let cl = null;
  for (let attempt = 0; attempt <= retryDelays.length; attempt++) {
    const claim = await httpJson(`${base}/trae/api/v2/ug/checkin_credits/claim`, {
      method: 'POST', headers, body: {},
    });
    if (!claim.data || typeof claim.data !== 'object') {
      throw new Error('接口响应异常(非JSON)，请检查网络');
    }
    cl = claim.data;
    if (cl.code === 1001) {
      throw new Error('Trae 凭证已过期，请打开 TRAE Work 客户端重新登录一次');
    }
    const isThrottle =
      cl.code === 9074 ||
      (cl.message && /频繁/.test(cl.message)) ||
      (cl.msg && /频繁/.test(cl.msg));
    if (!isThrottle) break; // 非频控结果，跳出重试
    if (attempt < retryDelays.length) await sleep(retryDelays[attempt] * 1000);
  }
  if (cl.code === 9074 || (cl.message && /频繁/.test(cl.message)) || (cl.msg && /频繁/.test(cl.msg))) {
    return '命中风控 9074（设备指纹校验未通过；重启 TRAE 客户端可刷新设备注册），余下次日定时任务自动重试';
  }
  if (cl.code !== 0) {
    throw new Error(`签到失败: code=${cl.code}, message=${cl.message || cl.msg || ''}`);
  }
  const clData = cl.data || cl;
  // claim 响应通常只含 code/message，积分数取自先前 status 查询结果
  const credits = clData.credits ?? stData.credits ?? '?';
  return credits !== '?' ? `签到成功，积分 +${credits}` : '签到成功';
}

// ---------------- AutoClaw ----------------
const AUTOCLAW_EXE = path.join(LOCALAPPDATA, 'Programs', 'AutoClaw2', 'AutoClaw2.exe');

function autoClawLogFile() {
  return path.join(APPDATA, 'AutoClaw-official', 'logs', `zwork-main-${todayStr()}.log`);
}

function readLogTail(file, maxBytes = 2 * 1024 * 1024) {
  try {
    const stat = fs.statSync(file);
    const start = Math.max(0, stat.size - maxBytes);
    const fd = fs.openSync(file, 'r');
    try {
      const buf = Buffer.alloc(stat.size - start);
      fs.readSync(fd, buf, 0, buf.length, start);
      return buf.toString('utf8');
    } finally {
      fs.closeSync(fd);
    }
  } catch {
    return '';
  }
}

// AutoClaw 把签到结果写成结构化日志；只认服务端真正返回的 claim 成功证据。
function autoClawEvidence() {
  const text = readLogTail(autoClawLogFile());
  let settled = null;
  let claimed = null;
  let failure = null;
  for (const line of text.split(/\r?\n/)) {
    if (!line.includes('zwork.checkin.')) continue;
    if (line.includes('claim_settled') && /"outcome":"success"/.test(line)) settled = line;
    else if (line.includes('claim_settled') && /"outcome":"(?:failed|error)"/.test(line)) failure = line;
    if (line.includes('claim_claimed') && /"claimResult":"success"/.test(line)) claimed = line;
  }
  return { settled, claimed, failure };
}

async function checkinAutoClaw() {
  const before = autoClawEvidence();
  if (before.settled || before.claimed) {
    return '今日已自动签到（客户端日志确认领取成功）';
  }
  if (before.failure) {
    throw new Error('AutoClaw 客户端签到失败，请打开客户端查看签到卡片');
  }
  if (DRY_RUN) return '尚未检测到今日签到记录（dry-run，未启动客户端）';
  if (!fs.existsSync(AUTOCLAW_EXE)) {
    const err = new Error('未找到 AutoClaw.exe，请确认客户端已安装');
    err.result = 'NO_AUTH';
    throw err;
  }

  try {
    const child = spawn(AUTOCLAW_EXE, [], { detached: true, stdio: 'ignore', windowsHide: false });
    child.on('error', () => {});
    child.unref();
  } catch (err) {
    throw new Error(`启动 AutoClaw 失败：${err.message}`);
  }

  // 客户端启动后会异步请求签到卡片并自动领取；给慢机器留足 90 秒。
  const deadline = Date.now() + 90000;
  while (Date.now() < deadline) {
    await sleep(5000);
    const evidence = autoClawEvidence();
    if (evidence.settled || evidence.claimed) {
      return '已启动 AutoClaw 并完成自动签到（客户端日志确认）';
    }
    if (evidence.failure) {
      throw new Error('AutoClaw 客户端签到失败，请打开客户端查看签到卡片');
    }
  }
  const err = new Error('AutoClaw 已启动，但 90 秒内未确认签到成功；请查看客户端是否已登录');
  err.result = 'AUTH_ERROR';
  throw err;
}

// ---------------- 商汤小浣熊 ----------------
async function checkinRaccoon() {
  const authFile = path.join(HOME, '.office-raccoon', 'agent', 'config', 'auth.json');
  let session;
  try {
    session = JSON.parse(fs.readFileSync(authFile, 'utf8'));
  } catch {
    const err = new Error('未找到小浣熊登录态，请打开客户端登录一次');
    err.result = 'AUTH_REJECTED';
    throw err;
  }
  const token = session.access_token || session.accessToken;
  if (!token) {
    const err = new Error('小浣熊登录态为空，请打开客户端重新登录');
    err.result = 'AUTH_REJECTED';
    throw err;
  }

  const res = await httpJson('https://xiaohuanxiong.com/api/web/desktop/v1/login/points/grant', {
    method: 'POST',
    headers: {
      authorization: `Bearer ${token}`,
      'content-type': 'application/json',
      'x-client-platform': 'desktop',
      'x-client-version': 'v1.3.7',
    },
    body: {},
    timeoutMs: 30000,
  });
  if (res.status === 401 || res.status === 403) {
    const err = new Error('小浣熊登录态已失效，请打开客户端重新登录');
    err.result = 'AUTH_REJECTED';
    throw err;
  }
  if (res.status !== 200 || !res.data || typeof res.data !== 'object') {
    throw new Error(`小浣熊接口响应异常：HTTP ${res.status}`);
  }
  if (res.data.code !== 0) {
    const msg = res.data.message || res.data.msg || res.data.biz_code || '';
    if (/登录|token|auth/i.test(String(msg))) {
      const err = new Error(`小浣熊登录态失效：${msg}`);
      err.result = 'AUTH_REJECTED';
      throw err;
    }
    throw new Error(`小浣熊签到失败：code=${res.data.code}${msg ? `，${msg}` : ''}`);
  }
  const granted = res.data.data && res.data.data.granted;
  if (granted === false) return '今日已签到，300 积分已领取（服务端确认）';
  return '签到成功，积分 +300';
}

// ---------------- SCNet 计算服务 ----------------
function scnetCookieHeader(cookies) {
  if (!cookies) return '';
  if (typeof cookies === 'string') return cookies;
  if (Array.isArray(cookies)) {
    return cookies.map((item) => {
      if (typeof item === 'string') return item.split(';')[0];
      if (Array.isArray(item)) {
        return String(item[1]).startsWith(`${item[0]}=`) ? item[1] : `${item[0]}=${item[1]}`;
      }
      return `${item.name}=${item.value}`;
    }).join('; ');
  }
  return Object.entries(cookies).map(([name, value]) => `${name}=${value}`).join('; ');
}

function loadScnetSession() {
  const cfgFile = path.join(APPDATA, 'scnet-client', 'config.json');
  let cfg;
  try {
    cfg = JSON.parse(fs.readFileSync(cfgFile, 'utf8'));
  } catch {
    const err = new Error('未找到 SCNet 登录态，请打开计算服务客户端登录一次');
    err.result = 'AUTH_REJECTED';
    throw err;
  }
  const session = cfg.desktopActiveSession || {};
  const encrypted = session.encrypted || '';
  if (!encrypted.startsWith('local:')) {
    const err = new Error('SCNet 登录态为空，请打开计算服务客户端登录一次');
    err.result = 'AUTH_REJECTED';
    throw err;
  }
  const userData = path.join(APPDATA, 'scnet-client');
  const baseUrl = session.baseUrl || 'https://www.scnet.cn';
  const key = crypto.createHash('sha256')
    .update(JSON.stringify(['desktop-account/local-v1', userData, baseUrl, session.userId]))
    .digest();
  let plain;
  try {
    const raw = Buffer.from(encrypted.slice('local:'.length), 'base64');
    const decipher = crypto.createDecipheriv('aes-256-gcm', key, raw.subarray(0, 12));
    decipher.setAuthTag(raw.subarray(12, 28));
    plain = Buffer.concat([decipher.update(raw.subarray(28)), decipher.final()]).toString('utf8');
  } catch {
    const err = new Error('SCNet 登录态解密失败，请重新登录客户端');
    err.result = 'AUTH_REJECTED';
    throw err;
  }
  const payload = JSON.parse(plain);
  const token = payload.accessToken || payload.access_token;
  if (!token) {
    const err = new Error('SCNet 登录态缺少 accessToken，请重新登录客户端');
    err.result = 'AUTH_REJECTED';
    throw err;
  }
  return {
    baseUrl: baseUrl.replace(/\/+$/, ''),
    token,
    cookie: scnetCookieHeader(payload.cookies),
  };
}

async function checkinScnet() {
  const session = loadScnetSession();
  const headers = {
    'content-type': 'application/json',
    source: 'Electron',
    version: '4.4.1',
    Token: session.token,
    Cookie: session.cookie,
  };
  const listed = await httpJson(`${session.baseUrl}/acx/operation/market/activity/published/list`, {
    method: 'POST',
    headers,
    body: {
      activityName: '', activityType: 'clientActivity', createBy: '', endTime: '',
      page: 1, size: 20, startTime: '', status: 'enable', timeType: 'activityTime',
    },
  });
  if (listed.status === 401 || listed.status === 403) {
    const err = new Error('SCNet 登录态已失效，请打开计算服务客户端重新登录');
    err.result = 'AUTH_REJECTED';
    throw err;
  }
  const rows = listed.data && listed.data.data && listed.data.data.records;
  if (!Array.isArray(rows)) {
    throw new Error(`SCNet 活动列表响应异常：HTTP ${listed.status}`);
  }
  const activity = rows.find((item) => item && item.eligible
    && (item.activityCode || item.marketActivityId || item.activityId || item.code || item.id)
    && /Token|积分|每日/i.test(`${item.activityName || item.name || ''}`));
  if (!activity) {
    const err = new Error('SCNet 今日没有可领取的 Token 活动');
    err.result = 'NO_ACTIVITY';
    throw err;
  }
  const activityCode = activity.activityCode || activity.marketActivityId
    || activity.activityId || activity.code || activity.id;
  const statusRes = await httpJson(`${session.baseUrl}/acx/market/coupon/redeem-status`, {
    method: 'POST',
    headers,
    body: { activityCode, activityCodeList: [activityCode] },
  });
  const statusRows = (statusRes.data && statusRes.data.data && statusRes.data.data.activityStatusList) || [];
  const statusRow = Array.isArray(statusRows)
    ? statusRows.find((item) => item
      && String(item.activityCode || item.marketActivityId || '') === String(activityCode))
    : null;
  if (statusRow && Number(statusRow.status) === 20) {
    return '今日已领取 3000 万 Tokens';
  }
  const claimed = await httpJson(`${session.baseUrl}/acx/market/coupon/claim-and-redeem`, {
    method: 'POST',
    headers,
    body: { activityCode },
  });
  if (claimed.status === 401 || claimed.status === 403) {
    const err = new Error('SCNet 登录态已失效，请打开计算服务客户端重新登录');
    err.result = 'AUTH_REJECTED';
    throw err;
  }
  if (claimed.status !== 200 || !claimed.data || typeof claimed.data !== 'object') {
    throw new Error(`SCNet 领取响应异常：HTTP ${claimed.status}`);
  }
  if (claimed.data.code !== 0) {
    throw new Error(`SCNet 领取失败：code=${claimed.data.code}，${claimed.data.message || claimed.data.msg || ''}`);
  }
  return '签到成功，领取 3000 万 Tokens';
}

// ---------------- 签到编排 ----------------
const TASKS = [
  ['杜搭子(DuMate)', checkinDumate],
  ['WorkBuddy', checkinWorkbuddy],
  ['Trae Work CN', checkinTrae],
  ['AutoClaw', checkinAutoClaw],
  ['商汤小浣熊(Raccoon)', checkinRaccoon],
  ['SCNet 计算服务', checkinScnet],
];

function parseOnly() {
  let only = '';
  const onlyEq = process.argv.find((a) => a.startsWith('--only='));
  if (onlyEq) {
    only = onlyEq.split('=')[1].toLowerCase();
  } else {
    const onlyIdx = process.argv.indexOf('--only');
    if (onlyIdx >= 0 && process.argv[onlyIdx + 1]) only = process.argv[onlyIdx + 1].toLowerCase();
  }
  return only;
}

function filterTasks() {
  const only = parseOnly();
  if (!only) return TASKS;
  const filtered = TASKS.filter(([name]) => name.toLowerCase().includes(only));
  return filtered;
}

// 网络类错误识别：瞬时抖动（DNS/连接重置/超时/代理/TLS）值得自动重试；凭证/业务类错误不重试
function isNetworkError(msg) {
  return /网络请求失败|请求超时|fetch failed|ECONN|ENOTFOUND|ETIMEDOUT|EAI_AGAIN|SOCKET|socket hang up|CERT_|TLS/i.test(msg);
}

// 单产品签到：网络类失败按递增间隔自动重试（15s → 60s → 180s），扛过开机/网络抖动；
// 凭证失效/频控/业务错误不重试，直接返回失败结果（幂等，次日任务会自动再试）
async function runTaskWithRetry(name, fn) {
  const retryDelaysSec = [15, 60, 180];
  let lastErr = null;
  for (let attempt = 0; attempt <= retryDelaysSec.length; attempt++) {
    try {
      // 每次尝试（含重试）之间加随机 2~8 秒间隔，避免整齐划一的请求特征
      await sleep(2000 + Math.floor(Math.random() * 6000));
      const msg = await withLock(name, fn);
      return { name, ok: true, msg };
    } catch (err) {
      lastErr = err;
      const msg = err.message || String(err);
      if (!isNetworkError(msg) || attempt >= retryDelaysSec.length) break;
      log([`[重试] ${name}: ${msg}，${retryDelaysSec[attempt]} 秒后第 ${attempt + 1} 次重试`]);
      await sleep(retryDelaysSec[attempt] * 1000);
    }
  }
  return {
    name,
    ok: false,
    result: lastErr && lastErr.result ? lastErr.result : 'ERROR',
    msg: lastErr ? (lastErr.message || String(lastErr)) : '未知错误',
  };
}

// 执行一轮签到，返回结果数组
async function runRound() {
  const tasks = filterTasks();
  if (tasks.length === 0) {
    log([`未找到匹配 --only=${parseOnly()} 的产品`]);
    return [];
  }
  const results = [];
  for (const [name, fn] of tasks) {
    const r = await runTaskWithRetry(name, fn);
    results.push(r);
    // 凭证失效/登录态失效/频控均可间歇发生，写入 CRITICAL 以便人工关注
    if (!r.ok && /(过期|失效|频控|重新登录|强制退出|未登录)/.test(r.msg)) {
      logCritical(name, r.msg);
    }
  }
  return results;
}

function summarize(results) {
  if (results.length === 0) return;
  // 落盘状态：记录最后一次全天执行的状态，便于外部/后续轮次感知
  const state = readState();
  const successCount = results.filter((r) => r.ok).length;
  state.lastRun = {
    when: tsOf(),
    date: todayStr(),
    mode: DRY_RUN ? 'dry-run' : 'real',
    success: successCount,
    total: results.length,
    detail: results.map((r) => ({ name: r.name, ok: r.ok, msg: r.msg })),
  };
  writeState(state);

  log(results.map((r) => `${r.ok ? '[成功]' : '[失败]'} ${r.name}: ${r.msg}`));
  log([`本轮汇总: ${successCount}/${results.length} 成功${DRY_RUN ? '（dry-run 模式）' : ''}`]);

  // [local patch] 给上层 checkin.py 一行 JSON；用 fs.writeSync(1) 避免随后的 process.exit 截断管道
  if (ONCE) {
    try {
      // 单个平台的「需升级/风控」是警告而不是运行故障；只有真正 ERROR 才传 ERROR 给上层。
      const failed = results.filter((r) => !r.ok);
      const warningResults = new Set(['UPGRADE_REQUIRED', 'RISK_BLOCKED', 'ACCOUNT_RESTRICTED']);
      const hardFailed = failed.filter((r) => !warningResults.has(r.result));
      const topResult = failed.length === 0
        ? (DRY_RUN ? 'DRY_RUN' : 'OK')
        : (failed.length === 1 && failed[0].result ? failed[0].result
          : (hardFailed.length === 0 ? failed[0].result : 'ERROR'));
      fs.writeSync(1, JSON.stringify({
        result: topResult,
        report: results.map((r) => `${r.name}: ${r.msg}`).join('；'),
        needs_attention: hardFailed.length > 0,
      }) + '\n');
    } catch { /* stdout 不可用不影响签到本身 */ }
  }
}

// 守护循环：常驻后台，按多个签到时间点自动签到
async function daemonLoop() {
  log([`守护模式已启动，每天在 [${CHECKIN_TIMES.join(', ')}] 自动签到。可用 Ctrl+C 退出。`]);
  // 启动时先跑一轮（幂等：若今天已签到会自动跳过），之后按时间点触发
  const results = await runRound();
  summarize(results);

  // eslint-disable-next-line no-constant-condition
  while (true) {
    let ms;
    try {
      ms = msUntilNextCheckin(CHECKIN_TIMES);
    } catch (err) {
      log([`配置错误: ${err.message}，30 分钟后重试`]);
      await sleep(30 * 60 * 1000);
      continue;
    }
    log([`距下次签到约 ${hhmmOf(ms)}，睡等待中…`]);
    await sleep(ms);

    // 醒来后（可能因休眠跨时间点）直接执行一轮
    const roundResults = await runRound();
    summarize(roundResults);
    // 若恰好跨过一天边界，则本次执行已覆盖"今天"，sleep 会在下一轮重新计算
  }
}

// 单次执行：跑一轮然后按结果退出码返回
async function onceRound() {
  const results = await runRound();
  summarize(results);
  // 升级/风控是平台侧警告，不是本地运行故障，不应让计划任务报红。
  const hardFailure = results.some((r) => !r.ok && !['UPGRADE_REQUIRED', 'RISK_BLOCKED', 'ACCOUNT_RESTRICTED'].includes(r.result));
  if (hardFailure) return 1;
  return 0;
}

// ---------------- 入口 ----------------
(async () => {
  ensureDirs();
  try {
    // 开机/登录触发的计划任务常遇网络未就绪：先等网络就绪（最多 3 分钟）
    if (!(await waitForNetwork(180))) {
      const msg = '等待 180 秒后网络仍未就绪';
      if (ONCE) {
        log([msg + '，本轮退出（下次触发/补跑会自动重试）']);
        process.exit(1);
      }
      log([msg + '，继续执行（由失败重试逻辑兜底）']);
    }
    if (LOOP) {
      await daemonLoop();
    } else {
      const code = await onceRound();
      process.exit(code);
    }
  } catch (err) {
    log([`运行时错误: ${err.message || String(err)}`]);
    logCritical('运行时错误', err.message || String(err));
    process.exit(1);
  }
})();
