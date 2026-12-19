"""Generate the Vex profile picture and animated description GIF in assets/brand/."""
import math
import os
import sys

from PIL import Image, ImageDraw, ImageFilter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import address_card as ac  # noqa: E402

OUT = os.path.join(ROOT, "assets", "brand")
GW, GH = 640, 360
ACCENT = ac.BANNER_ACCENTS["welcome"]
TAGLINES = ["Your crypto, one chat away"]


def ease(t):
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def backdrop():
    img = Image.new("RGB", (GW, GH), ac.BG)
    d = ImageDraw.Draw(img)
    for x in range(0, GW, 24):
        d.line([(x, 0), (x, GH)], fill=ac.GRID)
    for y in range(0, GH, 24):
        d.line([(0, y), (GW, y)], fill=ac.GRID)
    mask = Image.new("L", (GW, GH), 0)
    ImageDraw.Draw(mask).ellipse([-40, -60, 380, 360], fill=80)
    return Image.composite(Image.new("RGB", (GW, GH), ACCENT), img, mask.filter(ImageFilter.GaussianBlur(70)))


def frame(i, n, base, tile, logos):
    t = i / n
    img = base.copy()
    d = ImageDraw.Draw(img)
    # Emblem pops in, then floats gently
    s = ease(t / 0.18)
    bob = math.sin(2 * math.pi * t) * 4
    size = max(1, int(tile.width * (0.6 + 0.4 * s)))
    if s > 0:
        tl = tile.resize((size, size), Image.LANCZOS)
        a = tl.getchannel("A").point(lambda v: int(v * s))
        tl.putalpha(a)
        img.paste(tl, (150 - size // 2, int(150 - size // 2 + bob)), tl)
    # Title slides in
    p = ease((t - 0.12) / 0.2)
    if p > 0:
        col = tuple(int(ac.BG[k] + (ac.TEXT[k] - ac.BG[k]) * p) for k in range(3))
        x0 = 262 + (1 - p) * 40
        big = ac._font("Inter.ttf", 92, b"ExtraBold")
        d.text((x0, 182), "Vex", font=big, fill=col, anchor="ls")
        soft = tuple(int(ac.BG[k] + (141, 147, 179)[k] * p - ac.BG[k] * p) for k in range(3))
        x1 = x0 + d.textlength("Vex", font=big) + 14
        small = ac._font("Inter.ttf", 24, b"Bold")
        for ch in "WALLET":
            d.text((x1, 160), ch, font=small, fill=soft, anchor="ls")
            x1 += d.textlength(ch, font=small) + 7
        d.rounded_rectangle([266, 196, 266 + int(84 * p), 202], radius=3, fill=ACCENT)
    q = ease((t - 0.24) / 0.2)
    if q > 0:
        col = tuple(int(ac.BG[k] + (ac.SOFT[k] - ac.BG[k]) * q) for k in range(3))
        d.text((266, 216), "Secure Multi-Chain Wallet", font=ac._font("Inter.ttf", 24, b"Medium"), fill=col)
    # Taglines fade in one after another
    slot = (1 - 0.34) / len(TAGLINES)
    for k, line in enumerate(TAGLINES):
        u = (t - 0.34) / slot - k
        if u < 0 or (u >= 1 and k < len(TAGLINES) - 1):
            continue
        fade_in = ease(u / 0.25)
        fade_out = 1 - ease((u - 0.78) / 0.22) if k < len(TAGLINES) - 1 else 1
        p = fade_in * fade_out
        if p <= 0:
            continue
        col = tuple(int(ac.BG[j] + (ac.TEXT[j] - ac.BG[j]) * p) for j in range(3))
        dot = tuple(int(ac.BG[j] + (ACCENT[j] - ac.BG[j]) * p) for j in range(3))
        font = ac._font("SpaceGrotesk.ttf", 30, b"Bold")
        y = 300 + (1 - fade_in) * 14
        w = d.textlength(line, font=font)
        x = (GW - w) / 2 + 12
        d.ellipse([x - 26, y - 6, x - 14, y + 6], fill=dot)
        d.text((x, y), line, font=font, fill=col, anchor="lm")
    d.text((GW - 22, GH - 18), "@UseVexBot", font=ac._font("Inter.ttf", 16, b"Bold"), fill=ac.TEXT, anchor="rm")
    return img


def make_gif(path, n=40, ms=100, size=(GW, GH)):
    """Every frame is stored at the full size: BotFather rejects GIFs whose frames are
    cropped to the changed area ("GIF dimensions are invalid")."""
    import subprocess
    import tempfile
    base = backdrop()
    tile = ac._glyph_tile("welcome", 150, ACCENT)
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(n):
            img = frame(i, n, base, tile, None)
            if img.size != size:
                img = img.resize(size, Image.LANCZOS)
            img.save(os.path.join(tmp, f"f{i:03d}.png"))
        for _ in range(1600 // ms):
            img.save(os.path.join(tmp, f"f{n + _:03d}.png"))
        subprocess.run([
            "ffmpeg", "-v", "error", "-y", "-framerate", f"{1000 / ms:.4f}",
            "-i", os.path.join(tmp, "f%03d.png"),
            "-vf", "split[a][b];[a]palettegen=max_colors=96:reserve_transparent=0[p];"
                   "[b][p]paletteuse=dither=none:diff_mode=none",
            "-gifflags", "-offsetting-transdiff", "-loop", "0", path,
        ], check=True)


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "profile.png"), "wb") as f:
        f.write(ac.render_profile_picture(640))
    make_gif(os.path.join(OUT, "description.gif"))
    make_gif(os.path.join(OUT, "description_960.gif"), size=(960, 540))
    for name in os.listdir(OUT):
        print(name, os.path.getsize(os.path.join(OUT, name)))
