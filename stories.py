"""
Instagram Stories: rasm/video to'plamini ko'rsatib, egasi "Joylash" tugmasini bosgandagina joylaydi.

Ikki yo'l bilan to'plam keladi:
  1) PC'dagi mjon-stories skili: POST /stories-upload (X-Secret: STORIES_SECRET yoki UPLOAD_SECRET)
     multipart, fayllar tartib bo'yicha (01.jpg, 02.mp4 ...), ixtiyoriy "mavzu" maydoni.
  2) Telegram: /stories -> rasm yoki videolarni fayl qilib tashlaysiz -> "Tayyor".
Ikkalasida ham bot ko'rikni Telegram'ga yuboradi; joylash faqat tugma bosilganda.
Fayllar Instagram yuklab olishi uchun /s/<to'plam>/<fayl> manzilida vaqtincha ochiq turadi.
"""
import asyncio
import hmac
import os
import random
import io
import json
import logging
import shutil
import uuid
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    InputMediaPhoto, InputMediaVideo, Message,
)
from PIL import Image, ImageOps

import config
from instagram import InstagramError

router = Router()
DIR = Path(config.DATA_DIR) / "stories"
OWNERS = Path(config.DATA_DIR) / "owner_chats.json"
MAX_ITEMS = 20
IMG_MAX = 8 * 1024 * 1024
VID_MAX = 100 * 1024 * 1024
COLLECT: dict[int, str] = {}       # chat_id -> to'plam id (Telegram orqali yig'ilayotgan)
PUBLISHING: set[str] = set()
# Stories orasidagi tanaffus (soniya): ekspertlardek bitta to'plam, har biri 3-4 daqiqada
GAP_MIN = int(os.getenv("STORIES_GAP_MIN", "180"))
GAP_MAX = int(os.getenv("STORIES_GAP_MAX", "240"))

# bot.py main() ichida to'ldiriladi
ctx = {"bot": None, "ig": None, "allowed": None, "public_base": ""}


