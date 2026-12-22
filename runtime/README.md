# Node.js runtime

发行 ZIP 已内置 `node.exe`，普通用户无需处理本目录。

源码仓库不提交约 87 MB 的 `runtime/node.exe`。从源码构建前，请下载 Windows x64 Node.js 22.x，把其中的 `node.exe` 放到本目录（保留 `NODE-LICENSE.txt`），再运行 `python scripts/build.py`。
