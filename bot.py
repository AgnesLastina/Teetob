import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import httpx
from shazamio import Shazam
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
TEMP_DIR = os.getenv("TEMP_DIR", tempfile.gettempdir())
MAX_WORKERS = int(os.getenv("MAX_WORKERS", "5"))  # Количество параллельных обработчиков

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN not set")

TIKTOK_REGEX = re.compile(r"(https?://(?:www\.|vm\.|vt\.)?tiktok\.com/[^\s]+)")

# ================= Очередь и пул воркеров =================

request_queue: asyncio.Queue = asyncio.Queue()
worker_tasks: list[asyncio.Task] = []


async def queue_worker(worker_id: int):
    logger.info("Worker #%d started", worker_id)
    while True:
        job = await request_queue.get()
        try:
            await job()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.exception("Worker #%d: queue job failed: %s", worker_id, e)
        finally:
            request_queue.task_done()


def start_workers(count: int = MAX_WORKERS):
    """Запускает пул параллельных воркеров (вызывать при старте бота, например в post_init)."""
    for i in range(count):
        task = asyncio.create_task(queue_worker(i + 1))
        worker_tasks.append(task)


async def stop_workers():
    """Корректно останавливает воркеры при выключении бота (вызывать в post_shutdown)."""
    for task in worker_tasks:
        task.cancel()
    await asyncio.gather(*worker_tasks, return_exceptions=True)
    worker_tasks.clear()


def enqueue(coro_func, *args):
    loop = asyncio.get_running_loop()
    fut = loop.create_future()

    async def wrapper():
        try:
            res = await coro_func(*args)
            if not fut.done():
                fut.set_result(res)
        except Exception as e:
            if not fut.done():
                fut.set_exception(e)

    request_queue.put_nowait(wrapper)
    return fut


# ================= Утилиты =================


def extract_url(text: str) -> str | None:
    m = TIKTOK_REGEX.search(text)
    return m.group(0) if m else None


