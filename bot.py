import asyncio
import json
import logging
import shutil
import uuid
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

import config
from instagram import InstagramClient, InstagramError
import clipper
import overlay
import music
import stories
from uniquifier import make_variants, probe

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)   # URL'dagi access_token loglarga tushmasin
router = Router()
WORK = Path(config.WORK_DIR)
# Instagram videoni ochiq URL'dan yuklab olishi uchun vaqtinchalik fayllar
PUBLIC_FILES: dict[str, Path] = {}
PUBLIC_BASE = (
    f"https://{config.PUBLIC_DOMAIN}" if config.PUBLIC_DOMAIN else ""
)


async def serve_file(request):
    from aiohttp import web
    path = PUBLIC_FILES.get(request.match_info["name"])
    if not path or not path.exists():
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Content-Type": "video/mp4"})


async def upload_me(request):
    """Egasining rasmini diskka yuklash (faqat UPLOAD_SECRET bilan)."""
    from aiohttp import web
    import hmac
    secret = config.UPLOAD_SECRET
    if not secret or not hmac.compare_digest(request.headers.get("X-Secret", ""), secret):
        raise web.HTTPForbidden()
    data = await request.read()
    if not data or len(data) > 5 * 1024 * 1024:
        raise web.HTTPBadRequest()
    clipper.ME_DIR.mkdir(parents=True, exist_ok=True)
    dst = clipper.ME_DIR / f"{uuid.uuid4().hex[:8]}.jpg"
    dst.write_bytes(data)
    return web.json_response({"ok": True, "total": len(clipper.me_photos())})


async def start_file_server():
    from aiohttp import web
    app = web.Application(client_max_size=300 * 1024 * 1024)  # stories to'plami (video bilan)
    app.router.add_get("/f/{name}", serve_file)
    app.router.add_get("/", lambda r: web.Response(text="ok"))
    app.router.add_post("/me-upload", upload_me)
    app.router.add_get("/s/{bid}/{name}", stories.serve)
    app.router.add_post("/stories-upload", stories.upload)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", config.PORT).start()
    logging.info("Fayl server: %s (port %s)", PUBLIC_BASE or "-", config.PORT)


job_lock = asyncio.Lock()  # bir vaqtda bitta video — server yuklanib ketmasin
ig = InstagramClient(config.IG_USER_ID, config.IG_ACCESS_TOKEN) if config.IG_ACCESS_TOKEN and config.IG_USER_ID else None

MB = 1024 * 1024
DOWNLOAD_LIMIT = 2000 * MB if config.TELEGRAM_API_SERVER else 20 * MB
UPLOAD_LIMIT = 2000 * MB if config.TELEGRAM_API_SERVER else 50 * MB


class Flow(StatesGroup):
    count = State()
    timing = State()
    mode = State()
    dest = State()
    caption = State()
    overlay = State()
    music = State()


def kb(rows):
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


def allowed(user) -> bool:
    if not config.ADMIN_IDS and not config.ADMIN_USERNAMES:
        return True
    return user.id in config.ADMIN_IDS or (user.username or "").lower() in config.ADMIN_USERNAMES


@router.message(CommandStart())
async def start(m: Message):
    if not allowed(m.from_user):
        return await m.answer("⛔ Ruxsat yo'q.")
    stories.remember_owner(m.chat.id)
    await m.answer(
        "🎬 <b>Unikalizator</b>\n\n"
        "Video yuboring — 3-5 ta unikal nusxasini qaytaraman.\n"
        "🎙 YouTube link yuboring — undan siz gapirgan eng zo'r joylarni Reels qilib kesaman.\n"
        "💡 Sifat buzilmasligi uchun videoni <b>fayl</b> qilib yuboring.",
        parse_mode="HTML",
    )
    if ig:
        try:
            acc = await ig.account()
            await m.answer(f"✅ Instagram ulangan: @{acc.get('username')}\n/limit — kunlik joylash limiti\n/stories — Instagram stories joylash (ko'rib, tugma bilan)")
        except InstagramError as e:
            await m.answer(f"⚠️ Instagram ulanmadi: {e}")


@router.message(Command("limit"))
async def limit(m: Message):
    if not allowed(m.from_user) or not ig:
        return
    try:
        d = (await ig.publishing_limit())["data"][0]
        total = d.get("config", {}).get("quota_total", "?")
        await m.answer(f"24 soatda joylangan: {d.get('quota_usage')} / {total}")
    except Exception as e:
        await m.answer(f"Xato: {e}")


@router.message(Command("men"))
async def me_help(m: Message):
    if not allowed(m.from_user):
        return
    n = len(clipper.me_photos())
    await m.answer(
        f"📸 Saqlangan rasmlaringiz: {n}\n\n"
        "Yuzingiz aniq ko'rinadigan rasmni <b>«men»</b> izohi bilan yuboring — "
        "YouTube videolarda sizni o'zim taniyman. 1-3 ta turli rasm yaxshiroq.\n"
        "/men_tozala — rasmlarni o'chirish",
        parse_mode="HTML",
    )


@router.message(Command("men_tozala"))
async def me_clear(m: Message):
    if not allowed(m.from_user):
        return
    for p in clipper.user_photos():
        p.unlink(missing_ok=True)
    await m.answer("🗑 Rasmlar o'chirildi.")


@router.message(F.photo, F.caption.lower().in_({"men", "/men", "bu men"}))
async def me_photo(m: Message):
    if not allowed(m.from_user):
        return
    clipper.ME_DIR.mkdir(parents=True, exist_ok=True)
    photos = clipper.user_photos()
    if len(photos) >= 3:
        photos[0].unlink(missing_ok=True)  # eng eskisini almashtiramiz
    dst = clipper.ME_DIR / f"{uuid.uuid4().hex[:8]}.jpg"
    f = await m.bot.get_file(m.photo[-1].file_id)
    if config.TELEGRAM_API_SERVER:
        shutil.copy(f.file_path, dst)
    else:
        await m.bot.download(m.photo[-1].file_id, destination=dst)
    await m.answer(f"✅ Saqlandi (jami {len(clipper.me_photos())} ta). Endi YouTube videolarda sizni o'zim taniyman.")


def _is_audio_doc(m: Message) -> bool:
    return bool(m.document and (m.document.mime_type or "").startswith("audio"))


