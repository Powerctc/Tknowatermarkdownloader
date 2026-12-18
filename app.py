"""TikTok no-watermark Telegram bot with bounded caching and safe temp downloads."""
import html
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import quote, urlparse

import requests
import telebot
from flask import Flask, jsonify
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment variable required")

PORT = int(os.getenv("PORT", "5000"))
MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_MB", "48")) * 1024 * 1024
CACHE_TTL = int(os.getenv("CACHE_TTL_SECONDS", "1800"))
CACHE_MAX_ITEMS = int(os.getenv("CACHE_MAX_ITEMS", "256"))
HTTP_TIMEOUT = (8, 20)

bot = telebot.TeleBot(BOT_TOKEN, threaded=True, num_threads=4)
app = Flask(__name__)
session = requests.Session()
HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    "Referer": "https://www.tiktok.com/",
    "Accept": "application/json, text/plain, */*",
}

_cache = {}
_cache_lock = threading.Lock()


def get_from_cache(key):
    now = datetime.utcnow()
    with _cache_lock:
        item = _cache.get(key)
        if item and now < item["expire"]:
            return item["data"]
        _cache.pop(key, None)
    return None


def save_to_cache(key, data):
    now = datetime.utcnow()
    with _cache_lock:
        expired = [k for k, v in _cache.items() if v["expire"] <= now]
        for k in expired:
            _cache.pop(k, None)
        while len(_cache) >= CACHE_MAX_ITEMS:
            _cache.pop(next(iter(_cache)))
        _cache[key] = {"data": data, "expire": now + timedelta(seconds=CACHE_TTL)}


def escape_html(text):
    return html.escape(str(text or ""), quote=True)


def extract_hashtags_from_desc(desc):
    return " ".join(re.findall(r"#[\w\u1000-\u109f]+", desc or ""))


def clean_caption(desc):
    desc = re.sub(r"https?://\S+", "", desc or "")
    desc = re.sub(r"@\w+", "", desc)
    desc = re.sub(r"\s+", " ", desc).strip()
    return (desc[:150] or "TikTok Video")


