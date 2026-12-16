"""
Videoning unikal nusxalarini yasash.

Ikki rejim:
  lossless — kadrlarga umuman tegmaydi (-c copy). Faqat metadata, konteyner
             va fayl xeshi o'zgaradi. Sifat 100% bir xil.
  light    — har bir dublikat uchun alohida, odam ko'zi va qulog'iga sezilmaydigan
             o'zgarishlar (rang toni/harorati/hue, ovoz detsibeli dB + mikro-EQ/pitch,
             1-2.2% crop, tezlik ±1.5%, yengil shovqin, GOP va metadata) +
             deyarli yo'qotishsiz kodlash (CRF 16).
"""
import asyncio
import json
import logging
import random
import string
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

# Har bir dublikatga turlicha, lekin ko'zga sezilmaydigan rang tonlari (RGB ±1-2%)
_TONE_PRESETS = [
    {"name": "warm", "hue": 2.2, "rs": 0.016, "gs": 0.004, "bs": -0.016},
    {"name": "cool", "hue": -2.2, "rs": -0.016, "gs": 0.002, "bs": 0.016},
    {"name": "crisp", "hue": -1.4, "rs": -0.012, "gs": 0.011, "bs": 0.010},
    {"name": "amber", "hue": 1.6, "rs": 0.014, "gs": 0.009, "bs": -0.015},
    {"name": "rose", "hue": -2.6, "rs": 0.013, "gs": -0.011, "bs": 0.011},
    {"name": "emerald", "hue": 2.6, "rs": -0.010, "gs": 0.014, "bs": -0.009},
]

_CROP_ANCHORS = [
    (0.0, 0.0),
    (1.0, 0.0),
    (0.0, 1.0),
    (1.0, 1.0),
    (0.5, 0.15),
    (0.5, 0.85),
]

_DB_BUCKETS = [-1.15, -0.70, -0.35, 0.40, 0.80, 1.15]
_SPEED_BUCKETS = [0.986, 0.991, 0.996, 1.005, 1.010, 1.015]
_EQ_FREQS = [220, 480, 950, 2100, 4200, 6800]
_GOP_OFFSETS = [-6, -3, 0, 3, 6, 9]


async def _run(*args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"{args[0]} xato: {err.decode(errors='ignore')[-800:]}")
    return out.decode(errors="ignore")


async def probe(path: Path) -> dict:
    out = await _run(
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_streams", "-show_format", str(path),
    )
    data = json.loads(out)
    v = next(s for s in data["streams"] if s["codec_type"] == "video")
    a = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    num, den = (v.get("r_frame_rate") or "30/1").split("/")
    fps = float(num) / float(den or 1)
    if fps <= 0 or fps > 240:
        fps = 30.0
    return {
        "width": int(v["width"]),
        "height": int(v["height"]),
        "fps": fps,
        "duration": float(data["format"].get("duration", 0)),
        "bitrate": int(data["format"].get("bit_rate", 0) or 0),
        "has_audio": a is not None,
        "sample_rate": int((a or {}).get("sample_rate") or 48000),
    }


def _random_meta() -> list[str]:
    rnd = "".join(random.choices(string.ascii_letters + string.digits, k=12))
    t = datetime.now(timezone.utc) - timedelta(minutes=random.randint(5, 60 * 24 * 20))
    return [
        "-map_metadata", "-1",
        "-metadata", f"title={rnd}",
        "-metadata", f"comment={uuid.uuid4()}",
        "-metadata", f"creation_time={t.strftime('%Y-%m-%dT%H:%M:%S.000000Z')}",
        "-metadata", f"encoder={random.choice(['Lavf60.16.100', 'Lavf61.1.100', 'Lavf59.27.100', 'Lavf60.3.100'])}",
    ]


def _spaced_values(count: int, lo: float, hi: float) -> list[float]:
    """[lo, hi] oralig'ini count ta bir-biridan uzoq bo'lakka ajratib aralashtiradi."""
    if count <= 1:
        return [random.uniform(lo, hi)]
    step = (hi - lo) / count
    vals = [random.uniform(lo + i * step, lo + (i + 1) * step) for i in range(count)]
    random.shuffle(vals)
    return vals


