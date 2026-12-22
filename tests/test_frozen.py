"""构建后离线验收：隐藏 Python worker、内置 Node、资源与许可证。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
EXE = ROOT / "dist" / "AI签到助手" / "AI签到助手.exe"
INTERNAL = EXE.parent / "_internal"


def main() -> None:
    assert EXE.is_file(), EXE
    assert (INTERNAL / "runtime" / "node.exe").is_file()
    assert (INTERNAL / "runtime" / "NODE-LICENSE.txt").is_file()
    for relative in ("index.html", "styles.css", "app.js"):
        assert (INTERNAL / "ui" / relative).is_file(), relative
    assert (INTERNAL / "webview" / "lib" / "runtimes" / "win-x64" / "native" / "WebView2Loader.dll").is_file()
    assert (INTERNAL / "core" / "vendor" / "workbuddy-auto-signin-1.8.9" / "LICENSE").is_file()
    assert (INTERNAL / "core" / "vendor" / "daily-auto-checkin" / "LICENSE").is_file()
    for relative in ("codearts_signin.py", "loomy_signin.py", "doubao_signin.py", "officeace_signin.py", "teleagent_signin.py"):
        assert (INTERNAL / "core" / relative).is_file(), relative

    with tempfile.TemporaryDirectory(prefix="AI 签到 验收 ") as temp:
        temp_path = Path(temp)
        adapter = temp_path / "测试 adapter.py"
        marker = temp_path / "worker 日志.log"
        adapter.write_text(
            "import json, sys\n"
            "sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')\n"
            "print('worker noise')\n"
            "print(json.dumps({'result':'OK','report':'frozen worker passed','args':sys.argv[1:]},ensure_ascii=False))\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["CHECKIN_WORKER_LOG"] = str(marker)
        result = subprocess.run(
            [str(EXE), "--run-adapter", str(adapter), "参数 with spaces"],
            cwd=temp_path, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=45, check=False,
        )
        assert result.returncode == 0, result.returncode
        payload = json.loads(marker.read_text(encoding="utf-8").splitlines()[-1])
        assert payload["result"] == "OK", payload
        assert payload["args"] == ["参数 with spaces"], payload

        # 用 run_name != __main__ 完整加载每个真实适配器，仅验证打包后的顶层依赖，
        # 不会触发签到、唤醒客户端或网络请求。
        adapter_probe = temp_path / "adapter_import_probe.py"
        adapter_probe.write_text("\n".join([
            "import json, runpy, sys",
            "root = sys.argv[1]",
            "paths = [",
            "    'core/vendor/workbuddy-auto-signin-1.8.9/signin.py',",
            "    'core/codearts_signin.py', 'core/loomy_signin.py', 'core/doubao_signin.py',",
            "    'core/officeace_signin.py', 'core/teleagent_signin.py',",
            "]",
            "loaded = []",
            "for relative in paths:",
            "    module = runpy.run_path(root + '/' + relative, run_name='frozen_import_check')",
            "    loaded.append(relative)",
            "import plistlib, sqlite3",
            "print(json.dumps({'ok': loaded, 'stdlib': [plistlib.__name__, sqlite3.__name__]}))",
        ]) + "\n", encoding="utf-8")
        adapter_log = temp_path / "adapter-import.log"
        adapter_env = env.copy()
        adapter_env["CHECKIN_WORKER_LOG"] = str(adapter_log)
        adapter = subprocess.run(
            [str(EXE), "--run-adapter", str(adapter_probe), str(INTERNAL)],
            cwd=temp_path, env=adapter_env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=45, check=False,
        )
        adapter_output = adapter_log.read_text(encoding="utf-8", errors="replace")
        assert adapter.returncode == 0, (adapter.returncode, adapter_output)
        assert "ModuleNotFoundError" not in adapter_output, adapter_output
        assert len(json.loads(adapter_output)["ok"]) == 6, adapter_output

        # 真实桌面图标依赖 pythonnet + System.Drawing，必须在无 Python 环境的包内可用。
        icon_probe = temp_path / "icon_probe.py"
        icon_probe.write_text("\n".join([
            "import json, sys",
            "import clr",
            "clr.AddReference('System.Drawing')",
            "from System.Drawing import Icon",
            "from System.Drawing.Imaging import ImageFormat",
            "from System.IO import MemoryStream",
            "icon = Icon.ExtractAssociatedIcon(sys.argv[1])",
            "assert icon is not None",
            "stream = MemoryStream()",
            "icon.ToBitmap().Save(stream, ImageFormat.Png)",
            "print(json.dumps({'png_bytes': len(bytes(stream.ToArray()))}))",
        ]) + "\n", encoding="utf-8")
        icon_log = temp_path / "icon-probe.log"
        icon_env = env.copy()
        icon_env["CHECKIN_WORKER_LOG"] = str(icon_log)
        icon = subprocess.run(
            [str(EXE), "--run-adapter", str(icon_probe), str(EXE)],
            cwd=temp_path, env=icon_env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=45, check=False,
        )
        icon_output = icon_log.read_text(encoding="utf-8", errors="replace")
        assert icon.returncode == 0, (icon.returncode, icon_output)
        assert json.loads(icon_output)["png_bytes"] > 200, icon_output

        node_env = env.copy()
        node_env["PATH"] = str(INTERNAL / "runtime")
        node = subprocess.run(
            [str(INTERNAL / "runtime" / "node.exe"), "-e",
             "const c=require('node:crypto');const k=c.randomBytes(32);const i=c.randomBytes(12);const a=c.createCipheriv('aes-256-gcm',k,i);const e=Buffer.concat([a.update('ok'),a.final()]);const d=c.createDecipheriv('aes-256-gcm',k,i);d.setAuthTag(a.getAuthTag());if(Buffer.concat([d.update(e),d.final()]).toString()!=='ok')process.exit(2);console.log(process.version)"],
            cwd=temp_path, env=node_env, capture_output=True, text=True, timeout=30, check=True,
        )
        subprocess.run(
            [str(INTERNAL / "runtime" / "node.exe"), "--check",
             str(INTERNAL / "core" / "adapters" / "daily-checkin.local.js")],
            cwd=temp_path, env=node_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30, check=True,
        )
        print("隐藏 worker、6 个真实 Python 适配器与桌面图标提取通过；Node AES-GCM/语法通过；版本", node.stdout.strip())
    print("离线构建验收通过")


if __name__ == "__main__":
    main()
