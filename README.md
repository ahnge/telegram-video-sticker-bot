# Telegram Video Sticker Bot

A Telegram bot that turns a short video (up to 5 seconds) into a Telegram
video sticker, and lets each user collect their stickers into sticker packs.

## What it does

1. You send the bot a video, GIF or video note up to 5 seconds long.
2. It replies with the video as a sticker, with buttons underneath:
   one for each of your packs, and **New pack**.
3. Tap a pack to add the sticker, or tap **New pack** and send a title.
   The bot replies with the pack's `t.me/addstickers/...` link.

Put an emoji in the video's caption to attach it to the sticker
(the default is 🙂).

### Commands

| Command    | What it does                                             |
|------------|----------------------------------------------------------|
| `/packs`   | List your packs with their links                         |
| `/newpack` | Explains how to start a new pack                         |
| `/delpack` | Delete one of your packs (asks for confirmation)         |
| `/remove`  | Reply to a sticker with this to remove it from your pack |
| `/mode`    | Choose what happens to videos between 3 and 5 seconds    |
| `/cancel`  | Cancel the current step                                  |

### The 3-second limit

Telegram does not accept video stickers longer than 3 seconds. Videos
between 3 and 5 seconds are sped up to fit by default (a 5-second video
plays about 1.7× faster). `/mode` switches to keeping only the first
3 seconds instead.

Every sticker is converted to what Telegram requires: WebM with VP9 video,
no audio, 512 px on the longer side, 30 fps, at most 256 KB.

## Running it

You need Python 3.10+, `ffmpeg` (with libvpx-vp9), and a bot token from
[@BotFather](https://t.me/BotFather).

```bash
pip install .
```

```bash
cp .env.example .env   # then put your token in BOT_TOKEN
```

```bash
python -m stickerbot
```

Or with Docker:

```bash
docker build -t stickerbot .
```

```bash
docker run -d --name stickerbot -e BOT_TOKEN=123456:ABC... -v stickerbot-data:/data stickerbot
```

The bot uses long polling, so it needs no public address or open ports.
Pack records and user settings live in a SQLite file under `DATA_DIR`
(`data/` by default).

## Converting without the bot

```bash
python -m stickerbot.convert input.mp4 sticker.webm
```

Add `--trim` to cut instead of speeding up.

## Tests

```bash
pip install ".[dev]"
```

```bash
pytest
```

The tests generate sample videos with ffmpeg and check the converted
stickers against Telegram's limits. They do not talk to Telegram.

## Layout

- `stickerbot/convert.py` – ffmpeg conversion and limit checks
- `stickerbot/bot.py` – Telegram handlers
- `stickerbot/storage.py` – SQLite storage for packs and settings