@router.message(F.audio | F.document.mime_type.startswith("audio"))
async def got_music(m: Message):
    if not allowed(m.from_user):
        return
    a = m.audio or m.document
    if a.file_size and a.file_size > 30 * MB:
        return await m.answer("Trek 30 MB dan katta bo'lmasin.")
    if m.audio and m.audio.duration and m.audio.duration < 25:
        return  # ovoz effekti (juda qisqa) — fon muzikasiga yaramaydi, jim o'tkazamiz
    folder = music.upload_folder() or music.INBOX
    d = music.MUSIC_DIR / folder
    d.mkdir(parents=True, exist_ok=True)
    title = getattr(a, "title", None)
    perf = getattr(a, "performer", None)
    nice = f"{perf} - {title}" if (title and perf) else title
    name = music.safe_name(nice or getattr(a, "file_name", None) or "")
    ext = Path(getattr(a, "file_name", None) or "x.mp3").suffix.lower()
    if ext not in (".mp3", ".m4a", ".ogg", ".wav", ".aac", ".flac", ".opus"):
        ext = ".mp3"
    if not name.lower().endswith(ext):
        name += ext
    dst = d / name
    f = await m.bot.get_file(a.file_id)
    if config.TELEGRAM_API_SERVER:
        shutil.copy(f.file_path, dst)
    else:
        await m.bot.download(a.file_id, destination=dst)
    await m.answer(f"🎵 «{folder}» papkasiga saqlandi: {name}")


async def save_video_as_music(m: Message, folder: str):
    """Yuklash rejimida kelgan mp4 -> audio ajratib, papkaga."""
    media = m.video or m.document
    if m.video and m.video.duration and (m.video.duration < 25 or m.video.duration > 15 * 60):
        return  # juda qisqa yoki juda uzun (gameplay va h.k.) — o'tkazamiz
    d = music.MUSIC_DIR / folder
    d.mkdir(parents=True, exist_ok=True)
    work = WORK / uuid.uuid4().hex
    work.mkdir(parents=True, exist_ok=True)
    try:
        src = work / "v.mp4"
        f = await m.bot.get_file(media.file_id)
        if config.TELEGRAM_API_SERVER:
            shutil.copy(f.file_path, src)
        else:
            await m.bot.download(media.file_id, destination=src)
        cap = next((l.strip(" 🍿🎬🎵") for l in (m.caption or "").splitlines() if len(l.strip()) > 3 and "http" not in l), "")
        base = music.safe_name(cap[:60] or getattr(media, "file_name", None) or f"video_{uuid.uuid4().hex[:5]}")
        dst = await music.extract_audio(src, d / (Path(base).stem if base.lower().endswith(".mp4") else base), clipper._run)
        await m.answer(f"🎵 Videodan muzika ajratildi → «{folder}»: {dst.name}")
    except Exception as e:
        await m.answer(f"❌ Videodan audio olinmadi: {str(e)[:200]}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


@router.message(Command("papka"))
async def start_upload(m: Message):
    if not allowed(m.from_user):
        return
    name = (m.text or "").split(maxsplit=1)[1].strip() if len((m.text or "").split(maxsplit=1)) > 1 else music.INBOX
    music.set_upload_folder(music.safe_name(name))
    await m.answer(
        f"📂 Yuklash rejimi: «{music.upload_folder()}»\n"
        "Endi yuborgan mp3 va mp4 fayllaringiz shu papkaga muzika sifatida saqlanadi "
        "(mp4 dan ovoz ajratib olinadi).\n/papka_tugat — tugatish"
    )


@router.message(Command("papka_tugat"))
async def stop_upload(m: Message):
    if not allowed(m.from_user):
        return
    music.set_upload_folder(None)
    await m.answer("✅ Yuklash rejimi tugadi. Endi videolar yana unikalizatorga ketadi.\n"
                   "/saralash — yangi treklarni ekspert videolarga mosligi bo'yicha ajratish")


@router.message(Command("muzika"))
async def list_music(m: Message):
    if not allowed(m.from_user):
        return
    f = music.folders()
    if not f:
        return await m.answer("🎵 Kutubxona bo'sh. /papka bilan yuklash rejimini yoqib, mp3/mp4 yuboring.")
    out = []
    for name, ts in f.items():
        out.append(f"📂 {name} ({len(ts)}):\n" + "\n".join(f"  • {p.stem}" for p in ts[:25]))
    await m.answer("\n\n".join(out)[:4000] + "\n\n/saralash · /muzika_tozala")


@router.message(Command("saralash"))
async def sort_music(m: Message):
    """Yangi (va papkasiz) treklarni Gemini eshitib, ekspert videolarga mosini ajratadi."""
    if not allowed(m.from_user):
        return
    todo = music.tracks(music.INBOX)
    if not todo:
        return await m.answer(f"«{music.INBOX}» papkasi bo'sh — saralashga trek yo'q.")
    status = await m.answer(f"🎧 {len(todo)} ta trek tinglanmoqda...")
    work = WORK / uuid.uuid4().hex
    work.mkdir(parents=True, exist_ok=True)
    good, bad = [], []
    try:
        for i, t in enumerate(todo, 1):
            try:
                await status.edit_text(f"🎧 {i}/{len(todo)}: {t.stem[:40]}")
            except Exception:
                pass
            try:
                r = await music.classify(t, work, clipper._run, clipper._gemini, clipper._parse_json)
            except Exception as e:
                bad.append(f"⚠️ {t.stem} — tinglab bo'lmadi ({str(e)[:60]})")
                continue
            fits = bool(r.get("fits_expert")) and not r.get("vocals")
            folder = music.EXPERT if fits else music.OTHER
            (music.MUSIC_DIR / folder).mkdir(parents=True, exist_ok=True)
            shutil.move(str(t), music.MUSIC_DIR / folder / t.name)
            line = f"{t.stem} — {r.get('mood', '')}, {r.get('best_for', '')}: {r.get('reason', '')}"
            (good if fits else bad).append(("✅ " if fits else "➖ ") + line)
            await asyncio.sleep(4)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    text = (f"🎵 Saralandi.\n\n📂 {music.EXPERT} ({len(good)}):\n" + "\n".join(good)
            + f"\n\n📂 {music.OTHER} ({len(bad)}):\n" + "\n".join(bad))
    await status.edit_text(text[:4000])


@router.message(Command("ekspert_royxat"))
async def set_expert_list(m: Message):
    """Qo'lda saralash: har qatorda trek nomidan bo'lak. Mos kelganlar -> Ekspert,
    Yangi/Ekspert papkasidagi qolganlar -> Boshqa."""
    if not allowed(m.from_user):
        return
    keys = [l.strip().lower() for l in (m.text or "").splitlines()[1:] if l.strip()]
    if not keys:
        return await m.answer("Format: /ekspert_royxat va keyingi qatorlarda trek nomidan bo'laklar.")
    pool = music.tracks(music.INBOX) + music.tracks(music.EXPERT) + music.tracks(music.OTHER)
    good, other = [], []
    for t in pool:
        fits = any(k in t.stem.lower() for k in keys)
        if not fits and t.parent.name == music.OTHER:
            continue
        folder = music.EXPERT if fits else music.OTHER
        (music.MUSIC_DIR / folder).mkdir(parents=True, exist_ok=True)
        if t.parent.name != folder:
            shutil.move(str(t), music.MUSIC_DIR / folder / t.name)
        (good if fits else other).append(t.stem)
    await m.answer((f"🎓 {music.EXPERT} ({len(good)}):\n" + "\n".join("• " + x for x in good)
                    + f"\n\n📂 {music.OTHER}ga o'tdi: {len(other)} ta")[:4000])


@router.message(Command("muzika_tozala"))
async def clear_music(m: Message):
    if not allowed(m.from_user):
        return
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) > 1:
        target = next((f for f in music.folders() if f.lower().startswith(parts[1].strip().lower())), None)
        if not target:
            return await m.answer("Bunday papka topilmadi. /muzika — papkalar ro'yxati")
        shutil.rmtree(music.MUSIC_DIR / target, ignore_errors=True)
        return await m.answer(f"🗑 «{target}» papkasi tozalandi.")
    shutil.rmtree(music.MUSIC_DIR, ignore_errors=True)
    await m.answer("🗑 Muzika kutubxonasi tozalandi.")


