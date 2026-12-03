import os
import re
import subprocess
import tempfile
import asyncio
import logging
from pathlib import Path

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    filters,
    ContextTypes,
)

# ================= 日志 =================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ================= 配置 =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
TEMP_DIR = os.getenv("TEMP_DIR", tempfile.gettempdir())
MAX_FILE_AGE_SECONDS = int(os.getenv("MAX_FILE_AGE_SECONDS", "3600"))  # 1 час

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable is not set!")

# ================= Утилиты =================

TIKTOK_REGEX = re.compile(
    r"(https?://(?:www\.)?(?:tiktok\.com|vt\.tiktok\.com|vm\.tiktok\.com)/[^\s]+)"
)


def extract_tiktok_url(text: str) -> str | None:
    match = TIKTOK_REGEX.search(text)
    return match.group(0) if match else None


def download_tiktok_video(url: str, output_path: str) -> bool:
    """Скачивание TikTok-видео без водяного знака через yt-dlp."""
    try:
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "--no-warnings",
            "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "--merge-output-format", "mp4",
            "-o", output_path,
            url,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if result.returncode != 0:
            logger.error("yt-dlp error: %s", result.stderr)
            return False
        return os.path.exists(output_path)
    except Exception as e:
        logger.exception("download_tiktok_video failed: %s", e)
        return False


def process_video_format(input_path: str, output_path: str, format_type: str) -> bool:
    """Добавляет чёрные поля: 9:16 -> 1080x1920, 1:1 -> 1080x1080."""
    try:
        if format_type == "9:16":
            vf = (
                "scale=1080:1920:force_original_aspect_ratio=decrease,"
                "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black"
            )
        elif format_type == "1:1":
            vf = (
                "scale=1080:1080:force_original_aspect_ratio=decrease,"
                "pad=1080:1080:(ow-iw)/2:(oh-ih)/2:color=black"
            )
        else:
            return False

        cmd = [
            "ffmpeg", "-y",
            "-i", input_path,
            "-vf", vf,
            "-c:v", "libx264", "-preset", "fast", "-crf", "23",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            output_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            logger.error("ffmpeg error: %s", result.stderr)
            return False
        return os.path.exists(output_path)
    except Exception as e:
        logger.exception("process_video_format failed: %s", e)
        return False


def extract_audio_from_video(video_path: str, audio_path: str) -> bool:
    """Извлекает аудио в MP3."""
    try:
        cmd = [
            "ffmpeg", "-y",
            "-i", video_path,
            "-vn",
            "-acodec", "libmp3lame",
            "-q:a", "2",
            audio_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if result.returncode != 0:
            logger.error("ffmpeg audio error: %s", result.stderr)
            return False
        return os.path.exists(audio_path)
    except Exception as e:
        logger.exception("extract_audio_from_video failed: %s", e)
        return False


def cleanup_files(*paths: str) -> None:
    for p in paths:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


def video_paths(video_id: str) -> tuple[str, str, str]:
    """Возвращает (raw, final, audio) пути для заданного id."""
    raw = os.path.join(TEMP_DIR, f"{video_id}_raw.mp4")
    final = os.path.join(TEMP_DIR, f"{video_id}_final.mp4")
    audio = os.path.join(TEMP_DIR, f"{video_id}.mp3")
    return raw, final, audio


# ================= Обработчики =================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "👋 Привет!\n\n"
        "Отправь мне ссылку на TikTok-видео, и я предложу формат:\n"
        "• 9:16 — вертикальное с чёрными полями\n"
        "• 1:1 — квадратное с чёрными полями\n\n"
        "Под готовым видео будет кнопка «🎵 Скачать аудио»."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Как пользоваться:\n"
        "1. Отправь ссылку на TikTok (в ЛС или в группе).\n"
        "2. Выбери формат.\n"
        "3. Получи видео и нажми «🎵 Скачать аудио», чтобы получить MP3."
    )


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text or ""
    url = extract_tiktok_url(text)

    if not url:
        if update.effective_chat.type == "private":
            await update.message.reply_text(
                "Пожалуйста, отправь ссылку на TikTok-видео."
            )
        return

    context.user_data["tiktok_url"] = url

    keyboard = [
        [
            InlineKeyboardButton("📱 9:16 (вертикаль)", callback_data="fmt_9:16"),
            InlineKeyboardButton("⬛ 1:1 (квадрат)", callback_data="fmt_1:1"),
        ]
    ]
    await update.message.reply_text(
        "📥 Ссылка получена. Выбери формат:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def handle_format_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    url = context.user_data.get("tiktok_url")
    if not url:
        await query.edit_message_text("❌ Ссылка устарела. Отправь TikTok-ссылку заново.")
        return

    format_type = query.data.replace("fmt_", "")
    await query.edit_message_text(f"⏳ Скачиваю и обрабатываю видео ({format_type})...")

    video_id = str(abs(hash(url)))
    raw_path, final_path, _ = video_paths(video_id)

    ok = await asyncio.to_thread(download_tiktok_video, url, raw_path)
    if not ok:
        cleanup_files(raw_path)
        await query.edit_message_text("❌ Не удалось скачать видео. Проверь ссылку.")
        return

    ok = await asyncio.to_thread(process_video_format, raw_path, final_path, format_type)
    if not ok:
        cleanup_files(raw_path, final_path)
        await query.edit_message_text("❌ Не удалось обработать видео.")
        return

    context.user_data["last_video_id"] = video_id

    keyboard = [[InlineKeyboardButton("🎵 Скачать аудио", callback_data=f"audio_{video_id}")]]
    with open(final_path, "rb") as video_file:
        await query.message.reply_video(
            video=video_file,
            caption=f"✅ Готово ({format_type}). Нажми кнопку, чтобы получить аудио.",
            reply_markup=InlineKeyboardMarkup(keyboard),
            supports_streaming=True,
        )

    cleanup_files(raw_path)

    try:
        await query.delete_message()
    except Exception:
        pass


async def handle_audio_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    video_id = query.data.replace("audio_", "")
    _, final_path, audio_path = video_paths(video_id)

    if not os.path.exists(final_path):
        await query.answer("❌ Файл устарел. Отправь ссылку заново.", show_alert=True)
        return

    await query.edit_message_reply_markup(reply_markup=None)
    status_msg = await query.message.reply_text("⏳ Извлекаю аудио...")

    ok = await asyncio.to_thread(extract_audio_from_video, final_path, audio_path)
    if not ok:
        await status_msg.edit_text("❌ Не удалось извлечь аудио.")
        return

    with open(audio_path, "rb") as audio_file:
        await query.message.reply_audio(
            audio=audio_file,
            caption="🎵 Аудио из видео",
        )

    try:
        await status_msg.delete()
    except Exception:
        pass

    cleanup_files(audio_path, final_path)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Unhandled error: %s", context.error)


# ================= Точка входа =================

def main() -> None:
    os.makedirs(TEMP_DIR, exist_ok=True)

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(handle_format_choice, pattern=r"^fmt_"))
    app.add_handler(CallbackQueryHandler(handle_audio_request, pattern=r"^audio_"))
    app.add_error_handler(error_handler)

    logger.info("Bot starting...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
