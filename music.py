"""
Muzika kutubxonasi va videoga fon muzikasi qo'yish.
Ovoz (gap) saqlanadi, muzika past ovozda; gap bo'lganda muzika avtomatik pasayadi (ducking).
"""
import json
import random
import uuid
from pathlib import Path

import config

MUSIC_DIR = Path(config.DATA_DIR) / "music"


def tracks() -> list[Path]:
    if not MUSIC_DIR.exists():
        return []
    return sorted(p for p in MUSIC_DIR.iterdir() if p.suffix.lower() in (".mp3", ".m4a", ".aac", ".ogg", ".wav", ".opus", ".flac"))


def pick(n: int) -> list[Path]:
    """n ta nusxaga — iloji boricha takrorlanmaydigan treklar."""
    t = tracks()
    if not t:
        return []
    random.shuffle(t)
    return [t[i % len(t)] for i in range(n)]


async def _duration(path: Path, run) -> float:
    out = await run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path))
    return float(json.loads(out)["format"].get("duration") or 0)


async def apply(video: Path, track: Path, work: Path, run, has_audio: bool, volume: float) -> Path:
    vdur = await _duration(video, run)
    mdur = await _duration(track, run)
    # trekning tasodifiy joyidan boshlaymiz (boshidagi sokin joyni o'tkazib)
    start = random.uniform(0, max(mdur - vdur - 2, 0)) if mdur > vdur + 4 else 0
    fade_st = max(vdur - 1.5, 0)
    out = work / f"{video.stem}_m{uuid.uuid4().hex[:4]}.mp4"
    music = (f"[1:a]atrim=start={start:.2f},asetpts=PTS-STARTPTS,"
             f"volume={volume:.2f},afade=t=out:st={fade_st:.2f}:d=1.5[m]")
    if has_audio:
        # gap paytida muzika pasayadi (sidechain), keyin ovoz bilan aralashtiriladi
        fc = (f"{music};[0:a]asplit=2[v1][v2];"
              "[m][v1]sidechaincompress=threshold=0.03:ratio=8:attack=20:release=400[md];"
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
