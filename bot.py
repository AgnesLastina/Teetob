import os
import re
import subprocess
import tempfile
import asyncio
import logging
import httpx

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
            ["yt-dlp", "--no-playlist", "--no-warnings",
             "-f", "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
             "--merge-output-format", "mp4", "-o", out, url],
            capture_output=True, text=True, timeout=180,
        )
        return r.returncode == 0 and os.path.exists(out)
    except Exception as e:
        logger.exception("download failed: %s", e)
        return False

def process_format(inp: str, out: str, fmt: str) -> bool:
    if fmt == "9:16":
        vf = "scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black"
    elif fmt == "1:1":
        vf = "scale=1080:1080:force_original_aspect_ratio=decrease,pad=1080:1080:(ow-iw)/2:(oh-ih)/2:color=black"
    elif fmt == "original":
        # 直接复制，不转码
        try:
            subprocess.run(["cp", inp, out], check=True, timeout=30)
            return True
        except Exception:
            return False
    else:
        return False
    try:
        r = subprocess.run(
            ["ffmpeg", "-y", "-i", inp, "-vf", vf,
             "-c:v", "libx264", "-preset", "fast", "-crf", "23",
             "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out],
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

def cleanup(*paths):
    for p in paths:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except OSError:
            pass

# ========== 音乐识别 ==========

async def recognize_song(audio_path: str) -> dict | None:
    """用 Shazam 识别歌曲，返回 {title, artist, cover, shazam_url} 或 None"""
    try:
        shazam = Shazam()
        out = await shazam.recognize(audio_path)
        if not out or not out.get("track"):
            return None
        t = out["track"]
        return {
            "title": t.get("title", "Unknown"),
            "artist": t.get("subtitle", "Unknown"),
            "cover": t.get("images", {}).get("coverart"),
            "shazam_url": t.get("url"),
        }
    except Exception as e:
        logger.warning("shazam recognize failed: %s", e)
        return None

async def search_similar_tracks(title: str, artist: str, limit: int = 5) -> list[dict]:
    """通过 iTunes Search API 查找相似/原版曲目"""
    try:
        query = f"{title} {artist}".strip()
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(
                "https://itunes.apple.com/search",
                params={"term": query, "media": "music", "limit": limit},
            )
            data = r.json()
        results = []
        for item in data.get("results", []):
            results.append({
                "title": item.get("trackName", "?"),
                "artist": item.get("artistName", "?"),
                "preview": item.get("previewUrl"),
                "apple_url": item.get("trackViewUrl"),
            })
        return results
    except Exception as e:
        logger.warning("itunes search failed: %s", e)
        return []

# ========== 处理器 ==========

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Отправь ссылку на TikTok.\n"
        "Выбери формат: 9:16 / 1:1 / оригинал.\n"
        "Под видео будет кнопка «🎵 Аудио», а после извлечения — "
        "«🔍 Найти песню» для распознавания."
    )

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = update.message.text or ""
    url = extract_url(text)
    if not url:
        if update.effective_chat.type == "private":
            await update.message.reply_text("Отправь ссылку на TikTok.")
        return

    ctx.user_data["url"] = url
    kb = [
        [InlineKeyboardButton("9:16", callback_data="fmt_9:16"),
         InlineKeyboardButton("1:1", callback_data="fmt_1:1"),
         InlineKeyboardButton("Оригинал", callback_data="fmt_original")],
    ]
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
    ctx.user_data["final"] = final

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

    ctx.user_data["audio"] = audio

    # 发送音频 + 按钮「Найти песню」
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
        await msg.edit_text("❌ Не удалось распознать. Попробуй другой фрагмент.")
        return

    # 识别成功，展示信息 + 相似曲目
    text = (
        f"🎵 <b>{result['title']}</b>\n"
        f"👤 {result['artist']}\n"
    )
    if result.get("shazam_url"):
        text += f"🔗 <a href='{result['shazam_url']}'>Shazam</a>\n"

    similar = await search_similar_tracks(result["title"], result["artist"])
    kb = []
    if similar:
        text += "\n<b>Похожие / оригинал:</b>"
        for s in similar[:5]:
            label = f"{s['title']} — {s['artist']}"
            if s.get("apple_url"):
                kb.append([InlineKeyboardButton(label, url=s["apple_url"])])
            else:
                kb.append([InlineKeyboardButton(label, callback_data="noop")])

    # 如果识别出的就是原版，提供「下载 этот трек」提示
    kb.append([InlineKeyboardButton("🎧 Это оригинал", callback_data="noop")])

    await msg.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(kb) if kb else None)
    cleanup(audio)

async def noop(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()

# ========== 启动 ==========

def main():
    os.makedirs(TEMP_DIR, exist_ok=True)
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(CallbackQueryHandler(handle_format, pattern=r"^fmt_"))
    app.add_handler(CallbackQueryHandler(handle_audio, pattern=r"^audio_"))
    app.add_handler(CallbackQueryHandler(handle_find, pattern=r"^find_"))
    app.add_handler(CallbackQueryHandler(noop, pattern=r"^noop$"))

    logger.info("Bot starting...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