@router.message(F.video | F.document)
async def got_video(m: Message, state: FSMContext):
    if not allowed(m.from_user):
        return
    media = m.video or m.document
    if m.document and not (m.document.mime_type or "").startswith("video"):
        return await m.answer("Bu video emas.")
    up = music.upload_folder()
    if up:
        return await save_video_as_music(m, up)
    pending = load_pending(m.chat.id)
    if pending:
        if media.file_size and media.file_size > DOWNLOAD_LIMIT:
            return await m.answer(f"⚠️ Fayl {DOWNLOAD_LIMIT // MB} MB dan katta.")
        status = await m.answer("⬇️ Podkast fayli olinmoqda...")
        return asyncio.create_task(cut_pending(status, m.bot, m.chat.id, media.file_id, pending))
    if media.file_size and media.file_size > DOWNLOAD_LIMIT:
        return await m.answer(
            f"⚠️ Video {media.file_size // MB} MB. Bot {DOWNLOAD_LIMIT // MB} MB gacha qabul qiladi.\n"
            "Kattaroq videolar uchun local Bot API server kerak (README'da yozilgan)."
        )
    item = {"file_id": media.file_id, "orig_caption": m.caption or ""}
    lock = INTAKE_LOCKS.setdefault(m.chat.id, asyncio.Lock())
    async with lock:
        # Ketma-ket tashlangan videolar bitta paketga yig'iladi — tanlovlar bir marta, hammasiga
        if await state.get_state() == Flow.count.state and (await state.get_data()).get("files"):
            data = await state.get_data()
            files = data["files"] + [item]
            await state.update_data(files=files)
            return schedule_menu_update(m.chat.id, len(files))
        await state.set_data({**item, "files": [item]})
        await state.set_state(Flow.count)
        MENUS[m.chat.id] = await m.reply(count_text(1), reply_markup=count_kb())


INTAKE_LOCKS: dict[int, asyncio.Lock] = {}
MENUS: dict[int, Message] = {}
MENU_TASKS: dict[int, asyncio.Task] = {}


def count_text(n: int) -> str:
    if n == 1:
        return "Nechta nusxa?"
    return (f"📦 {n} ta video qabul qilindi. Tanlovlar hammasiga bir xil qo'llanadi, "
            f"videolar navbatma-navbat ishlanadi.\n\nNechta nusxa?")


def count_kb():
    return kb([
        [("3", "c:3"), ("4", "c:4"), ("5", "c:5")],
        [("🎬 Nusxasiz — faqat muzika, yozuv, caption", "c:1")],
    ])


def schedule_menu_update(chat_id: int, n: int):
    """Ko'p video kelganda menyu matnini har biriga emas, oxirgisidan 1.5 s keyin bir marta yangilaydi."""
    old = MENU_TASKS.get(chat_id)
    if old and not old.done():
        old.cancel()

    async def upd():
        await asyncio.sleep(1.5)
        msg = MENUS.get(chat_id)
        if msg:
            try:
                await msg.edit_text(count_text(n), reply_markup=count_kb())
            except Exception:
                pass
    MENU_TASKS[chat_id] = asyncio.create_task(upd())


@router.callback_query(Flow.count, F.data.startswith("c:"))
async def set_count(c: CallbackQuery, state: FSMContext):
    await state.update_data(count=int(c.data[2:]), interval_h=0)
    await c.answer()
    if c.data == "c:1":  # nusxa qilinmaydi — asl video ustiga faqat muzika/yozuv/caption
        await state.update_data(mode="orig")
        if not ig:
            return await ask_caption(c.message, state, dest="tg")
        return await ask_dest(c.message, state)
    if ig:
        await state.set_state(Flow.timing)
        return await c.message.edit_text(
            "Instagram'ga qanday joylansin?\n\n"
            "⚡ <b>Darhol</b> — hammasi hozir ketma-ket.\n"
            "⏱ <b>Interval</b> — birinchisi hozir, qolganlari oraliq bilan "
            "(Instagram bir xil vaqtdagi nusxalarni kamroq tarqatadi, trial limiti ham tejaladi).",
            parse_mode="HTML",
            reply_markup=kb([
                [("⚡ Darhol hammasi", "t:0")],
                [("⏱ Har 1 soatda", "t:1"), ("⏱ Har 3 soatda", "t:3")],
                [("📅 Har kuni (24 soat) — tavsiya", "t:24")],
            ]),
        )
    await ask_mode(c.message, state)


@router.callback_query(Flow.timing, F.data.startswith("t:"))
async def set_timing(c: CallbackQuery, state: FSMContext):
    await state.update_data(interval_h=int(c.data[2:]))
    await c.answer()
    await ask_mode(c.message, state)


async def ask_mode(msg: Message, state: FSMContext):
    await state.set_state(Flow.mode)
    await msg.edit_text(
        "Rejimni tanlang:\n\n"
        "✨ <b>Unikal (tavsiya)</b> — har bir dublikatga alohida ko'zga sezilmaydigan "
        "rang toni/harorati, ovoz detsibeli (dB) + mikro-EQ/pitch, 1–2% crop, tezlik ±1.5% va yangi metadata. "
        "Instagram har birini boshqa video deb qabul qiladi.\n\n"
        "🔒 <b>Lossless</b> — kadrlar 100% o'zgarmaydi, faqat metadata va fayl xeshi yangi.",
        parse_mode="HTML",
        reply_markup=kb([[("✨ Unikal (tavsiya)", "m:light"), ("🔒 Lossless", "m:lossless")]]),
    )


@router.callback_query(Flow.mode, F.data.startswith("m:"))
async def set_mode(c: CallbackQuery, state: FSMContext):
    await state.update_data(mode=c.data[2:])
    await c.answer()
    if not ig:
        return await ask_caption(c.message, state, dest="tg")
    await ask_dest(c.message, state)


async def ask_dest(msg: Message, state: FSMContext):
    data = await state.get_data()
    await state.set_state(Flow.dest)
    await msg.edit_text(
        "Videoni qayerga?" if data.get("count") == 1 else "Nusxalarni qayerga?",
        reply_markup=kb([
            [("📩 Telegram'ga", "d:tg")],
            [("🧪 Instagram Trial Reels", "d:ig")],
            [("Ikkalasiga", "d:both")],
        ]),
    )


