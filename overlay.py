"""
Video ustiga hook yozuvi (rasmdagidek: oq qalin matn, qora yumaloq fon, rangli emoji).
Pillow bilan PNG chiziladi, ffmpeg bilan ustiga qo'yiladi.
"""
import re
import textwrap
import uuid
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).parent
TEXT_FONT = HERE / "fonts" / "Montserrat.ttf"
EMOJI_FONTS = [
    "/usr/share/fonts/noto/NotoColorEmoji.ttf",
    "/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf",
]
EMOJI_RE = re.compile(
    "([\U0001F000-\U0001FAFF☀-➿⬀-⯿⌀-⏿️‍⃣\U0001F1E6-\U0001F1FF]+)"
)


def _text_font(size: int) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(TEXT_FONT), size)
    try:
        f.set_variation_by_name("ExtraBold")
    except Exception:
        pass
    return f


def _emoji_font():
    for p in EMOJI_FONTS:
        if Path(p).exists():
            return ImageFont.truetype(p, 109)  # NotoColorEmoji faqat 109 px
    return None


def _segments(line: str):
    for part in EMOJI_RE.split(line):
        if part:
            yield part, bool(EMOJI_RE.fullmatch(part))


def _measure(line, tf, ef, size):
    w = 0
    for seg, is_emoji in _segments(line):
        if is_emoji and ef:
            w += int(size * 1.15) * max(1, len([c for c in seg if c not in "️‍"]))
        else:
            w += tf.getlength(seg)
    return int(w)


def render_png(text: str, width: int, out: Path) -> Path:
    """Matnni video eniga mos shaffof PNG qilib chizadi."""
    size = max(int(width * 0.055), 24)   # 15% kichikroq
    tf, ef = _text_font(size), _emoji_font()
    lines = textwrap.wrap(re.sub(r"\s+", " ", text).strip(), width=20)[:3] or [""]
    pad_x, pad_y = int(size * 0.55), int(size * 0.32)
    line_h = int(size * 1.25)
    gap = int(size * 0.12)
    widths = [_measure(l, tf, ef, size) for l in lines]
    H = len(lines) * (line_h + 2 * pad_y) + (len(lines) - 1) * gap + 10
    img = Image.new("RGBA", (width, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    y = 5
    for line, lw in zip(lines, widths):
        bw = lw + 2 * pad_x
        x0 = (width - bw) // 2
        d.rounded_rectangle((x0, y, x0 + bw, y + line_h + 2 * pad_y), radius=int(size * 0.45), fill=(0, 0, 0, 235))
        x = x0 + pad_x
        ty = y + pad_y
        for seg, is_emoji in _segments(line):
            if is_emoji and ef:
                es = int(size * 1.1)
                for ch in [c for c in seg if c not in "️‍"]:
                    tmp = Image.new("RGBA", (140, 140), (0, 0, 0, 0))
                    ImageDraw.Draw(tmp).text((0, 0), ch, font=ef, embedded_color=True)
                    bbox = tmp.getbbox()
                    if bbox:
                        tmp = tmp.crop(bbox).resize((es, es), Image.LANCZOS)
                        img.alpha_composite(tmp, (int(x), ty + int(line_h * 0.08)))
                    x += int(size * 1.15)
            else:
                d.text((x, ty + int(size * 0.05)), seg, font=tf, fill="white")
                x += tf.getlength(seg)
        y += line_h + 2 * pad_y + gap
    img.save(out)
    return out


SHOW_SEC = 6                         # yozuv faqat boshidagi 6 soniyada
SAFE_TOP, SAFE_BOTTOM = 0.11, 0.80   # Instagram yuqori yozuvi va pastki interfeysi
DEFAULT_HEAD = (0.14, 0.42)          # yuz aniqlanmasa — oddiy "gapiruvchi bosh" kadri


def place(box_h: float, avoid: list[tuple[float, float]] | None) -> float:
    """Yozuv blokining yuqori chetini (0..1) tanlaydi: boshni va subtitrlarni yopmasin.
    Avval bosh tepasidan joy qidiriladi, sig'masa — iyakdan pastga."""
    bands = [(max(a - 0.02, 0), min(b + 0.015, 1)) for a, b in (avoid or [DEFAULT_HEAD])]
    step = 0.005
    cands = []
    y = SAFE_TOP
    while y + box_h <= SAFE_BOTTOM + 1e-9:
        cands.append(y)
        y += step
    if not cands:
        return SAFE_TOP
    def overlap(t):
        return sum(max(0.0, min(t + box_h, b) - max(t, a)) for a, b in bands)
    free = [t for t in cands if overlap(t) == 0]
    if free:
        head = min(bands, key=lambda ab: ab[0])
        above = [t for t in free if t + box_h <= head[0]]
        if above:
            return above[-1]            # boshga yaqin, lekin ustiga chiqmaydi
        below = [t for t in free if t >= head[1]]
        return below[0] if below else free[0]
    return min(cands, key=overlap)      # joy yo'q — eng kam yopadigan joy


async def apply(video: Path, text: str, work: Path, run, probe, avoid=None, y: float | None = None) -> Path:
    """Videoga yozuvni qo'yadi: bosh va subtitrlarni yopmaydigan joyga."""
    info = await probe(video)
    png = render_png(text, info["width"], work / f"ov_{uuid.uuid4().hex[:6]}.png")
    from PIL import Image
    with Image.open(png) as im:
        box_h = im.height / max(info["height"], 1)
    top = place(box_h, avoid)
    out = work / f"{video.stem}_hook.mp4"
    await run(
        "ffmpeg", "-y", "-v", "error", "-i", str(video), "-loop", "1", "-framerate", "30", "-t", str(SHOW_SEC), "-i", str(png),
        "-filter_complex", f"[1:v]format=rgba,fade=t=out:st={SHOW_SEC - 0.4}:d=0.4:alpha=1[o];"
                           f"[0:v][o]overlay=(W-w)/2:H*{top:.4f}:format=auto:enable='lt(t,{SHOW_SEC})',format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
        "-c:a", "copy", "-movflags", "+faststart", str(out),
    )
    video.unlink(missing_ok=True)
    return out
