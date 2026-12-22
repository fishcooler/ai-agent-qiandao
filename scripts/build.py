"""构建免安装 onedir、ZIP 和 SHA256 校验文件。"""
from __future__ import annotations

import hashlib
import ast
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
APP_DIR = DIST / "AI签到助手"
APP_SOURCE = ast.parse((ROOT / "app.py").read_text(encoding="utf-8"))
VERSION = next(
    node.value.value for node in APP_SOURCE.body
    if isinstance(node, ast.Assign)
    and any(isinstance(target, ast.Name) and target.id == "VERSION" for target in node.targets)
    and isinstance(node.value, ast.Constant)
)
ZIP = DIST / f"AI签到助手-v{VERSION}-win64.zip"


def main() -> None:
    subprocess.run([sys.executable, str(ROOT / "scripts" / "make_icon.py")], cwd=ROOT, check=True)
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "app.spec"],
                   cwd=ROOT, check=True)
    if not (APP_DIR / "AI签到助手.exe").is_file():
        raise RuntimeError("构建结束但未找到主程序")
    if ZIP.exists():
        ZIP.unlink()
    with zipfile.ZipFile(ZIP, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(APP_DIR.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(DIST))
    digest = hashlib.sha256()
    with ZIP.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    checksum = DIST / "SHA256SUMS.txt"
    checksum.write_text(f"{digest.hexdigest()}  {ZIP.name}\n", encoding="utf-8")
    print(f"程序目录：{APP_DIR}")
    print(f"分享压缩包：{ZIP}")
    print(f"ZIP 大小：{ZIP.stat().st_size / 1024 / 1024:.1f} MB")
    print(f"SHA256：{digest.hexdigest()}")


if __name__ == "__main__":
    main()