@router.callback_query(Flow.dest, F.data.startswith("d:"))
async def set_dest(c: CallbackQuery, state: FSMContext):
    dest = c.data[2:]
    await c.answer()
    await ask_caption(c.message, state, dest)


async def ask_caption(msg: Message, state: FSMContext, dest: str):
    await state.update_data(dest=dest)
    await state.set_state(Flow.caption)
    data = await state.get_data()
    rows = [
        [("🤖 AI yozsin — videoni ko'rib (tavsiya)", "cap:ai")],
        [("✍️ Qo'lda yozaman", "cap:manual")],
    ]
    if data.get("orig_caption"):
        rows.append([("Video captionini ishlatish", "cap:orig")])
    rows.append([("Captionsiz", "cap:none")])
    title = "Video tagiga tavsif (opisaniya)" if dest == "tg" else "Instagram caption"
    await msg.edit_text(
        f"{title}:\n\n"
        "🤖 <b>AI</b> — Gemini videoni ko'rib-eshitib hook, asosiy fikr, CTA va hashtaglar bilan yozadi.\n"
        "✍️ <b>Qo'lda</b> — o'zingiz yozib yuborasiz.",
        parse_mode="HTML",
        reply_markup=kb(rows),
    )


@router.callback_query(Flow.caption, F.data.startswith("cap:"))
async def caption_btn(c: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await c.answer()
    if c.data == "cap:manual":
        return await c.message.edit_text("✍️ Tavsif (caption) matnini yozib yuboring:")
    if c.data == "cap:ai" and not config.GEMINI_API_KEY:
        return await c.message.edit_text("GEMINI_API_KEY sozlanmagan — caption'ni qo'lda yozib yuboring:")
    caption = {"cap:orig": ORIG_CAPTION, "cap:ai": AI_CAPTION}.get(c.data, "")
    await ask_overlay(c.message, state, dest=data["dest"], caption=caption)


@router.message(Flow.caption, F.text)
async def caption_text(m: Message, state: FSMContext):
    data = await state.get_data()
    msg = await m.answer("⏳")
    await ask_overlay(msg, state, dest=data["dest"], caption=m.text)


async def ask_overlay(msg: Message, state: FSMContext, dest: str, caption: str = ""):
    await state.update_data(dest=dest, caption=caption)
    if not config.GEMINI_API_KEY:
        return await ask_music(msg, state)
    await state.set_state(Flow.overlay)
    data = await state.get_data()
    await msg.edit_text(
        "🔥 Video ustiga mavzuga mos viral yozuv chiqaraymi?\n\n"
        f"AI videoni ko'rib, {data.get('count', 3)} ta nusxaning har biriga boshqacha hook + emoji yozadi "
        "(masalan: «Daromad keltiradigan reelslar 💸»). Har xil yozuv Instagram uchun ham nusxalarni "
        "bir-biridan farqli qiladi.",
        reply_markup=kb([
            [("✅ Ha, har biriga boshqa yozuv", "ov:yes")],
            [("❌ Yo'q, yozuvsiz", "ov:no")],
        ]),
    )


@router.callback_query(Flow.overlay, F.data.startswith("ov:"))
async def set_overlay(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.update_data(overlay=c.data == "ov:yes")
    await ask_music(c.message, state)


async def ask_music(msg: Message, state: FSMContext):
    data = await state.get_data()
    f = {k: v for k, v in music.folders().items() if k != music.INBOX}
    if not f:
        return await start_job(msg, msg.bot, state, dest=data["dest"], caption=data.get("caption", ""))
    await state.set_state(Flow.music)
    await msg.edit_text(
        "🎵 Fon muzikasi qo'shaymi?\nOvozingiz saqlanadi, gap paytida muzika avtomatik pasayadi.",
        reply_markup=kb([[("🎵 Ha", "mu:yes")], [("❌ Muzikasiz", "mu:no")]]),
    )


@router.callback_query(Flow.music, F.data.startswith("mu:"))
async def set_music(c: CallbackQuery, state: FSMContext):
    await c.answer()
    data = await state.get_data()
    if c.data == "mu:no":
        await state.update_data(music_vol=0, music_folder=None)
        return await start_job(c.message, c.bot, state, dest=data["dest"], caption=data.get("caption", ""))
    if c.data == "mu:yes":
        f = {k: v for k, v in music.folders().items() if k != music.INBOX}
        names = sorted(f, key=lambda k: (k != music.EXPERT, k))
        await state.update_data(music_names=names)
        rows = [[(f"{'🎓' if n == music.EXPERT else '📂'} {n} ({len(f[n])})", f"mf:{i}")] for i, n in enumerate(names)]
        rows.append([("❌ Muzikasiz", "mu:no")])
        return await c.message.edit_text("Qaysi papkadan? Bot har nusxaga shu papkadan boshqa trek qo'yadi.",
                                         reply_markup=kb(rows))


@router.callback_query(Flow.music, F.data.startswith("mf:"))
async def set_music_folder(c: CallbackQuery, state: FSMContext):
    await c.answer()
    data = await state.get_data()
    names = data.get("music_names") or []
    i = int(c.data[3:])
    folder = names[i] if i < len(names) else None
    await state.update_data(music_vol=1.0, music_folder=folder)
    await start_job(c.message, c.bot, state, dest=data["dest"], caption=data.get("caption", ""))


async def start_job(msg: Message, bot: Bot, state: FSMContext, dest: str, caption: str = ""):
    data = await state.get_data()
    await state.clear()
    MENUS.pop(msg.chat.id, None)
    t = MENU_TASKS.pop(msg.chat.id, None)
    if t and not t.done():
        t.cancel()
    data.update(dest=dest, caption=caption)
    files = data.get("files") or [{"file_id": data["file_id"], "orig_caption": data.get("orig_caption", "")}]
    try:
        await msg.edit_text("⏳ Boshladim..." if len(files) == 1 else f"⏳ {len(files)} ta video navbatga qo'yildi.")
    except Exception:
        pass
    asyncio.create_task(run_batch(msg, bot, data, files))


async def run_batch(msg: Message, bot: Bot, data: dict, files: list[dict]):
    """Videolarni bitta-bitta, bir xil sozlama bilan ishlaydi."""
    n = len(files)
    interval = int(data.get("interval_h") or 0)
    if n > 1 and ig and data.get("dest") in ("ig", "both") and interval:
        return await plan_batch(msg, data, files, interval)
    slot = 0
    for k, f in enumerate(files, 1):
        d = dict(data, file_id=f["file_id"], orig_caption=f.get("orig_caption", ""))
        d.pop("captions", None)
        if d.get("caption") == ORIG_CAPTION:
            d["caption"] = d["orig_caption"]
        if n > 1:
            d["batch"] = True
            d["slot"] = slot
            status = await msg.answer(f"🎬 Video {k}/{n}: navbatda...")
        else:
            status = msg
        await process(status, bot, d)
        slot += 1 if d.get("mode") == "orig" else int(d.get("count") or 1)
    if n > 1:
        await msg.answer(f"🏁 Paket tugadi: {n} ta video ishlandi.")


async def process(status: Message, bot: Bot, data: dict):
    job_dir = WORK / uuid.uuid4().hex
    job_dir.mkdir(parents=True, exist_ok=True)

    async def say(t):
        try:
            await status.edit_text(t)
        except Exception:
            pass

    try:
        if job_lock.locked():
            await say("⏳ Navbatda (oldingi video ishlanyapti)...")
        async with job_lock:
            await say("⬇️ Video yuklab olinmoqda...")
            src = job_dir / "source.mp4"
            if config.TELEGRAM_API_SERVER:
                # Local server faylni o'z diskiga saqlaydi — ko'chirib olamiz (disk to'lmasin)
                f = await bot.get_file(data["file_id"])
                shutil.move(f.file_path, src)
            else:
                await bot.download(data["file_id"], destination=src)

            hooks = []
            avoid = None
            want_cap = data.get("caption") == AI_CAPTION
            if want_cap or data.get("overlay"):
                await say("🤖 AI videoni ko'ryapti (yozuv/caption)...")
                try:
                    t = await clipper.ai_texts(src, job_dir, data["count"] if data.get("overlay") else 0, want_cap,
                                               n_captions=data["count"])
                    hooks = t["hooks"]
                    avoid = t.get("avoid") or None
                    if want_cap:
                        data["caption"] = t["caption"]
                        data["captions"] = t.get("captions") or [t["caption"]]
                    msg = []
                    if hooks:
                        msg.append("🔥 Yozuvlar:\n" + "\n".join(f"{i}. {h}" for i, h in enumerate(hooks, 1)))
                    if msg:
                        await status.answer("\n\n".join(msg))
                    if want_cap:
                        caps = data["captions"]
                        if len(caps) == 1:
                            await status.answer(f"🤖 Caption:\n\n{caps[0]}"[:4000])
                        else:
                            for k, cp in enumerate(caps, 1):
                                await status.answer(f"🤖 Caption #{k}:\n\n{cp}"[:4000])
                except Exception as e:
                    logging.warning("AI matn xatosi: %s", e)
                    if want_cap:
                        data["caption"] = ""
                    await status.answer(f"⚠️ AI yozuv/caption yozilmadi ({str(e)[:150]}) — ularsiz davom etaman.")

            if data["mode"] == "orig":
                one = job_dir / f"v1_{uuid.uuid4().hex[:8]}.mp4"
                shutil.copy(src, one)
                variants = [one]
            else:
                await say(f"⚙️ {data['count']} ta nusxa tayyorlanmoqda ({data['mode']})...")
                variants = await make_variants(src, data["count"], data["mode"], job_dir)
            vol = float(data.get("music_vol") or 0)
            if vol:
                picks = music.pick(len(variants), data.get("music_folder"))
                has_audio = (await probe(src))["has_audio"]
                names = []
                for i, (v, tr) in enumerate(zip(variants, picks)):
                    await say(f"🎵 {i + 1}/{len(variants)} nusxaga muzika qo'yilmoqda...")
                    variants[i] = await music.apply(v, tr, job_dir, clipper._run, has_audio, vol)
                    names.append(f"{i + 1}. {tr.stem}")
                await status.answer("🎵 Muzikalar:\n" + "\n".join(names))
            if hooks:
                for i, v in enumerate(variants):
                    await say(f"🔥 {i + 1}/{len(variants)} nusxaga yozuv qo'yilmoqda...")
                    variants[i] = await overlay.apply(v, hooks[i], job_dir, clipper._run, probe, avoid=avoid)

            dest = data.get("dest", "tg")
            if dest in ("tg", "both"):
                for i, v in enumerate(variants, 1):
                    await say(f"📤 Telegram: {i}/{len(variants)} yuborilmoqda...")
                    if v.stat().st_size > UPLOAD_LIMIT:
                        await status.answer(f"❌ {i}-nusxa {v.stat().st_size // MB} MB — Telegram limitidan katta.")
                        continue
                    # Fayl sifatida — Telegram hech narsani siqmaydi
                    for attempt in range(5):   # ko'p video ketma-ket — Telegram flood limitida kutib qayta
                        try:
                            await status.answer_document(
                                FSInputFile(v, filename=f"video_{i}.mp4"),
                                caption=(f"#{i}\n\n{cap_for(data, i - 1)}" if cap_for(data, i - 1) else f"#{i}")[:1024],
                            )
                            break
                        except TelegramRetryAfter as e:
                            await asyncio.sleep(e.retry_after + 1)

            lines = []
            interval = int(data.get("interval_h") or 0)
            if dest in ("ig", "both") and ig and data.get("batch"):
                # Paketda hammasi navbat orqali: limit tugasa ham hech biri yo'qolmaydi
                plan = schedule_rest(variants, [cap_for(data, k) for k in range(len(variants))],
                                     status.chat.id, interval, first_slot=int(data.get("slot") or 0))
                await say(f"✅ Tayyor: {len(variants)} ta nusxa navbatga qo'yildi:\n"
                          + "\n".join(f"{i}: ⏳ {t}" for i, t in enumerate(plan, 1)))
                return
            if dest in ("ig", "both") and ig and interval and len(variants) > 1:
                # 1-nusxa hozir, qolganlari navbatga
                line, _ = await post_one(variants[0], cap_for(data, 0))
                lines.append(f"1: {line}")
                plan = schedule_rest(variants[1:], [cap_for(data, k) for k in range(1, len(variants))],
                                     status.chat.id, interval)
                lines += [f"{i}: ⏳ {t}" for i, t in enumerate(plan, 2)]
                ok = 1 if line.startswith("✅") else 0
                await say(f"✅ Tayyor: {len(variants)} ta nusxa.\nTrial Reels: {ok} ta joylandi, "
                          f"{len(plan)} ta navbatda (har {interval} soatda)\n\n" + "\n".join(lines))
                return
            if dest in ("ig", "both") and ig:
                for i, v in enumerate(variants, 1):
                    await say("\n".join(lines + [f"🧪 Instagram: {i}/{len(variants)} yuklanmoqda..."]))
                    if not PUBLIC_BASE:
                        lines.append(f"❌ {i}: PUBLIC_DOMAIN sozlanmagan")
                        continue
                    name = f"{uuid.uuid4().hex}.mp4"
                    PUBLIC_FILES[name] = v
                    try:
                        media_id = await ig.post_trial_reel(
                            v, cap_for(data, i - 1), config.TRIAL_STRATEGY, f"{PUBLIC_BASE}/f/{name}"
                        )
                        lines.append(f"✅ {i}: {await ig.permalink(media_id) or media_id}")
                    except InstagramError as e:
                        lines.append(f"❌ {i}: {e}")
                        low = str(e).lower()
                        if "maximum" in low or "максимальн" in low:
                            lines.append("⛔ Trial Reels limiti tugadi — qolganlari joylanmadi. Keyinroq urinib ko'ring.")
                            PUBLIC_FILES.pop(name, None)
                            break
                    finally:
                        PUBLIC_FILES.pop(name, None)
                    await asyncio.sleep(5)

            done = f"✅ Tayyor: {len(variants)} ta unikal nusxa."
            if lines:
                ok = sum(l.startswith("✅") for l in lines)
                done += f"\nTrial Reels: {ok}/{len(variants)} joylandi\n\n" + "\n".join(lines)
            await say(done)
    except Exception as e:
        logging.exception("job failed")
        await say(f"❌ Xato: {e}")
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


BATCH = Path(config.DATA_DIR) / "batch"   # keyinroq ishlanadigan paket videolari


async def plan_batch(msg: Message, data: dict, files: list[dict], interval: int):
    """Interval bilan joylanadigan paket: har video o'z navbati kelganda ishlanadi.
    Shunda Gemini so'rovlari soatlarga taqsimlanadi, diskda bir vaqtda faqat bitta video nusxalari turadi."""
    import time
    from datetime import datetime
    BATCH.mkdir(parents=True, exist_ok=True)
    per = 1 if data.get("mode") == "orig" else int(data.get("count") or 1)
    step = per * interval * 3600
    now = time.time()
    n = len(files)
    base = {k: v for k, v in data.items() if k not in ("files", "file_id", "orig_caption", "captions")}
    for k, f in enumerate(files):
        job = dict(base, file_id=f["file_id"], orig_caption=f.get("orig_caption", ""),
                   chat_id=msg.chat.id, idx=k + 1, total=n, due=now + k * step)
        (BATCH / f"{int(job['due'])}_{uuid.uuid4().hex[:6]}.json").write_text(json.dumps(job))
    end = datetime.fromtimestamp(now + (n - 1) * step + (per - 1) * interval * 3600, TZ)
    await msg.answer(
        f"📅 {n} ta video rejalashtirildi: har {interval} soatda bitta nusxa joylanadi "
        f"({per} nusxa × {n} video = {per * n} ta reel).\n"
        f"Har bir video o'z navbatidan oldin ishlanadi — AI va disk bir vaqtda faqat bitta video bilan band.\n"
        f"Oxirgisi taxminan: {end.strftime('%d.%m %H:%M')}\n\n/navbat — holat, /navbat_tozala — bekor qilish")


async def batch_worker(bot: Bot):
    """Vaqti kelgan paket videosini ishlaydi (nusxalar navbatga tushadi)."""
    import time
    while True:
        await asyncio.sleep(30)
        if not BATCH.exists():
            continue
        for p in sorted(BATCH.glob("*.json")):
            try:
                job = json.loads(p.read_text())
            except Exception:
                p.unlink(missing_ok=True)
                continue
            if job["due"] > time.time():
                break   # fayllar vaqt bo'yicha tartiblangan
            p.unlink(missing_ok=True)
            d = dict(job, batch=True, slot=0)
            if d.get("caption") == ORIG_CAPTION:
                d["caption"] = d.get("orig_caption", "")
            try:
                status = await bot.send_message(job["chat_id"], f"🎬 Video {job['idx']}/{job['total']}: ishlanmoqda...")
                await process(status, bot, d)
            except Exception:
                logging.exception("batch job failed")


AI_CAPTION = "__AI__"
ORIG_CAPTION = "__ORIG__"
QUEUE = Path(config.QUEUE_DIR)
TZ = __import__("datetime").timezone(__import__("datetime").timedelta(hours=5))  # Toshkent


async def post_one(path: Path, caption: str) -> tuple[str, bool]:
    """Bitta nusxani Trial Reel qilib joylaydi. (natija matni, limitga yetdimi)"""
    if not PUBLIC_BASE:
        return "❌ PUBLIC_DOMAIN sozlanmagan", False
    name = f"{uuid.uuid4().hex}.mp4"
    PUBLIC_FILES[name] = path
    try:
        media_id = await ig.post_trial_reel(path, caption, config.TRIAL_STRATEGY, f"{PUBLIC_BASE}/f/{name}")
        return f"✅ {await ig.permalink(media_id) or media_id}", False
    except InstagramError as e:
        low = str(e).lower()
        return f"❌ {e}", ("maximum" in low or "максимальн" in low)
    finally:
        PUBLIC_FILES.pop(name, None)


def cap_for(data: dict, idx: int) -> str:
    """idx-nusxa uchun caption: AI har nusxaga alohida yozgan bo'lsa — o'shanisi, aks holda umumiy."""
    caps = data.get("captions") or []
    if caps:
        return caps[idx % len(caps)]
    c = data.get("caption", "")
    return "" if c == AI_CAPTION else c


def schedule_rest(files: list[Path], captions: list[str] | str, chat_id: int, interval_h: int,
                  first_slot: int = 1) -> list[str]:
    """Fayllarni doimiy diskka ko'chirib, joylash vaqtini yozib qo'yadi."""
    import time
    from datetime import datetime
    QUEUE.mkdir(parents=True, exist_ok=True)
    need = sum(f.stat().st_size for f in files)
    store = QUEUE if shutil.disk_usage(QUEUE).free > need + 50 * MB else WORK / "queue_tmp"
    store.mkdir(parents=True, exist_ok=True)
    plan = []
    now = time.time()
    for k, f in enumerate(files, 1):
        item_id = uuid.uuid4().hex[:10]
        dst = store / f"{item_id}.mp4"
        shutil.move(str(f), dst)
        due = now + (first_slot + k - 1) * interval_h * 3600
        (QUEUE / f"{item_id}.json").write_text(json.dumps(
            {"file": str(dst), "caption": captions[k - 1] if isinstance(captions, list) else captions,
             "chat_id": chat_id, "due": due}
        ))
        plan.append(datetime.fromtimestamp(due, TZ).strftime("%d.%m %H:%M"))
    if store != QUEUE:
        logging.warning("Volume'da joy yetmadi — navbat fayllari vaqtinchalik diskda")
    return plan


async def queue_worker(bot: Bot):
    """Har 30 soniyada navbatni tekshirib, vaqti kelganlarini joylaydi."""
    import time
    while True:
        await asyncio.sleep(30)
        if not ig or not QUEUE.exists():
            continue
        for meta in sorted(QUEUE.glob("*.json")):
            try:
                item = json.loads(meta.read_text())
            except Exception:
                meta.unlink(missing_ok=True)
                continue
            if item["due"] > time.time():
                continue
            path = Path(item["file"])
            if not path.exists():
                meta.unlink(missing_ok=True)
                await bot.send_message(item["chat_id"], "⚠️ Navbatdagi nusxa fayli topilmadi (bot qayta ishga tushgan).")
                continue
            async with job_lock:
                line, limit_hit = await post_one(path, item.get("caption", ""))
            low = line.lower()
            transient = line.startswith("❌") and any(
                k in low for k in ("unexpected error", "retry", "try again", "temporar", "timed out", "timeout", "повтор"))
            if transient and item.get("tries", 0) < 3:
                item["tries"] = item.get("tries", 0) + 1
                item["due"] = time.time() + 30 * 60   # Instagram vaqtincha xatosi — 30 daqiqadan keyin qayta
                meta.write_text(json.dumps(item))
                await bot.send_message(
                    item["chat_id"],
                    f"⚠️ Instagram vaqtincha xato berdi — 30 daqiqadan keyin qayta urinaman "
                    f"({item['tries']}/3).\n{line[:200]}")
                continue
            if limit_hit:
                item["due"] = time.time() + 24 * 3600   # ertaga qayta urinamiz
                meta.write_text(json.dumps(item))
                await bot.send_message(item["chat_id"],
                                       f"⛔ Instagram trial joylamadi — 24 soatdan keyin qayta urinaman.\n"
                                       f"Instagram javobi: {line[:300]}\n/ig_limit — holatni tekshirish")
                continue
            meta.unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            left = len(list(QUEUE.glob("*.json")))
            await bot.send_message(item["chat_id"], f"🕒 Navbatdagi Trial Reel: {line}\nNavbatda qoldi: {left}",
                                   disable_web_page_preview=True)


@router.message(Command("navbat"))
async def show_queue(m: Message):
    if not allowed(m.from_user):
        return
    from datetime import datetime
    items = []
    for meta in sorted(QUEUE.glob("*.json")) if QUEUE.exists() else []:
        try:
            items.append(json.loads(meta.read_text()))
        except Exception:
            pass
    pend = []
    for p in sorted(BATCH.glob("*.json")) if BATCH.exists() else []:
        try:
            pend.append(json.loads(p.read_text()))
        except Exception:
            pass
    extra = ""
    if pend:
        extra = (f"\n\n📦 Paketda hali ishlanmagan {len(pend)} ta video, keyingisi: "
                 f"{datetime.fromtimestamp(pend[0]['due'], TZ).strftime('%d.%m %H:%M')}")
    if not items:
        return await m.answer(("Navbat bo'sh." + extra).strip())
    items.sort(key=lambda x: x["due"])
    lines = [f"• {datetime.fromtimestamp(i['due'], TZ).strftime('%d.%m %H:%M')}" for i in items]
    await m.answer("⏳ Navbatdagi Trial Reels:\n" + "\n".join(lines) + extra
                   + "\n\n/navbat_tozala — hammasini bekor qilish")


@router.message(Command("ig_limit"))
async def ig_limit(m: Message):
    if not allowed(m.from_user):
        return
    if not ig:
        return await m.answer("Instagram ulanmagan.")
    try:
        d = await ig.publishing_limit()
    except InstagramError as e:
        return await m.answer(f"❌ {e}")
    cfg = d.get("config") or {}
    await m.answer(f"📊 Oxirgi 24 soatda API orqali joylangan: {d.get('quota_usage', '?')} / "
                   f"{cfg.get('quota_total', '?')}")


@router.message(Command("navbat_tozala"))
async def clear_queue(m: Message):
    if not allowed(m.from_user):
        return
    n = 0
    for meta in QUEUE.glob("*.json") if QUEUE.exists() else []:
        try:
            Path(json.loads(meta.read_text())["file"]).unlink(missing_ok=True)
        except Exception:
            pass
        meta.unlink(missing_ok=True)
        n += 1
    b = 0
    for p in BATCH.glob("*.json") if BATCH.exists() else []:
        p.unlink(missing_ok=True)
        b += 1
    await m.answer(f"🗑 Navbatdan {n} ta nusxa o'chirildi." + (f" Paketdan {b} ta video bekor qilindi." if b else ""))


async def main():
    session = None
    if config.TELEGRAM_API_SERVER:
        session = AiohttpSession(api=TelegramAPIServer.from_base(config.TELEGRAM_API_SERVER, is_local=True))
    bot = Bot(config.BOT_TOKEN, session=session)
    dp = Dispatcher()
    stories.ctx.update(bot=bot, ig=ig, allowed=allowed, public_base=PUBLIC_BASE)

    @dp.message.outer_middleware()
    async def _remember(handler, event, data):
        # HTTP orqali kelgan stories ko'rigi egasining chat'iga borishi uchun
        if event.from_user and allowed(event.from_user) and event.chat.type == "private":
            try:
                stories.remember_owner(event.chat.id)
            except Exception:
                pass
        return await handler(event, data)

    dp.include_router(stories.router)   # /stories yig'ish rejimi video handlerdan oldin turishi kerak
    dp.include_router(router)
    await start_file_server()
    asyncio.create_task(queue_worker(bot))
    asyncio.create_task(batch_worker(bot))
    # Flood control bo'lsa — qulamasdan, har safar uzoqroq kutib qayta urinadi
    backoff = 0
    while True:
        try:
            me = await bot.get_me()
            info = await bot.get_webhook_info()
            logging.info("Bot: @%s | webhook: %r", me.username, info.url)
            await dp.start_polling(bot)
            break
        except TelegramRetryAfter as e:
            wait = min(max(e.retry_after, 30) * (2 ** backoff), 900)
            backoff = min(backoff + 1, 5)
            logging.warning("Flood control (%s s). %s s kutilmoqda", e.retry_after, wait)
            await asyncio.sleep(wait)
        except Exception:
            logging.exception("Polling xatosi, 10 s dan keyin qayta")
            await asyncio.sleep(10)



# ---------------- YouTube -> Reels ----------------
# chat_id -> {"url", "speakers", "clips"}
YT_JOBS: dict[int, dict] = {}
MORE: dict[int, dict] = {}   # "Yana" tugmasi uchun qolgan nomzodlar
PENDING_DIR = Path(config.DATA_DIR) / "pending"   # YouTube bloklasa: fayl kutilayotgan kliplar


def save_pending(chat_id: int, clips: list):
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    (PENDING_DIR / f"{chat_id}.json").write_text(json.dumps(clips))


def load_pending(chat_id: int):
    p = PENDING_DIR / f"{chat_id}.json"
    return json.loads(p.read_text()) if p.exists() else None


def drop_pending(chat_id: int):
    (PENDING_DIR / f"{chat_id}.json").unlink(missing_ok=True)


async def send_reels(status: Message, clips: list, make, say):
    ok = 0
    for i, clip in enumerate(clips, 1):
        await say(f"✂️ {i}/{len(clips)} klip kesilmoqda...")
        try:
            out = await make(clip)
        except clipper.ClipError as e:
            await status.answer(f"❌ {i}-klip: {str(e)[:300]}")
            continue
        s, e = int(clip["start"]), int(clip["end"])
        await status.answer_video(
            FSInputFile(out, filename=f"reel_{i}.mp4"),
            caption=f"#{i} • {s // 60}:{s % 60:02d}–{e // 60}:{e % 60:02d}\n"
                    f"<b>{clip.get('hook', '')}</b>\n{clip.get('why', '')}",
            parse_mode="HTML",
            width=1080, height=1920, supports_streaming=True,
        )
        ok += 1
    await say(f"✅ Tayyor: {ok}/{len(clips)} ta reel.\n"
              "Yoqqanini botga qayta yuborsangiz — unikal nusxa qilib Trial Reels'ga joylayman.")


@router.message(F.text.regexp(clipper.YOUTUBE_RE))
async def got_youtube(m: Message, state: FSMContext):
    if not allowed(m.from_user):
        return
    await state.clear()
    url = clipper.YOUTUBE_RE.search(m.text).group(0)
    if not url.startswith("http"):
        url = "https://" + url
    status = await m.answer("🧠 Video tahlil qilinmoqda (Gemini)... uzun video bo'lsa 5-15 daqiqa")

    async def progress(t):
        try:
            await status.edit_text(t)
        except Exception:
            pass

    try:
        res = await clipper.analyze(url, progress)
    except clipper.ClipError as e:
        return await status.edit_text(f"❌ Tahlil xatosi: {e}")
    except Exception as e:
        logging.exception("analyze crashed")
        return await status.edit_text(f"❌ Kutilmagan xato: {str(e)[:200]}")
    speakers = res.get("speakers") or []
    if not res["clips"]:
        return await status.edit_text("Mos bo'lak topilmadi 🤷")
    YT_JOBS[m.chat.id] = {"url": url, **res}
    if len(speakers) <= 1:
        sid = speakers[0]["id"] if speakers else res["clips"][0]["speaker"]
        return await cut_clips(status, m.bot, m.chat.id, sid)
    owner = res.get("owner")
    if owner and any(c.get("speaker") == owner for c in res["clips"]):
        await status.edit_text("🙂 Sizni rasmingizdan tanidim. Kliplar kesilmoqda...")
        return await cut_clips(status, m.bot, m.chat.id, owner)
    rows = [[(f"{sp['id']}: {sp.get('desc', '')}"[:60], f"sp:{sp['id']}")] for sp in speakers]
    await status.edit_text("Videoda bir nechta odam bor. Qaysi biri siz?", reply_markup=kb(rows))


@router.callback_query(F.data.startswith("sp:"))
async def pick_speaker(c: CallbackQuery):
    await c.answer()
    await cut_clips(c.message, c.bot, c.message.chat.id, c.data[3:])


async def cut_clips(status: Message, bot: Bot, chat_id: int, speaker: str):
    job = YT_JOBS.pop(chat_id, None)
    if not job:
        return await status.edit_text("Eski so'rov. Linkni qayta yuboring.")
    all_clips = [c for c in job["clips"] if c.get("speaker") == speaker]
    clips, rest = all_clips[: config.CLIPS_MAX], all_clips[config.CLIPS_MAX:]
    if not clips:
        return await status.edit_text("Bu odam uchun mos bo'lak topilmadi.")
    work = WORK / uuid.uuid4().hex
    work.mkdir(parents=True, exist_ok=True)

    async def say(t):
        try:
            await status.edit_text(t)
        except Exception:
            pass

    try:
        if job_lock.locked():
            await say("⏳ Navbatda (oldingi ish tugashini kutyapman)...")
        async with job_lock:
            # Avval YouTube'dan birinchi klipni sinab ko'ramiz
            await say("✂️ YouTube'dan yuklanmoqda...")
            try:
                first = await clipper.make_clip(job["url"], clips[0], work)
            except clipper.ClipError as e:
                if not clipper.is_blocked(str(e)):
                    raise
                save_pending(chat_id, clips)
                lines = "\n".join(
                    f"• {int(c['start']) // 60}:{int(c['start']) % 60:02d} — {c.get('hook', '')}" for c in clips
                )
                return await say(
                    f"✅ Tahlil tayyor, {len(clips)} ta zo'r joy topildi:\n{lines}\n\n"
                    "⚠️ YouTube serverga videoni bermayapti.\n"
                    "👉 Shu podkastning video faylini (asl fayl) shu yerga yuboring — kliplarni undan kesaman."
                )
            done = {id(clips[0]): first}

            async def make(clip):
                if id(clip) in done:
                    return done.pop(id(clip))
                return await clipper.make_clip(job["url"], clip, work)

            await send_reels(status, clips, make, say)
            if rest:
                MORE[chat_id] = {"url": job["url"], "clips": rest}
                await status.answer(
                    f"Podkastda yana {len(rest)} ta siz gapirgan joy bor.",
                    reply_markup=kb([[(f"➕ Yana {min(len(rest), config.CLIPS_MAX)} ta klip", "more")]]),
                )
    except Exception as e:
        logging.exception("clip job failed")
        await say(f"❌ Xato: {e}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def cut_pending(status: Message, bot: Bot, chat_id: int, file_id: str, clips: list):
    work = WORK / uuid.uuid4().hex
    work.mkdir(parents=True, exist_ok=True)

    async def say(t):
        try:
            await status.edit_text(t)
        except Exception:
            pass

    try:
        async with job_lock:
            src = work / "podcast.mp4"
            if config.TELEGRAM_API_SERVER:
                f = await bot.get_file(file_id)
                shutil.move(f.file_path, src)
            else:
                await bot.download(file_id, destination=src)
            await send_reels(status, clips, lambda c: clipper.cut_from_file(src, c, work), say)
            drop_pending(chat_id)
    except Exception as e:
        logging.exception("pending cut failed")
        await say(f"❌ Xato: {e}")
    finally:
        shutil.rmtree(work, ignore_errors=True)


@router.callback_query(F.data == "more")
async def more_clips(c: CallbackQuery):
    await c.answer()
    job = MORE.pop(c.message.chat.id, None)
    if not job:
        return await c.message.edit_text("Qolgan kliplar topilmadi — linkni qayta yuboring.")
    await c.message.edit_text("✂️ Keyingi kliplar tayyorlanmoqda...")
    YT_JOBS[c.message.chat.id] = {"url": job["url"], "clips": job["clips"]}
    for cl in job["clips"]:
        cl["speaker"] = cl.get("speaker") or "ME"
    await cut_clips(c.message, c.bot, c.message.chat.id, job["clips"][0]["speaker"])


@router.message(Command("bekor"))
async def cancel_pending(m: Message):
    drop_pending(m.chat.id)
    await m.answer("Kutilayotgan kliplar bekor qilindi. Endi yuborgan videoingiz oddiy unikalizatsiyaga ketadi.")


@router.message(F.text)
async def fallback_text(m: Message):
    if not allowed(m.from_user):
        return
    logging.info("Tushunilmagan matn: %r", (m.text or "")[:200])
    await m.answer("Video fayl yoki YouTube link yuboring. /start — yordam")


if __name__ == "__main__":
    asyncio.run(main())
