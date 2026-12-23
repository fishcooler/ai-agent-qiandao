# AI 签到助手

一个面向普通用户的 Windows 桌面签到工具，支持腾讯 WorkBuddy、百度搭子 DuMate、字节 Trae CN、华为 CodeArts Agent、讯飞 Loomy、豆包桌面、华为 OfficeAce 果办和电信 TeleAgent。

当前版本：1.3.2。该版本把豆包活动接口返回 `710010702` 识别为平台临时风控：不再误报为本地签到失败，也不纳入失败后的自动重试；界面显示“临时风控”，等待官方恢复即可。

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
