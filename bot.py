import os
import re
import subprocess
import tempfile
import asyncio
import logging

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, filters, ContextTypes,
)
from shazamio import Shazam

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
TEMP_DIR = os.getenv("TEMP_DIR", tempfile.gettempdir())
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN not set")

TIKTOK_REGEX = re.compile(
    r"(https?://(?:www\.)?(?:tiktok\.com|vt\.tiktok\.com|vm\.tiktok\.com)/[^\s]+)"
)


def extract_url(text: str) -> str | None:
    m = TIKTOK_REGEX.search(text)
    return m.group(0) if m else None


def download_video(url: str, out: str) -> bool:
    try:
        r = subprocess.run(
            [
                "yt-dlp", "--no-playlist", "--no-warnings",
                "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                "--merge-output-format", "mp4",
                "-o", out, url,
            ],
            capture_output=True, text=True, timeout=180,
        )
        return r.returncode == 0 and os.path.exists(out)
    except Exception as e:
        logger.exception("download failed: %s", e)
        return False


def process_format(inp: str, out: str, fmt: str) -> bool:
    if fmt == "original":
        try:
            subprocess.run(["cp", inp, out], check=True, timeout=30)
            return True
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

    try:
        r = subprocess.run(
            [
                "ffmpeg", "-y", "-i", inp, "-vf", vf,
                "-c:v", "libx264", "-preset", "fast", "-crf", "23",
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out,
            ],
            capture_output=True, text=True, timeout=300,
        )
        return r.returncode == 0 and os.path.exists(out)
    except Exception as e:
        logger.exception("format failed: %s", e)
        return False


def extract_audio(video: str, audio: str) -> bool:
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-i", video, "-vn",
             "-acodec", "libmp3lame", "-q:a", "2", audio],
            capture_output=True, text=True, timeout=180,
        )
        return r.returncode == 0 and os.path.exists(audio)
    except Exception:
        return False


def download_track(title: str, artist: str, out_dir: str, vid: str) -> str | None:
    """Скачивает оригинал трека через yt-dlp (YouTube, fallback SoundCloud).
    Возвращает путь к mp3 или None."""
    query = f"{title} {artist} audio"
    out_template = os.path.join(out_dir, f"{vid}_orig.%(ext)s")

    for source in ("ytsearch1:", "scsearch1:"):
        try:
            r = subprocess.run(
                [
                    "yt-dlp", "--no-playlist", "--no-warnings",
                    "-f", "bestaudio/best",
                    "-x", "--audio-format", "mp3", "--audio-quality", "0",
                    "--embed-metadata",
                    "-o", out_template,
                    f"{source}{query}",
                ],
                capture_output=True, text=True, timeout=180,
            )
            if r.returncode == 0:
                candidate = os.path.join(out_dir, f"{vid}_orig.mp3")
                if os.path.exists(candidate):
                    return candidate
        except Exception as e:
            logger.warning("download_track %s failed: %s", source, e)
    return None


def cleanup(*paths):
    for p in paths:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


# ========== Распознавание ==========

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


# ========== Обработчики ==========

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Отправь ссылку на TikTok.\n"
        "Выбери формат: 9:16 / 1:1 / оригинал.\n"
        "Под видео — «🎵 Скачать аудио», затем «🔍 Найти песню», "
        "затем «⬇️ Скачать оригинал MP3»."
    )


async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    url = extract_url(update.message.text or "")
    if not url:
        if update.effective_chat.type == "private":
            await update.message.reply_text("Отправь ссылку на TikTok.")
        return

    ctx.user_data["url"] = url
    kb = [[
        InlineKeyboardButton("9:16", callback_data="fmt_9:16"),
        InlineKeyboardButton("1:1", callback_data="fmt_1:1"),
        InlineKeyboardButton("Оригинал", callback_data="fmt_original"),
    ]]
    await update.message.reply_text("Выбери формат:", reply_markup=InlineKeyboardMarkup(kb))


async def handle_format(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    url = ctx.user_data.get("url")
    if not url:
        await q.edit_message_text("Ссылка устарела.")
        return

    fmt = q.data.replace("fmt_", "")
    await q.edit_message_text(f"⏳ Скачиваю ({fmt})...")

    vid = str(abs(hash(url)))
    raw = os.path.join(TEMP_DIR, f"{vid}_raw.mp4")
    final = os.path.join(TEMP_DIR, f"{vid}_final.mp4")

    if not await asyncio.to_thread(download_video, url, raw):
        cleanup(raw)
        await q.edit_message_text("❌ Не удалось скачать.")
        return

    if not await asyncio.to_thread(process_format, raw, final, fmt):
        cleanup(raw, final)
        await q.edit_message_text("❌ Ошибка обработки.")
        return

    ctx.user_data["vid"] = vid
    kb = [[InlineKeyboardButton("🎵 Скачать аудио", callback_data=f"audio_{vid}")]]
    with open(final, "rb") as f:
        await q.message.reply_video(
            video=f,
            caption=f"✅ Готово ({fmt})",
            reply_markup=InlineKeyboardMarkup(kb),
            supports_streaming=True,
        )
    cleanup(raw)
    try:
        await q.delete_message()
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
        await msg.edit_text("❌ Ошибка извлечения.")
        return

    kb = [[InlineKeyboardButton("🔍 Найти песню", callback_data=f"find_{vid}")]]
    with open(audio, "rb") as f:
        await q.message.reply_audio(
            audio=f,
            caption="🎵 Аудио из видео",
            reply_markup=InlineKeyboardMarkup(kb),
        )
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

    text = f"🎵 <b>{result['title']}</b>\n👤 {result['artist']}"
    kb = [[InlineKeyboardButton("⬇️ Скачать оригинал (MP3)", callback_data=f"dl_{vid}")]]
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

    await q.edit_message_text(f"⏳ Скачиваю «{result['title']}»...")

    out = await asyncio.to_thread(
        download_track, result["title"], result["artist"], TEMP_DIR, vid
    )
    if not out:
        await q.edit_message_text("❌ Не удалось найти/скачать трек.")
        return

    with open(out, "rb") as f:
        await q.message.reply_audio(
            audio=f,
            caption=f"🎵 {result['title']} — {result['artist']}",
        )
    cleanup(out)
    try:
        await q.delete_message()
    except Exception:
        pass


# ========== Запуск ==========

def main():
    os.makedirs(TEMP_DIR, exist_ok=True)
    app = Application.builder().token(BOT_TOKEN).build()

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
