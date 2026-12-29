"""SMA-1070: generate the PWA / home-screen icons from the brand OG image.

Crops the globe mark out of app/static/og-image.png (1200x630) into square
PNGs under app/static/icons/. The maskable icon uses a looser crop so the
globe stays inside the 80% safe zone when a launcher masks it to a circle.
The output is committed, so this only needs re-running when the brand image
changes. Needs Pillow (not an app dependency): python3 scripts/make_pwa_icons.py
"""
import os

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "app", "static", "og-image.png")
OUT = os.path.join(ROOT, "app", "static", "icons")

# Globe centre and radius in og-image.png (measured: ~170px radius).
CX, CY = 286, 330

# (file, size, half-width of the square crop around the globe)
ICONS = [
    ("icon-192.png", 192, 200),
    ("icon-512.png", 512, 200),
    ("icon-maskable-512.png", 512, 240),
    ("apple-touch-icon.png", 180, 215),
]


def main():
    os.makedirs(OUT, exist_ok=True)
    src = Image.open(SRC).convert("RGB")
    for name, size, half in ICONS:
        box = (CX - half, CY - half, CX + half, CY + half)
        src.crop(box).resize((size, size), Image.LANCZOS).save(
            os.path.join(OUT, name), optimize=True)
        print("wrote", name)


if __name__ == "__main__":
    main()
