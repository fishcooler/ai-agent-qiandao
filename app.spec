# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir 配置：资源只读，用户数据由 engine.py 放到 LOCALAPPDATA。"""
from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files

ROOT = Path(SPECPATH)

a = Analysis(
    [str(ROOT / "app.py")],
    pathex=[
        str(ROOT), str(ROOT / "core"),
        str(ROOT / "core" / "vendor" / "workbuddy-auto-signin-1.8.9"),
    ],
    binaries=[],
    datas=[
        (str(ROOT / "core"), "core"),
        (str(ROOT / "runtime"), "runtime"),
        (str(ROOT / "assets" / "icon.png"), "assets"),
        (str(ROOT / "assets" / "icon.ico"), "assets"),
        (str(ROOT / "ui"), "ui"),
        (str(ROOT / "使用说明.md"), "."),
        (str(ROOT / "THIRD_PARTY_NOTICES.txt"), "."),
    ] + collect_data_files("webview"),
    # 原始脚本通过 runpy 在独立进程中执行，模块图无法从 checkin.py 的动态调用
    # 自动发现它们。显式分析全部 Python 适配器，连带收集 plistlib/sqlite3 等依赖。
    hiddenimports=[
        "checkin", "wake", "signin", "codearts_signin", "loomy_signin",
        "doubao_signin", "officeace_signin", "teleagent_signin",
        "pystray._win32", "webview.platforms.winforms", "webview.platforms.edgechromium",
        "clr",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=1,
)
# 测试和语法检查可能产生缓存，但不把缓存带进分享包。
a.datas = [item for item in a.datas
           if "__pycache__" not in item[0] and not item[0].lower().endswith((".pyc", ".pyo"))]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AI签到助手",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "icon.ico"),
    manifest=str(ROOT / "app.manifest"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="AI签到助手",
)
