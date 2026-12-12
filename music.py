"""
Muzika kutubxonasi (papkalar bilan) va videoga fon muzikasi qo'yish.
Ovoz (gap) saqlanadi, muzika past ovozda; gap bo'lganda muzika avtomatik pasayadi (ducking).

/data/music/<papka>/trek.mp3
"""
import array
import asyncio
import json
import math
import random
import shutil
import uuid
from pathlib import Path

import config

MUSIC_DIR = Path(config.DATA_DIR) / "music"
EXPERT = "Ekspert videolar uchun"
OTHER = "Boshqa"
INBOX = "Yangi (saralanmagan)"
AUDIO_EXT = (".mp3", ".m4a", ".aac", ".ogg", ".wav", ".opus", ".flac")
STATE = MUSIC_DIR / "_upload.json"


def _migrate():
    """Eski versiyada papkasiz saqlangan treklar -> 'Boshqa'."""
    if not MUSIC_DIR.exists():
        return
    loose = [p for p in MUSIC_DIR.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXT]
    if loose:
        (MUSIC_DIR / OTHER).mkdir(parents=True, exist_ok=True)
        for p in loose:
            shutil.move(str(p), MUSIC_DIR / OTHER / p.name)


def folders() -> dict[str, list[Path]]:
    _migrate()
    out = {}
    if MUSIC_DIR.exists():
        for d in sorted(p for p in MUSIC_DIR.iterdir() if p.is_dir()):
            t = sorted(p for p in d.iterdir() if p.suffix.lower() in AUDIO_EXT)
            if t:
                out[d.name] = t
    return out


def tracks(folder: str | None = None) -> list[Path]:
    f = folders()
    if folder:
        return f.get(folder, [])
    return [p for ts in f.values() for p in ts]


def pick(n: int, folder: str | None = None) -> list[Path]:
    t = tracks(folder)
    if not t:
        return []
    random.shuffle(t)
    return [t[i % len(t)] for i in range(n)]


# ---- yuklash rejimi: /papka -> keyingi audio/video fayllar shu papkaga ----
def upload_folder() -> str | None:
    try:
        return json.loads(STATE.read_text()).get("folder")
    except Exception:
        return None


def set_upload_folder(name: str | None):
    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    if name:
        STATE.write_text(json.dumps({"folder": name}))
    else:
        STATE.unlink(missing_ok=True)


def safe_name(name: str) -> str:
    name = name.replace("/", "_").replace("\\", "_").strip() or f"{uuid.uuid4().hex[:6]}.mp3"
    return name


async def extract_audio(video: Path, dst: Path, run) -> Path:
    """mp4 dan audio (mp3) ajratib olish."""
    dst = dst.parent / (dst.name + ".mp3")
    await run("ffmpeg", "-y", "-v", "error", "-i", str(video), "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(dst))
    return dst


async def _duration(path: Path, run) -> float:
    out = await run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path))
    return float(json.loads(out)["format"].get("duration") or 0)



STEP = 0.5  # energiya o'lchash qadami, soniya


