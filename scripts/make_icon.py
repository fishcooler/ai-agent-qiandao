"""生成应用和托盘图标；只需在修改图标设计时运行。"""
from pathlib import Path

from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
ASSETS.mkdir(exist_ok=True)

size = 256
image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
draw = ImageDraw.Draw(image)
# 蓝色圆角底、浅色日历页和绿色对勾，缩到托盘 16px 仍能辨认。
draw.rounded_rectangle((8, 8, 248, 248), radius=58, fill="#2563EB")
draw.rounded_rectangle((48, 53, 208, 211), radius=26, fill="#FFFFFF")
draw.rounded_rectangle((48, 53, 208, 99), radius=24, fill="#BFDBFE")
draw.rectangle((48, 77, 208, 100), fill="#BFDBFE")
for x in (82, 174):
    draw.rounded_rectangle((x - 8, 36, x + 8, 73), radius=7, fill="#DBEAFE")
draw.line((82, 144, 114, 174, 179, 116), fill="#16A36A", width=20, joint="curve")
draw.ellipse((70, 132, 94, 156), fill="#16A36A")
draw.ellipse((167, 104, 191, 128), fill="#16A36A")

image.save(ASSETS / "icon.png")
image.save(ASSETS / "icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print(ASSETS / "icon.png")
print(ASSETS / "icon.ico")
