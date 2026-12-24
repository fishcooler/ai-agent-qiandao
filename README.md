# AI 签到助手

一个面向普通用户的 Windows 桌面签到工具，支持腾讯 WorkBuddy、百度搭子 DuMate、字节 Trae CN、华为 CodeArts Agent、讯飞 Loomy、豆包桌面、华为 OfficeAce 果办、电信 TeleAgent、商汤小浣熊、SCNet 计算服务和 AutoClaw。

当前版本：1.3.4。在 1.3.3 修正统计与展示的基础上，新接入三个平台：

- 商汤小浣熊：读取本机桌面客户端登录态，调用官方每日积分领取接口，每日 300 积分。
- SCNet 计算服务：解密客户端本地会话，先查询活动领取状态再领取，每日 3000 万 Tokens（7 天有效，不计入积分合计）。
- AutoClaw：读取客户端启动自动签到日志确认结果；未命中时启动客户端并轮询，只有服务端领取证据才判定成功。

1.3.3 的修正保留：

- DuMate 按官方客户端补齐设备指纹、版本与 `riskContext` 请求体，修复 `410105` 非法客户端；账号异常 `410207` 单独提示，不再与本地故障混淆。
- CodeArts 的 `claim` 成功即视为签到成功，`confirm` 失败不再把成功结果推翻成红色失败，也不会重复领取。
- 未安装的 TeleAgent 显示“未安装”并移出今日完成度，不再用残留 token 误判为可用工具。
- 连续签到按每天所有轮次的最佳结果聚合：全部完成显示深绿，运行过但部分完成显示浅绿勾，均计入连续天数。
- 积分展示按平台实际规则：Trae CN 会员 150/非会员 50、CodeArts 非会员 50、豆包 200，并优先使用适配器返回的真实积分数。

## 使用

直接使用 `dist/AI签到助手/AI签到助手.exe`，或解压发行 ZIP 后运行其中的同名程序。无需安装 Python 或 Node.js。完整小白教程见 `使用说明.md`。

- 默认每天 10:00 自动签到，可在“自动任务”页修改。
- 关闭主窗口只会进入托盘；彻底退出请右键托盘图标选择“退出”。
- 本机登录态只用于对应平台自己的官方签到接口；本工具不索取账号密码。

## 开发

建议使用 Python 3.11 x64：

```powershell
python -m pip install -r requirements.txt
python app.py
python -m unittest discover -s tests -v
python scripts/build.py
python tests/test_frozen.py
```

构建产物位于 `dist/`。PyInstaller 使用 `app.spec`，onedir 模式；应用资源位于只读安装目录，用户设置、状态和脱敏日志位于 `%LOCALAPPDATA%\AICheckinHelper`。

源码仓库不提交约 87 MB 的 `runtime/node.exe`；发行 ZIP 已内置。从干净克隆构建前，请按 `runtime/README.md` 下载 Node.js 22 x64 的 `node.exe` 放入 `runtime/`。

## 结构

- `app.py`：原生窗口、WebView2 桥接、托盘、事件分发及 frozen 子进程隐藏入口。
- `ui/`：方案 C「Glass Mission」浅色玻璃 Bento 前端；连续签到等统计来自真实日志。
- `engine.py`：扫描、调度、重试、状态、启动项和平台执行编排。
- `core/`：独立签到适配器与官方接口调用；WorkBuddy 适配器保留 MIT 许可。
- `runtime/`：供加密 Cookie 适配器使用的内置 Node.js，不依赖系统安装。
- `scripts/build.py`：发行构建、ZIP 与 SHA256。
- `tests/`：核心、调度、状态、界面和 frozen 运行验收。

## 维护注意

第三方客户端升级或活动规则变化可能导致适配器需要更新。签到结果以适配器报告为准，界面不把“发现登录文件”当作“登录有效”。发布前至少执行全部单元测试、`tests/test_frozen.py`，并在本机完成一次真实签到和托盘验收。

## 界面桥接约束

传给 `webview.create_window(js_api=...)` 的对象只能暴露公开方法，宿主对象必须使用下划线私有属性保存。pywebview 会递归遍历公开属性，若把 `CheckinApp` 作为公开属性暴露，会沿 `window.native` 走进 WebView2 COM 对象并导致界面卡死。界面数据统一通过后台队列推送，禁止在 JS API 回调线程里同步调用 `evaluate_js`。