async def _energy(track: Path) -> list[float]:
    """Trekning har 0.5 s dagi ovoz kuchi (RMS). Natija trek yonida keshlanadi."""
    cache = track.with_name(track.name + ".energy.json")
    if cache.exists():
        try:
            return json.loads(cache.read_text())
        except Exception:
            pass
    sr = 4000
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-i", str(track), "-ac", "1", "-ar", str(sr), "-f", "s16le", "-",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    raw, _ = await proc.communicate()
    a = array.array("h"); a.frombytes(raw[: len(raw) // 2 * 2])
    n = int(sr * STEP)
    out = []
    for i in range(0, len(a) - n + 1, n):
        seg = a[i:i + n]
        out.append(round(math.sqrt(sum(x * x for x in seg) / n), 1))
    try:
        cache.write_text(json.dumps(out))
    except Exception:
        pass
    return out


async def best_start(track: Path, vdur: float, mdur: float) -> float:
    """Ekspert reelslaridagidek: muzika 1-soniyadanoq "ichida" bo'lsin — jim/past intro tashlanadi,
    video uzunligidagi eng bir tekis va to'liq qismdan boshlanadi (keskin drop/pasayishsiz)."""
    try:
        e = await _energy(track)
    except Exception:
        e = []
    if len(e) < 4:
        return 0.0
    loud = sorted(x for x in e if x > 0)
    med = loud[len(loud) // 2] if loud else 0
    if med <= 0:
        return 0.0
    # 1) asosiy qism qayerdan boshlanadi: kuch mediana*0.6 dan oshgan birinchi joy (intro tashlanadi)
    body = next((i for i, x in enumerate(e) if x >= 0.6 * med), 0)
    w = max(int(vdur / STEP), 1)
    last = len(e) - w
    if last <= body:  # trek qisqa — asosiy qism boshidan (oxirida loop bo'ladi)
        return round(body * STEP, 2)
    # 2) oyna bahosi: o'rtacha kuch yuqori, lekin keskin sakrash/pasayish kam (nutq ostida bir tekis fon)
    cands = []
    for i in range(body, last + 1):
        win = e[i:i + w]
        mean = sum(win) / w
        dips = sum(1 for x in win if x < 0.45 * med)
        cands.append((mean * (1 - dips / w), i))
    best = max(c for c, _ in cands)
    good = [i for c, i in cands if c >= 0.9 * best]
    # nusxalar bir xil bo'lmasin: munosib joylardan tasodifiy, lekin taktga yaqin (0.5 s)
    return round(random.choice(good) * STEP, 2)


async def apply(video: Path, track: Path, work: Path, run, has_audio: bool, volume: float) -> Path:
    vdur = await _duration(video, run)
    mdur = await _duration(track, run)
    start = await best_start(track, vdur, mdur)
    fade_st = max(vdur - 1.5, 0)
    out = work / f"{video.stem}_m{uuid.uuid4().hex[:4]}.mp4"
    # Har trek bir xil balandlikka keltiriladi (loudnorm), keyin nutq ostida ~5-6 dB pastroq turadi
    target = -19 if has_audio else -14
    music = (f"[1:a]atrim=start={start:.2f},asetpts=PTS-STARTPTS,"
             f"loudnorm=I={target}:TP=-2:LRA=11,aresample=48000,"
             f"volume={volume:.2f},afade=t=in:st=0:d=0.3,afade=t=out:st={fade_st:.2f}:d=1.5[m]")
    if has_audio:
        fc = (f"{music};[0:a]asplit=2[v1][v2];"
              "[m][v1]sidechaincompress=threshold=0.05:ratio=3:attack=30:release=500[md];"
              "[v2][md]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]")
    else:
        fc = music.replace("[m]", "[a]")
    await run(
        "ffmpeg", "-y", "-v", "error", "-i", str(video), "-stream_loop", "-1", "-i", str(track),
        "-filter_complex", fc, "-map", "0:v", "-map", "[a]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-t", f"{vdur:.2f}", "-movflags", "+faststart", str(out),
    )
    video.unlink(missing_ok=True)
    return out


# ---- Gemini bilan saralash ----
SORT_PROMPT = """You are a music supervisor for Uzbek "expert" talking-head Instagram Reels.
Reference creators: Asror Iskandarov (energetic trend/profile analysis, numbered reasons, ~1.9 words/s),
Humoyun Sobirov (short punchy podcast clips, results + numbers, fast 2.4 words/s),
Shaha Dolimov (slow, reflective life lessons, stories, metaphors).
In these videos the SPEECH is the main thing; music is only a quiet background bed.

Listen to this track and decide if it fits as background music for such expert videos.
Good fit: instrumental (no vocals or only wordless pads), steady, not too busy, does not fight with speech
(lo-fi, corporate/motivational, ambient, cinematic piano/strings, light hip-hop beat).
Bad fit: sung lyrics/rap vocals, meme/comedy sounds, aggressive drops, very loud EDM, festive/kids music.

Return ONLY JSON:
{"fits_expert": true, "vocals": false, "mood": "energetik" | "o'ychan" | "motivatsion" | "boshqa",
 "best_for": "Asror" | "Humoyun" | "Shaha" | "hech biri", "reason": "<one short Uzbek sentence>"}"""


async def classify(track: Path, work: Path, run, gemini, parse) -> dict:
    """Trekning 45 soniyalik parchasini Gemini'ga eshittiradi."""
    import base64
    clip = work / f"probe_{uuid.uuid4().hex[:6]}.mp3"
    dur = await _duration(track, run)
    st = max(min(dur * 0.3, dur - 45), 0)
    await run("ffmpeg", "-y", "-v", "error", "-ss", f"{st:.1f}", "-i", str(track), "-t", "45",
              "-ac", "1", "-c:a", "libmp3lame", "-b:a", "64k", str(clip))
    body = {
        "contents": [{"parts": [
            {"inline_data": {"mime_type": "audio/mpeg", "data": base64.b64encode(clip.read_bytes()).decode()}},
            {"text": SORT_PROMPT},
        ]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }
    data = await gemini(body)
    text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
    clip.unlink(missing_ok=True)
    return parse(text)
