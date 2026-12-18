# TikTok No-Watermark Telegram Bot

A Telegram bot that accepts public TikTok links, resolves a downloadable video through supported third-party services, and sends the video or a fallback download link.

## Requirements

- Python 3.10 or newer
- A Telegram bot token from BotFather

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export BOT_TOKEN="your-telegram-bot-token"
python app.py
```

The bot uses Telegram long polling. The small Flask server listens on `0.0.0.0:$PORT` (default `5000`); `/` and `/health` return JSON status responses for hosting-platform health checks.

## Configuration

| Variable | Default | Description |
|---|---:|---|
| `BOT_TOKEN` | required | Telegram bot token |
| `PORT` | `5000` | Health server port |
| `MAX_UPLOAD_MB` | `48` | Maximum temporary download size before falling back to a link |
| `CACHE_TTL_SECONDS` | `1800` | Successful result cache lifetime |
| `CACHE_MAX_ITEMS` | `256` | Maximum in-memory cache entries |
| `LOG_LEVEL` | `INFO` | Python logging level |

Do not commit your bot token. Configure it in your hosting provider's secret/environment-variable settings. Keep in mind that third-party resolver availability and TikTok's link formats can change over time. Only download or share content you have permission to use, and comply with TikTok's terms and applicable laws.