def is_tiktok_url(value):
    try:
        parsed = urlparse(value.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        return parsed.scheme in ("http", "https") and (host == "tiktok.com" or host.endswith(".tiktok.com") or host == "douyin.com" or host.endswith(".douyin.com"))
    except ValueError:
        return False


def expand_tiktok_url(url):
    url = url.strip().split("?")[0]
    try:
        host = (urlparse(url).hostname or "").lower()
        if host in ("vt.tiktok.com", "vm.tiktok.com") or "/t/" in url:
            response = session.get(url, headers=HEADERS, allow_redirects=True, timeout=HTTP_TIMEOUT)
            final = response.url.split("?")[0]
            if is_tiktok_url(final):
                return final
    except requests.RequestException as exc:
        logger.warning("Short-link expansion failed: %s", exc)
    return url


def download_file(url, max_bytes=MAX_UPLOAD_BYTES):
    """Stream into a unique temporary file; never trust remote content-length alone."""
    path = None
    try:
        with session.get(url, headers=HEADERS, stream=True, timeout=(10, 90)) as response:
            response.raise_for_status()
            length = int(response.headers.get("content-length", 0) or 0)
            if length > max_bytes:
                return None
            with tempfile.NamedTemporaryFile(prefix="tiktok_", suffix=".mp4", delete=False) as target:
                path = target.name
                total = 0
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        target.close()
                        os.remove(path)
                        return None
                    target.write(chunk)
        return path
    except (requests.RequestException, OSError, ValueError) as exc:
        logger.warning("Download failed: %s", exc)
        if path and os.path.exists(path):
            os.remove(path)
        return None


def extract_from_cobalt(data):
    if isinstance(data, dict) and data.get("status") in ("stream", "redirect", "picker"):
        video_url = data.get("url")
        if not video_url and isinstance(data.get("picker"), list) and data["picker"]:
            video_url = data["picker"][0].get("url")
        if video_url:
            return video_url, "TikTok Video", "TikTok Video", ""
    return None, None, "", ""


def extract_from_tikwm(data):
    if isinstance(data, dict) and data.get("code") == 0 and isinstance(data.get("data"), dict):
        item = data["data"]
        author_data = item.get("author") or {}
        title = item.get("title") or item.get("desc") or ""
        return item.get("hdplay") or item.get("play") or item.get("wmplay"), title, title, author_data.get("nickname") or author_data.get("unique_id") or ""
    return None, None, "", ""


def get_video_info(original_link):
    cached = get_from_cache(original_link)
    if cached:
        return cached
    apis = [
        ("cobalt", "POST", "https://api.cobalt.tools/api/json", {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"}, {"url": original_link, "vQuality": "max"}, extract_from_cobalt),
        ("tikwm", "GET", "https://www.tikwm.com/api/?url=" + quote(original_link, safe="") + "&hd=1", HEADERS, None, extract_from_tikwm),
        ("tikwm-post", "POST", "https://www.tikwm.com/api/", HEADERS, {"url": original_link, "hd": 1}, extract_from_tikwm),
    ]
    last_error = "No downloader returned a video"
    for name, method, endpoint, headers, payload, extractor in apis:
        try:
            if method == "POST":
                response = session.post(endpoint, json=payload, headers=headers, timeout=HTTP_TIMEOUT) if name == "cobalt" else session.post(endpoint, data=payload, headers=headers, timeout=HTTP_TIMEOUT)
            else:
                response = session.get(endpoint, headers=headers, timeout=HTTP_TIMEOUT)
            response.raise_for_status()
            video_url, title, desc, author = extractor(response.json())
            if video_url and urlparse(video_url).scheme in ("https", "http"):
                result = {"video_url": video_url, "title": title or "TikTok Video", "desc": desc or title or "TikTok Video", "author": author}
                save_to_cache(original_link, result)
                logger.info("Resolved video using %s", name)
                return result
            last_error = "No video in response"
        except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
            last_error = str(exc)
            logger.warning("%s API failed: %s", name, exc)
    return {"error": last_error}


@bot.message_handler(commands=["start", "help"])
def send_welcome(message):
    text = ("👋 <b>မင်္ဂလာပါ သယ်ရင်းရေ</b>\n\n"
            "🚀 <b>TikTok No Watermark Downloader</b>\n\n"
            "TikTok link ကို ပို့လိုက်ပါ။ Caption နဲ့ hashtag တွေပါအောင် ရယူပေးပါမယ်။")
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(InlineKeyboardButton("👥 Admin Group", url="https://t.me/addlist/uO9JW9MOK-ZlM2M9"), InlineKeyboardButton("👤 Admin FB", url="https://www.facebook.com/share/1D51YRzmjL/"))
    bot.send_message(message.chat.id, text, parse_mode="HTML", reply_markup=markup)


@bot.message_handler(func=lambda message: bool(message.text) and not message.text.startswith("/"))
def handle_tiktok(message):
    user_link = message.text.strip()
    if not is_tiktok_url(user_link):
        bot.reply_to(message, "💡 မှန်ကန်တဲ့ TikTok link တစ်ခု ပို့ပေးပါ။")
        return
    try:
        bot.delete_message(message.chat.id, message.message_id)
    except telebot.apihelper.ApiException:
        logger.debug("Could not delete incoming message")
    status = bot.send_message(message.chat.id, "⏳ ဗီဒီယို ရှာနေပါတယ်…")
    try:
        original_link = expand_tiktok_url(user_link)
        result = get_video_info(original_link)
        if "error" in result:
            bot.edit_message_text("❌ ဗီဒီယို ရှာမတွေ့ပါ။ Private ဖြစ်ခြင်း၊ link မှားခြင်း သို့မဟုတ် ဖျက်ထားခြင်း ဖြစ်နိုင်ပါတယ်။", message.chat.id, status.message_id)
            return

        desc, author = result["desc"], result["author"]
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(InlineKeyboardButton("🔗 Original Link", url=user_link), InlineKeyboardButton("👥 Join Group", url="https://t.me/addlist/uO9JW9MOK-ZlM2M9"))
        author_line = f"👤 <b>{escape_html(author)}</b>\n" if author else ""
        tags = "#BFA_STREAM_TV #TikTok #NoWatermark #bfaAi #bfastream"
        source_tags = extract_hashtags_from_desc(desc)
        caption = f"{author_line}🎬 <b>{escape_html(clean_caption(desc))}</b>\n\n⚡ {tags} {source_tags}"[:1000]
        bot.edit_message_text("📥 ဗီဒီယိုကို ပြင်ဆင်နေပါတယ်…", message.chat.id, status.message_id)
        file_path = download_file(result["video_url"])
        if file_path:
            try:
                with open(file_path, "rb") as video:
                    bot.send_video(message.chat.id, video, caption=caption, parse_mode="HTML", reply_markup=markup, supports_streaming=True, timeout=120)
                bot.delete_message(message.chat.id, status.message_id)
                return
            finally:
                try:
                    os.remove(file_path)
                except OSError:
                    logger.warning("Could not remove temporary file %s", file_path)
        safe_url = escape_html(result["video_url"])
        fallback = caption + f'\n\n⚠️ <a href="{safe_url}"><b>[ဒေါင်းလုဒ်ရန် နှိပ်ပါ]</b></a>'
        bot.send_message(message.chat.id, fallback, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
        bot.delete_message(message.chat.id, status.message_id)
    except Exception:
        logger.exception("Request processing failed")
        try:
            bot.edit_message_text("⚠️ လုပ်ဆောင်ရာတွင် အမှားတစ်ခု ဖြစ်သွားပါတယ်။ ခဏနေပြီး ပြန်ကြိုးစားပါ။", message.chat.id, status.message_id)
        except telebot.apihelper.ApiException:
            pass


@app.get("/")
def index():
    return jsonify({"status": "ok", "service": "TikTok downloader bot"})


@app.get("/health")
def health():
    return jsonify({"status": "healthy", "timestamp": int(time.time())}), 200


def run_flask():
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    logger.info("Bot starting")
    bot.remove_webhook()
    threading.Thread(target=run_flask, daemon=True, name="health-server").start()
    logger.info("Telegram polling started")
    bot.infinity_polling(timeout=60, long_polling_timeout=60)
