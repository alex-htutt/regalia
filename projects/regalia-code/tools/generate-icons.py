"""Regenerate Regalia Code's SVG, PNG, ICO and ICNS branding with Pillow.

Run from the project folder with Python 3: py -3 tools/generate-icons.py
The SVG and bitmap exports share the same geometry and palette.
"""

from pathlib import Path

from PIL import Image, ImageDraw


ROOT = Path(__file__).resolve().parents[1]
RESOURCES = ROOT / "overlay" / "resources"
CONTOURS = [
    [(96, 174), (184, 238), (256, 130), (328, 238), (416, 174), (380, 366), (132, 366)],
    [(232, 254), (212, 238), (170, 278), (212, 318), (232, 302), (206, 278)],
    [(280, 254), (300, 238), (342, 278), (300, 318), (280, 302), (306, 278)],
]
MARK = " ".join("M" + " L".join(f"{x} {y}" for x, y in polygon) + " Z" for polygon in CONTOURS)


def gradient(size, top, bottom):
    image = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(image)
    for y in range(size):
        ratio = y / (size - 1)
        color = tuple(round(a + (b - a) * ratio) for a, b in zip(top, bottom))
        draw.line((0, y, size, y), fill=(*color, 255))
    return image


def main():
    RESOURCES.mkdir(parents=True, exist_ok=True)
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="1024" height="1024" viewBox="0 0 512 512">
  <title>Regalia Code</title>
  <desc>A gold crown with code brackets cut into it, on a charcoal tile.</desc>
  <defs>
    <linearGradient id="tile" x1="0" y1="0" x2="0" y2="512" gradientUnits="userSpaceOnUse">
      <stop stop-color="#252522"/><stop offset="1" stop-color="#111211"/>
    </linearGradient>
    <linearGradient id="gold" x1="0" y1="0" x2="0" y2="512" gradientUnits="userSpaceOnUse">
      <stop stop-color="#f4d6a4"/><stop offset="1" stop-color="#c99554"/>
    </linearGradient>
  </defs>
  <rect x="16" y="16" width="480" height="480" rx="108" fill="url(#tile)"/>
  <path fill="url(#gold)" fill-rule="evenodd" d="{MARK}"/>
</svg>
'''
    (RESOURCES / "icon.svg").write_text(svg, encoding="utf-8")

    scale = 4
    size = 512 * scale
    tile_mask = Image.new("L", (size, size))
    ImageDraw.Draw(tile_mask).rounded_rectangle(
        (16 * scale, 16 * scale, 496 * scale, 496 * scale), radius=108 * scale, fill=255)
    icon = gradient(size, (37, 37, 34), (17, 18, 17))
    icon.putalpha(tile_mask)
    mark_mask = Image.new("L", (size, size))
    draw = ImageDraw.Draw(mark_mask)
    for index, polygon in enumerate(CONTOURS):
        draw.polygon([(x * scale, y * scale) for x, y in polygon], fill=255 if index == 0 else 0)
    gold = gradient(size, (244, 214, 164), (201, 149, 84))
    gold.putalpha(mark_mask)
    icon = Image.alpha_composite(icon, gold).resize((1024, 1024), Image.Resampling.LANCZOS)
    icon.save(RESOURCES / "icon.png")
    icon.save(RESOURCES / "icon.ico", sizes=[(n, n) for n in (16, 20, 24, 32, 40, 48, 64, 128, 256)])
    icon.save(RESOURCES / "icon.icns")

    for kind, color in {"dark": "#292929", "light": "#e5e5e5",
                        "hcDark": "#ffffff", "hcLight": "#000000"}.items():
        (RESOURCES / f"letterpress-{kind}.svg").write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 512 512">'
            f'<path fill="{color}" fill-rule="evenodd" d="{MARK}"/></svg>\n', encoding="utf-8")
    (ROOT / "overlay/extensions/regalia/media/regalia.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="64 64 384 384">'
        f'<path fill="currentColor" fill-rule="evenodd" d="{MARK}"/></svg>\n', encoding="utf-8")
    print("Generated SVG master, 1024px PNG, nine-size ICO, ICNS, sidebar and four watermarks.")


if __name__ == "__main__":
    main()
