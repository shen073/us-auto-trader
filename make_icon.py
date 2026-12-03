"""Draws assets/icon.ico and assets/icon.png (run once; needs Pillow)."""
import os

from PIL import Image, ImageDraw, ImageFilter

S = 1024  # draw large, scale down for smooth edges
GREEN, BG, BG2, GRID = (63, 185, 80), (22, 27, 34), (13, 17, 23), (48, 54, 61)


def draw():
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    # background: rounded square with a subtle vertical gradient
    grad = Image.new("RGBA", (S, S))
    gd = ImageDraw.Draw(grad)
    for y in range(S):
        t = y / S
        gd.line([(0, y), (S, y)], fill=tuple(int(BG[i] * (1 - t) + BG2[i] * t) for i in range(3)) + (255,))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([24, 24, S - 24, S - 24], radius=210, fill=255)
    img.paste(grad, (0, 0), mask)
    d = ImageDraw.Draw(img)

    # faint grid
    for k in range(1, 4):
        y = 230 + k * 160
        d.line([(170, y), (S - 170, y)], fill=GRID + (255,), width=10)

    # rising price line + soft area under it
    pts = [(170, 760), (330, 640), (450, 690), (600, 500), (720, 560), (850, 300)]
    area = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(area).polygon(pts + [(850, 830), (170, 830)], fill=GREEN + (70,))
    img.alpha_composite(area)
    glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(glow).line(pts, fill=GREEN + (150,), width=70, joint="curve")
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(28)))
    d = ImageDraw.Draw(img)
    d.line(pts, fill=GREEN + (255,), width=58, joint="curve")
    for x, y in pts[:-1]:
        d.ellipse([x - 29, y - 29, x + 29, y + 29], fill=GREEN + (255,))

    # arrow head, aligned with the last segment
    (x0, y0), (x1, y1) = pts[-2], pts[-1]
    L = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
    ux, uy = (x1 - x0) / L, (y1 - y0) / L          # direction
    px, py = -uy, ux                                # perpendicular
    tip = (x1 + ux * 120, y1 + uy * 120)
    bx, by = x1 - ux * 40, y1 - uy * 40
    d.polygon([tip, (bx + px * 100, by + py * 100), (bx - px * 100, by - py * 100)], fill=GREEN + (255,))
    return img


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    os.makedirs(os.path.join(here, "assets"), exist_ok=True)
    big = draw()
    big.resize((256, 256), Image.LANCZOS).save(os.path.join(here, "assets", "icon.png"))
    big.resize((256, 256), Image.LANCZOS).save(
        os.path.join(here, "assets", "icon.ico"), sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print("wrote assets/icon.ico and assets/icon.png")