def kb(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


# ---------- egasining chat'i (HTTP orqali kelgan ko'rikni qayerga yuborish) ----------
def remember_owner(chat_id: int):
    chats = owner_chats()
    if chat_id not in chats:
        chats.append(chat_id)
        OWNERS.parent.mkdir(parents=True, exist_ok=True)
        OWNERS.write_text(json.dumps(chats))


def owner_chats() -> list[int]:
    ids = [int(x) for x in config.ADMIN_IDS]
    if OWNERS.exists():
        try:
            ids += [int(x) for x in json.loads(OWNERS.read_text())]
        except Exception:
            pass
    return list(dict.fromkeys(ids))


# ---------- to'plam fayllari ----------
def batch_dir(bid: str) -> Path:
    return DIR / bid


def meta(bid: str) -> dict:
    p = batch_dir(bid) / "meta.json"
    return json.loads(p.read_text()) if p.exists() else {}


def save_meta(bid: str, m: dict):
    (batch_dir(bid) / "meta.json").write_text(json.dumps(m, ensure_ascii=False))


def items(bid: str) -> list[Path]:
    d = batch_dir(bid)
    return sorted([p for p in d.iterdir() if p.suffix in (".jpg", ".mp4")]) if d.exists() else []


def add_file(bid: str, raw: bytes, name: str) -> Path:
    """Rasmni 1080x1920 JPEG (sRGB) qiladi; videoni o'zgartirmasdan saqlaydi."""
    d = batch_dir(bid)
    d.mkdir(parents=True, exist_ok=True)
    n = len(items(bid)) + 1
    if n > MAX_ITEMS:
        raise ValueError(f"bir to'plamda {MAX_ITEMS} tadan ko'p bo'lmaydi")
    low = name.lower()
    if low.endswith((".mp4", ".mov")):
        if len(raw) > VID_MAX:
            raise ValueError("video 100 MB dan katta")
        dst = d / f"{n:02d}.mp4"
        dst.write_bytes(raw)
        return dst
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    if im.size != (1080, 1920):
        im = ImageOps.fit(im, (1080, 1920), Image.LANCZOS, centering=(0.5, 0.4))
    dst = d / f"{n:02d}.jpg"
    im.save(dst, "JPEG", quality=92, optimize=True)
    if dst.stat().st_size > IMG_MAX:
        im.save(dst, "JPEG", quality=80, optimize=True)
    return dst


# ---------- ochiq fayl (Instagram shu yerdan yuklab oladi) ----------
async def serve(request):
    from aiohttp import web
    bid, name = request.match_info["bid"], request.match_info["name"]
    if not bid.isalnum() or "/" in name or ".." in name:
        raise web.HTTPNotFound()
    p = batch_dir(bid) / name
    if not p.exists() or p.suffix not in (".jpg", ".mp4"):
        raise web.HTTPNotFound()
    ctype = "image/jpeg" if p.suffix == ".jpg" else "video/mp4"
    return web.FileResponse(p, headers={"Content-Type": ctype})


async def upload(request):
    """PC'dagi skil to'plamni shu yerga yuboradi. Joylamaydi: faqat Telegram'ga ko'rik."""
    from aiohttp import web
    secret = config.STORIES_SECRET or config.UPLOAD_SECRET
    if not secret or not hmac.compare_digest(request.headers.get("X-Secret", ""), secret):
        raise web.HTTPForbidden()
    chats = owner_chats()
    if not chats:
        return web.json_response({"ok": False, "error": "Avval botga /start yozing"}, status=409)
    bid = uuid.uuid4().hex[:16]
    mavzu = ""
    reader = await request.multipart()
    try:
        while (part := await reader.next()) is not None:
            if part.name == "mavzu":
                mavzu = (await part.text())[:200]
                continue
            raw = await part.read(decode=False)
            add_file(bid, raw, part.filename or "fayl.jpg")
    except Exception as e:
        shutil.rmtree(batch_dir(bid), ignore_errors=True)
        return web.json_response({"ok": False, "error": str(e)}, status=400)
    if not items(bid):
        shutil.rmtree(batch_dir(bid), ignore_errors=True)
        return web.json_response({"ok": False, "error": "fayl yo'q"}, status=400)
    save_meta(bid, {"mavzu": mavzu, "status": "kutilmoqda"})
    for chat in chats:
        await send_preview(ctx["bot"], chat, bid)
    return web.json_response({"ok": True, "id": bid, "soni": len(items(bid))})


# ---------- ko'rik va tugmalar ----------
async def send_preview(bot: Bot, chat_id: int, bid: str):
    files = items(bid)
    m = meta(bid)
    for i in range(0, len(files), 10):
        group = []
        for p in files[i:i + 10]:
            cap = f"{p.stem}"
            group.append(InputMediaVideo(media=FSInputFile(p), caption=cap) if p.suffix == ".mp4"
                         else InputMediaPhoto(media=FSInputFile(p), caption=cap))
        await bot.send_media_group(chat_id, group)
    title = f"«{m['mavzu']}»\n" if m.get("mavzu") else ""
    await bot.send_message(
        chat_id,
        f"📲 Stories to'plami: {title}{len(files)} ta, shu tartibda, har biri 3-4 daqiqa oralig'ida joylanadi.\n"
        "Instagram'ga faqat «Joylash» bosilganda chiqadi.",
        reply_markup=kb([[("✅ Joylash", f"st:ok:{bid}"), ("❌ Bekor", f"st:no:{bid}")]]),
    )


@router.message(Command("stories"))
async def start_collect(m: Message):
    if not ctx["allowed"](m.from_user):
        return
    remember_owner(m.chat.id)
    if not ctx["ig"]:
        return await m.answer("⚠️ Instagram ulanmagan (IG_ACCESS_TOKEN / IG_USER_ID).")
    COLLECT[m.chat.id] = uuid.uuid4().hex[:16]
    await m.answer(
        "📲 Stories rejimi. Rasm yoki videolarni tartib bilan tashlang "
        "(sifat uchun <b>fayl</b> qilib). Tugagach «Tayyor» bosing.\n"
        "Rasm 9:16 bo'lmasa, 1080x1920 ga kesiladi. Video 3-60 s.",
        parse_mode="HTML",
        reply_markup=kb([[("✅ Tayyor", "st:done"), ("❌ Bekor", "st:cancel")]]),
    )


@router.message(F.photo | F.document | F.video, F.func(lambda m: m.chat.id in COLLECT))
async def collect_item(m: Message, bot: Bot):
    if not ctx["allowed"](m.from_user):
        return
    bid = COLLECT[m.chat.id]
    if m.photo:
        fid, name = m.photo[-1].file_id, "rasm.jpg"
    elif m.video:
        fid, name = m.video.file_id, "video.mp4"
    else:
        mime = m.document.mime_type or ""
        if not (mime.startswith("image") or mime.startswith("video")):
            return await m.answer("Faqat rasm yoki video.")
        fid = m.document.file_id
        name = m.document.file_name or ("video.mp4" if mime.startswith("video") else "rasm.jpg")
    buf = io.BytesIO()
    f = await bot.get_file(fid)
    if config.TELEGRAM_API_SERVER:   # local Bot API server: fayl shu konteyner diskida
        buf.write(Path(f.file_path).read_bytes())
    else:
        await bot.download(fid, destination=buf)
    try:
        p = add_file(bid, buf.getvalue(), name)
        await m.reply(f"➕ {p.stem}-stories qo'shildi")
    except Exception as e:
        await m.reply(f"❌ {e}")


@router.callback_query(F.data == "st:done")
async def collect_done(c: CallbackQuery):
    if not ctx["allowed"](c.from_user):
        return await c.answer()
    bid = COLLECT.pop(c.message.chat.id, None)
    await c.answer()
    if not bid or not items(bid):
        return await c.message.answer("Hech narsa tashlanmadi.")
    save_meta(bid, {"mavzu": "", "status": "kutilmoqda"})
    await send_preview(c.bot, c.message.chat.id, bid)


@router.callback_query(F.data == "st:cancel")
async def collect_cancel(c: CallbackQuery):
    bid = COLLECT.pop(c.message.chat.id, None)
    if bid:
        shutil.rmtree(batch_dir(bid), ignore_errors=True)
    await c.answer("Bekor qilindi")
    await c.message.edit_reply_markup(reply_markup=None)


@router.callback_query(F.data.startswith("st:no:"))
async def reject(c: CallbackQuery):
    if not ctx["allowed"](c.from_user):
        return await c.answer()
    bid = c.data.split(":")[2]
    if bid in PUBLISHING:
        return await c.answer("Joylanmoqda, endi to'xtatib bo'lmaydi")
    shutil.rmtree(batch_dir(bid), ignore_errors=True)
    await c.answer("Bekor qilindi")
    await c.message.edit_text("❌ Stories to'plami bekor qilindi, hech narsa joylanmadi.")


@router.callback_query(F.data.startswith("st:ok:"))
async def approve(c: CallbackQuery):
    if not ctx["allowed"](c.from_user):
        return await c.answer("⛔ Ruxsat yo'q")
    bid = c.data.split(":")[2]
    m = meta(bid)
    if not m or not items(bid):
        return await c.answer("To'plam topilmadi yoki bekor qilingan")
    if m.get("status") != "kutilmoqda" or bid in PUBLISHING:
        return await c.answer("Bu to'plam allaqachon joylangan")
    PUBLISHING.add(bid)
    m["status"] = "joylanmoqda"
    save_meta(bid, m)
    await c.answer("Joylanmoqda...")
    await c.message.edit_text("⏳ Stories joylanmoqda...")
    asyncio.create_task(publish(c.message, bid))


async def publish(status: Message, bid: str):
    ig, base = ctx["ig"], ctx["public_base"]
    lines = []
    try:
        if not base:
            raise InstagramError("PUBLIC_DOMAIN sozlanmagan")
        files = items(bid)
        for n, p in enumerate(files):
            if n:   # birinchisi darhol, qolganlari 3-4 daqiqa oralig'ida
                gap = random.randint(GAP_MIN, GAP_MAX)
                await status.edit_text("⏳ Stories joylanmoqda...\n" + "\n".join(lines)
                                       + f"\n🕒 keyingisi ~{gap // 60} daqiqadan keyin")
                await asyncio.sleep(gap)
            url = f"{base}/s/{bid}/{p.name}"
            try:
                media_id = await ig.post_story(url, is_video=p.suffix == ".mp4")
                lines.append(f"✅ {p.stem}")
            except InstagramError as e:
                lines.append(f"❌ {p.stem}: {e}")
                if "maximum" in str(e).lower() or "максимальн" in str(e).lower():
                    lines.append("Kunlik limit tugadi, qolganlari joylanmadi.")
                    break
            await status.edit_text("⏳ Stories joylanmoqda...\n" + "\n".join(lines))
    except Exception as e:
        logging.exception("Stories joylash xatosi")
        lines.append(f"❌ {e}")
    finally:
        PUBLISHING.discard(bid)
        shutil.rmtree(batch_dir(bid), ignore_errors=True)
    ok = sum(1 for l in lines if l.startswith("✅"))
    await status.edit_text(f"📲 Stories: {ok} ta joylandi\n" + "\n".join(lines))