def _sync_resolve_tiktok_url(url: str) -> str:
    """Синхронная функция для выполнения в отдельном потоке."""
    try:
        r = subprocess.run(
            ["curl", "-sIL", "-o", "/dev/null", "-w", "%{url_effective}", url],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return r.stdout.strip() or url
    except Exception as e:
        logger.warning("Failed to resolve URL %s: %s", url, e)
        return url


async def resolve_tiktok_url(url: str) -> str:
    """Асинхронно разрешает короткую ссылку в отдельном потоке, не блокируя бота."""
    if "vt.tiktok.com" in url or "vm.tiktok.com" in url:
        return await asyncio.to_thread(_sync_resolve_tiktok_url, url)
    return url



def detect_post_type(url: str) -> str:
    """Определяет тип поста: 'photo' или 'video'."""
    full = resolve_tiktok_url(url)
    logger.info("Resolved URL: %s", full)

    if "/photo/" in full:
        return "photo"
    if "/video/" in full:
        return "video"

    # Резервный вариант: проверяем метаданные через yt-dlp
    r = subprocess.run(
        ["yt-dlp", "--dump-json", "--no-warnings", "--no-playlist", full],
        capture_output=True, text=True, timeout=60
    )
    if r.returncode == 0:
        try:
            info = json.loads(r.stdout)
            formats = info.get("formats", [])
            has_video = any(f.get("vcodec") not in (None, "none") for f in formats)
            return "video" if has_video else "photo"
        except Exception:
            pass
    return "unknown"


def run_cmd(cmd: list[str], timeout: int = 300) -> tuple[bool, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            logger.error("CMD FAILED: %s\nSTDERR: %s", " ".join(cmd), r.stderr[-1000:])
        return r.returncode == 0, r.stderr
    except Exception as e:
        logger.exception("CMD EXCEPTION: %s", e)
        return False, str(e)


def download_video(url: str, out: str) -> bool:
    base_out = os.path.splitext(out)[0] + ".%(ext)s"
    common = [
        "yt-dlp", "--no-playlist", "--no-warnings",
        "--referer", "https://www.tiktok.com/",
        "--add-header",
        "User-Agent:Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        "--socket-timeout", "30", "--retries", "3",
    ]
    formats = [
        "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "best", "worst",
    ]
    for fmt in formats:
        ok, _ = run_cmd(common + ["-f", fmt, "--merge-output-format", "mp4", "-o", base_out, url])
        if ok:
            if os.path.exists(out) and os.path.getsize(out) > 0:
                return True
            for ext in ("mp4", "webm", "mkv"):
                cand = os.path.splitext(out)[0] + f".{ext}"
                if os.path.exists(cand) and os.path.getsize(cand) > 0:
                    os.replace(cand, out)
                    return True
    return False


async def download_photos_tikwm(url: str, out_dir: str) -> list[str]:
    """Скачивание фото-поста через tikwm API."""
    os.makedirs(out_dir, exist_ok=True)
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post("https://www.tikwm.com/api/", data={"url": url, "hd": "1"})
            data = r.json()
    except Exception as e:
        logger.warning("tikwm request failed: %s", e)
        return []

    if data.get("code") != 0:
        logger.warning("tikwm error: %s", data.get("msg"))
        return []

    images = data.get("data", {}).get("images", [])
    if not images:
        images = data.get("data", {}).get("image_post_info", {}).get("images", [])

    paths = []
    async with httpx.AsyncClient(timeout=60) as client:
        for i, img_url in enumerate(images):
            try:
                if not img_url.startswith("http"):
                    img_url = "https://www.tikwm.com" + img_url
                resp = await client.get(img_url)
                if resp.status_code == 200 and resp.content:
                    path = os.path.join(out_dir, f"{i+1:02d}.jpg")
                    with open(path, "wb") as f:
                        f.write(resp.content)
                    paths.append(path)
            except Exception as e:
                logger.warning("image download failed: %s", e)
    return paths


def process_format(inp: str, out: str, fmt: str) -> bool:
    if fmt == "original":
        try:
            subprocess.run(["cp", inp, out], check=True, timeout=30)
            return os.path.exists(out) and os.path.getsize(out) > 0
        except Exception:
            return False

    if fmt == "9:16":
        vf = ("scale=1080:1920:force_original_aspect_ratio=decrease,"
              "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black")
    elif fmt == "1:1":
        vf = ("scale=1080:1080:force_original_aspect_ratio=decrease,"
              "pad=1080:1080:(ow-iw)/2:(oh-ih)/2:color=black")
    else:
        return False

    ok, _ = run_cmd([
        "ffmpeg", "-y", "-i", inp, "-vf", vf,
        "-c:v", "libx264", "-preset", "fast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out,
    ])
    return ok and os.path.exists(out) and os.path.getsize(out) > 0


def extract_audio(video: str, audio: str) -> bool:
    ok, _ = run_cmd([
        "ffmpeg", "-y", "-i", video, "-vn",
        "-acodec", "libmp3lame", "-q:a", "2", audio,
    ])
    return ok and os.path.exists(audio) and os.path.getsize(audio) > 0


def _clean_dir(path: str):
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass


def download_track_multi(title: str, artist: str, out_path: str) -> bool:
    base_out = os.path.splitext(out_path)[0] + ".%(ext)s"
    queries = [
        ("ytsearch1:", f"{title} {artist}"),
        ("ytsearch1:", f"{artist} {title} official audio"),
        ("ytsearch1:", f"{title} {artist} lyrics"),
        ("ytsearch1:", f"{title} {artist} audio"),
        ("ytmsearch1:", f"{title} {artist}"),
        ("ytmsearch1:", f"{artist} {title}"),
        ("scsearch1:", f"{title} {artist}"),
        ("scsearch1:", f"{artist} {title}"),
    ]
    for prefix, q in queries:
        ok, _ = run_cmd([
            "yt-dlp", "--no-playlist", "--no-warnings",
            "--socket-timeout", "30", "--retries", "2",
            "-f", "bestaudio/best", "-x", "--audio-format", "mp3",
            "--audio-quality", "0", "--embed-metadata",
            "-o", base_out, f"{prefix}{q}",
        ], timeout=120)
        if ok and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            logger.info("Track via yt-dlp: %s%s", prefix, q)
            return True

    try:
        import musicdl
    except Exception:
        return False

    try:
        sources = ["NeteaseMusicClient", "QQMusicClient",
                   "KugouMusicClient", "KuwoMusicClient"]
        try:
            client = musicdl.MusicClient(music_sources=sources)
        except Exception:
            client = musicdl.MusicClient()

        results = client.search(keyword=f"{title} {artist}")
        for source_name, song_list in results.items():
            if not song_list:
                continue
            for song in song_list[:2]:
                tmp_dir = tempfile.mkdtemp(prefix="musicdl_", dir=TEMP_DIR)
                try:
                    client.download(song, savedir=tmp_dir)
                    downloaded = None
                    for f in os.listdir(tmp_dir):
                        if f.lower().endswith((".mp3", ".m4a", ".flac")):
                            downloaded = os.path.join(tmp_dir, f)
                            break
                    if downloaded and os.path.getsize(downloaded) > 0:
                        if downloaded.lower().endswith(".mp3"):
                            shutil.move(downloaded, out_path)
                        else:
                            ok, _ = run_cmd([
                                "ffmpeg", "-y", "-i", downloaded,
                                "-vn", "-acodec", "libmp3lame", "-q:a", "2", out_path,
                            ])
                            if not ok:
                                continue
                        if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                            logger.info("Track via musicdl: %s", source_name)
                            return True
                except Exception as e:
                    logger.warning("musicdl download failed (%s): %s", source_name, e)
                finally:
                    _clean_dir(tmp_dir)
    except Exception as e:
        logger.warning("musicdl search failed: %s", e)

    return False


def cleanup(*paths):
    for p in paths:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


async def recognize_song(audio_path: str) -> dict | None:
    try:
        shazam = Shazam()
        out = await shazam.recognize(audio_path)
        if not out or not out.get("track"):
            return None
        t = out["track"]
        return {
            "title": t.get("title", "Unknown"),
            "artist": t.get("subtitle", "Unknown"),
            "shazam_url": t.get("url"),
        }
    except Exception as e:
        logger.warning("shazam failed: %s", e)
        return None


# ================= Обработчики =================

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Отправь ссылку на TikTok (видео или фото).\n"
        "Для видео: выбери формат (9:16 / 1:1 / оригинал).\n"
        "Для фото: бот пришлёт все изображения.\n"
        "Запросы обрабатываются по очереди."
    )


async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    url = extract_url(update.message.text or "")
    if not url:
        if update.effective_chat.type == "private":
            await update.message.reply_text("Отправь ссылку на TikTok.")
        return

    msg = await update.message.reply_text("🔍 Определяю тип поста...")
    post_type = await asyncio.to_thread(detect_post_type, url)

    if post_type == "photo":
        await msg.edit_text("🖼 Фото-пост обнаружен. Добавляю в очередь...")
        fut = enqueue(process_photo_post, update, ctx, url, msg)
        try:
            await fut
        except Exception as e:
            logger.exception("photo post failed: %s", e)
            await msg.edit_text("❌ Ошибка при скачивании фото.")
        return

    await msg.edit_text("🎬 Видео обнаружено. Выбери формат:")
    ctx.user_data["url"] = url
    kb = [[
        InlineKeyboardButton("9:16", callback_data="fmt_9:16"),
        InlineKeyboardButton("1:1", callback_data="fmt_1:1"),
        InlineKeyboardButton("Оригинал", callback_data="fmt_original"),
    ]]
    await update.message.reply_text("Выбери формат:", reply_markup=InlineKeyboardMarkup(kb))


async def process_photo_post(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                              url: str, status_msg):
    vid = str(abs(hash(url)))
    out_dir = os.path.join(TEMP_DIR, f"{vid}_photos")
    _clean_dir(out_dir)

    await status_msg.edit_text("⏳ Скачиваю фото...")
    photos = await download_photos_tikwm(url, out_dir)

    if not photos:
        _clean_dir(out_dir)
        await status_msg.edit_text(
            "❌ Не удалось скачать фото. Возможно, пост приватный или ссылка недействительна."
        )
        return

    await status_msg.edit_text(f"📤 Отправляю {len(photos)} фото...")

    try:
        if len(photos) <= 10:
            media = [InputMediaPhoto(open(p, "rb")) for p in photos]
            await update.message.reply_media_group(media=media)
        else:
            for i in range(0, len(photos), 10):
                batch = photos[i:i + 10]
                media = [InputMediaPhoto(open(p, "rb")) for p in batch]
                await update.message.reply_media_group(media=media)
    except Exception as e:
        logger.exception("send photos failed: %s", e)
        for p in photos:
            try:
                with open(p, "rb") as f:
                    await update.message.reply_photo(photo=f)
            except Exception:
                pass

    _clean_dir(out_dir)
    try:
        await status_msg.delete()
    except Exception:
        pass


async def handle_format(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    url = ctx.user_data.get("url")
    if not url:
        await q.edit_message_text("Ссылка устарела.")
        return

    fmt = q.data.replace("fmt_", "")
    msg = await q.edit_message_text(f"⏳ В очереди: скачиваю ({fmt})...")

    fut = enqueue(process_video, update, ctx, url, fmt, msg)
    try:
        await fut
    except Exception as e:
        logger.exception("video process failed: %s", e)
        await msg.edit_text("❌ Ошибка при обработке видео.")


async def process_video(update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                        url: str, fmt: str, status_msg):
    vid = str(abs(hash(url + fmt)))
    raw = os.path.join(TEMP_DIR, f"{vid}_raw.mp4")
    final = os.path.join(TEMP_DIR, f"{vid}_final.mp4")

    await status_msg.edit_text(f"⏳ Скачиваю видео ({fmt})...")
    if not await asyncio.to_thread(download_video, url, raw):
        cleanup(raw)
        await status_msg.edit_text("❌ Не удалось скачать видео.")
        return

    if not await asyncio.to_thread(process_format, raw, final, fmt):
        cleanup(raw, final)
        await status_msg.edit_text("❌ Ошибка обработки видео.")
        return

    ctx.user_data["vid"] = vid
    kb = [[InlineKeyboardButton("🎵 Скачать аудио", callback_data=f"audio_{vid}")]]
    try:
        with open(final, "rb") as f:
            await status_msg.reply_video(
                video=f,
                caption=f"✅ Готово ({fmt})",
                reply_markup=InlineKeyboardMarkup(kb),
                supports_streaming=True,
            )
    except Exception as e:
        logger.exception("send video failed: %s", e)
        await status_msg.edit_text("❌ Не удалось отправить видео.")
        cleanup(raw, final)
        return

    cleanup(raw)
    try:
        await status_msg.delete()
    except Exception:
        pass


async def handle_audio(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    vid = q.data.replace("audio_", "")
    final = os.path.join(TEMP_DIR, f"{vid}_final.mp4")
    audio = os.path.join(TEMP_DIR, f"{vid}.mp3")

    if not os.path.exists(final):
        await q.answer("Файл устарел.", show_alert=True)
        return

    await q.edit_message_reply_markup(reply_markup=None)
    msg = await q.message.reply_text("⏳ Извлекаю аудио...")

    if not await asyncio.to_thread(extract_audio, final, audio):
        await msg.edit_text("❌ Ошибка извлечения аудио.")
        return

    kb = [[InlineKeyboardButton("🔍 Найти песню", callback_data=f"find_{vid}")]]
    try:
        with open(audio, "rb") as f:
            await q.message.reply_audio(
                audio=f,
                caption="🎵 Аудио из видео",
                reply_markup=InlineKeyboardMarkup(kb),
            )
    except Exception as e:
        logger.exception("send audio failed: %s", e)
        await msg.edit_text("❌ Не удалось отправить аудио.")
        return

    try:
        await msg.delete()
    except Exception:
        pass


async def handle_find(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    vid = q.data.replace("find_", "")
    audio = os.path.join(TEMP_DIR, f"{vid}.mp3")
    if not os.path.exists(audio):
        await q.answer("Аудио устарело.", show_alert=True)
        return

    await q.edit_message_reply_markup(reply_markup=None)
    msg = await q.message.reply_text("🔍 Распознаю песню...")

    result = await recognize_song(audio)
    if not result:
        await msg.edit_text("❌ Не удалось распознать песню.")
        return

    ctx.user_data["recognized"] = result
    ctx.user_data["vid"] = vid

    title = result["title"]
    artist = result["artist"]
    text = f"🎵 <b>{title}</b>\n👤 {artist}"

    kb = [[InlineKeyboardButton(f"⬇️ {title} - {artist}", callback_data=f"dl_{vid}")]]
    if result.get("shazam_url"):
        kb.append([InlineKeyboardButton("🔗 Shazam", url=result["shazam_url"])])

    await msg.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb))


async def handle_download_original(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()

    result = ctx.user_data.get("recognized")
    vid = q.data.replace("dl_", "")
    if not result:
        await q.answer("Нет данных для скачивания.", show_alert=True)
        return

    title = result["title"]
    artist = result["artist"]
    msg = await q.edit_message_text(
        f"⏳ В очереди: ищу и скачиваю\n<b>{title} - {artist}</b>",
        parse_mode="HTML",
    )

    out_path = os.path.join(TEMP_DIR, f"{vid}_orig.mp3")
    ok = await asyncio.to_thread(download_track_multi, title, artist, out_path)
    if not ok:
        await msg.edit_text("❌ Не удалось найти трек ни в одном источнике.")
        return

    try:
        with open(out_path, "rb") as f:
            await q.message.reply_audio(
                audio=f,
                caption=f"🎵 {title} - {artist}",
            )
    except Exception as e:
        logger.exception("send track failed: %s", e)
        await msg.edit_text("❌ Не удалось отправить трек.")
        return

    cleanup(out_path)
    try:
        await msg.delete()
    except Exception:
        pass


# ================= Запуск =================

async def post_init(application: Application):
    start_workers(MAX_WORKERS)


async def post_shutdown(application: Application):
    await stop_workers()


def main():
    os.makedirs(TEMP_DIR, exist_ok=True)
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )


    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(handle_format, pattern=r"^fmt_"))
    app.add_handler(CallbackQueryHandler(handle_audio, pattern=r"^audio_"))
    app.add_handler(CallbackQueryHandler(handle_find, pattern=r"^find_"))
    app.add_handler(CallbackQueryHandler(handle_download_original, pattern=r"^dl_"))

    logger.info("Bot starting...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