def _build_profiles(count: int) -> list[dict]:
    """Har bir dublikat uchun o'zaro takrorlanmaydigan vizual va audio profil tuzadi."""
    tones = _TONE_PRESETS[:]
    anchors = _CROP_ANCHORS[:]
    dbs = _DB_BUCKETS[:]
    speeds = _SPEED_BUCKETS[:]
    eq_freqs = _EQ_FREQS[:]
    gop_offsets = _GOP_OFFSETS[:]
    for pool in (tones, anchors, dbs, speeds, eq_freqs, gop_offsets):
        random.shuffle(pool)

    brights = _spaced_values(count, -0.016, 0.016)
    contrasts = _spaced_values(count, 0.986, 1.020)
    sats = _spaced_values(count, 0.978, 1.032)
    gammas = _spaced_values(count, 0.984, 1.018)
    crops = _spaced_values(count, 0.010, 0.022)

    profiles = []
    for i in range(count):
        tone = tones[i % len(tones)]
        anchor = anchors[i % len(anchors)]
        db = dbs[i % len(dbs)] + random.uniform(-0.08, 0.08)
        speed = speeds[i % len(speeds)] + random.uniform(-0.001, 0.001)
        pitch = random.uniform(0.9965, 1.0035)
        if abs(pitch - 1.0) < 0.001:
            pitch = 1.0025 if i % 2 == 0 else 0.9975
        profiles.append({
            "tone_name": tone["name"],
            "hue": tone["hue"] + random.uniform(-0.3, 0.3),
            "rs": tone["rs"] + random.uniform(-0.002, 0.002),
            "gs": tone["gs"] + random.uniform(-0.002, 0.002),
            "bs": tone["bs"] + random.uniform(-0.002, 0.002),
            "rm": tone["rs"] * 0.7 + random.uniform(-0.002, 0.002),
            "gm": tone["gs"] * 0.7 + random.uniform(-0.002, 0.002),
            "bm": tone["bs"] * 0.7 + random.uniform(-0.002, 0.002),
            "bright": brights[i],
            "contrast": contrasts[i],
            "sat": sats[i],
            "gamma": gammas[i],
            "crop": crops[i],
            "anchor": anchor,
            "speed": speed,
            "pitch": pitch,
            "db": db,
            "hp": random.randint(28, 45),
            "lp": random.randint(17200, 18800),
            "eq_f": eq_freqs[i % len(eq_freqs)],
            "eq_g": (0.55 if i % 2 == 0 else -0.55) + random.uniform(-0.15, 0.15),
            "noise": 1 if i % 2 == 0 else 2,
            "gop_offset": gop_offsets[i % len(gop_offsets)],
        })
    return profiles


async def _make_lossless(src: Path, dst: Path) -> None:
    await _run(
        "ffmpeg", "-y", "-v", "error", "-i", str(src),
        "-map", "0:v:0", "-map", "0:a?",
        "-c", "copy",
        *_random_meta(),
        "-movflags", "+faststart",
        str(dst),
    )


async def _make_light(src: Path, dst: Path, info: dict, prof: dict) -> None:
    w, h = info["width"], info["height"]
    c = prof["crop"]
    cw = max(int(w * (1 - c)) // 2 * 2, 2)
    ch = max(int(h * (1 - c)) // 2 * 2, 2)
    ax, ay = prof["anchor"]
    cx = int((w - cw) * ax)
    cy = int((h - ch) * ay)

    vf = (
        f"crop={cw}:{ch}:{cx}:{cy},"
        f"scale={w}:{h}:flags=lanczos,"
        f"eq=brightness={prof['bright']:.4f}:contrast={prof['contrast']:.4f}"
        f":saturation={prof['sat']:.4f}:gamma={prof['gamma']:.4f},"
        f"hue=h={prof['hue']:.2f},"
        f"colorbalance=rs={prof['rs']:.4f}:gs={prof['gs']:.4f}:bs={prof['bs']:.4f}"
        f":rm={prof['rm']:.4f}:gm={prof['gm']:.4f}:bm={prof['bm']:.4f},"
        f"noise=alls={prof['noise']}:allf=t,"
        f"setpts=PTS/{prof['speed']:.5f},"
        f"format=yuv420p"
    )
    maxrate = max(info["bitrate"] * 2, 12_000_000)
    gop = max(int(round(info["fps"] * 2)) + prof["gop_offset"], 24)

    args = [
        "ffmpeg", "-y", "-v", "error", "-i", str(src),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "slow", "-crf", "16",
        "-g", str(gop),
        "-maxrate", str(maxrate), "-bufsize", str(maxrate * 2),
        "-profile:v", "high", "-pix_fmt", "yuv420p",
    ]
    if info["has_audio"]:
        sr = info["sample_rate"]
        target_rate = max(int(round(sr * prof["pitch"])), 8000)
        atempo = prof["speed"] / prof["pitch"]
        af = (
            f"highpass=f={prof['hp']},"
            f"lowpass=f={prof['lp']},"
            f"equalizer=f={prof['eq_f']}:t=q:w=1.2:g={prof['eq_g']:.2f},"
            f"asetrate={target_rate},aresample={sr},"
            f"atempo={atempo:.5f},"
            f"volume={prof['db']:+.2f}dB,"
            f"alimiter=limit=0.98:attack=5:release=50"
        )
        args += [
            "-af", af,
            "-c:a", "aac", "-b:a", "256k", "-ar", "48000",
        ]
    else:
        args += ["-an"]
    args += [*_random_meta(), "-movflags", "+faststart", str(dst)]
    await _run(*args)


async def make_variants(src: Path, count: int, mode: str, out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    info = await probe(src)
    profiles = _build_profiles(count) if mode != "lossless" else []
    result = []
    for i in range(count):
        dst = out_dir / f"v{i + 1}_{uuid.uuid4().hex[:8]}.mp4"
        if mode == "lossless":
            await _make_lossless(src, dst)
        else:
            p = profiles[i]
            log.info(
                "Variant %d/%d: tone=%s hue=%.2f° db=%+.2fdB speed=%.4f crop=%.2f%%",
                i + 1, count, p["tone_name"], p["hue"], p["db"], p["speed"], p["crop"] * 100,
            )
            await _make_light(src, dst, info, p)
        result.append(dst)
    return result
