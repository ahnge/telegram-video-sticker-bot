"""The Telegram bot: send it a short video, get a sticker, file it in a pack."""

from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import secrets
import tempfile
from collections import deque
from collections.abc import Awaitable
from pathlib import Path

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    InputSticker,
    Message,
    StickerSet,
    Update,
)
from telegram.constants import ChatAction, ParseMode, StickerFormat
from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .convert import (
    FIT_MODES,
    FIT_SPEEDUP,
    FIT_TRIM,
    MAX_INPUT_SECONDS,
    ConversionError,
    convert_to_sticker,
)
from .storage import Pack, Storage

log = logging.getLogger("stickerbot")

DEFAULT_EMOJI = "🙂"
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Bot API download limit
MAX_TITLE_LENGTH = 64
MAX_PACKS_PER_USER = 20
MAX_CONVERSIONS = 2  # ffmpeg runs at the same time, across all users

# One emoji: a flag, a keycap, or a pictograph with optional skin tone, tag
# sequence (e.g. the flag of Scotland) and zero-width-joined parts.
_PICTOGRAPH = (
    "[\u00a9\u00ae\u203c\u2049\u2122\u2139\u2190-\u21ff\u2300-\u23ff\u24c2"
    "\u25a0-\u27bf\u2900-\u297f\u2b00-\u2bff\u3030\u303d\u3297\u3299"
    "\U0001f000-\U0001f1e5\U0001f200-\U0001f3fa\U0001f400-\U0001faff]"
    "[\ufe0f\U0001f3fb-\U0001f3ff]?"
)
_EMOJI = (
    "(?:[\U0001f1e6-\U0001f1ff]{2}"
    "|[0-9#*]\ufe0f?\u20e3"
    f"|{_PICTOGRAPH}(?:[\U000e0020-\U000e007e]{{1,6}}\U000e007f)?(?:\u200d{_PICTOGRAPH}){{0,3}})"
)
_EMOJI_CAPTION = re.compile(rf"({_EMOJI})(?:\s*{_EMOJI})*")

HELP_TEXT = (
    "Send me a video, GIF or video note up to <b>5 seconds</b> long and I'll "
    "turn it into a Telegram video sticker.\n\n"
    "• Add an emoji as the video's caption to attach it to the sticker "
    f"(otherwise I use {DEFAULT_EMOJI}).\n"
    "• After converting, pick one of your packs or create a new one.\n"
    "• Telegram stickers can only be 3 seconds long, so longer videos are "
    "sped up to fit. Use /mode to trim them instead.\n\n"
    "<b>Commands</b>\n"
    "/packs – list your sticker packs\n"
    "/newpack – how to start a new pack\n"
    "/delpack – delete one of your packs\n"
    "/remove – reply with this to a sticker to remove it from your pack\n"
    "/mode – choose speed-up or trim for videos over 3 seconds\n"
    "/cancel – cancel the current step"
)


def storage(context: ContextTypes.DEFAULT_TYPE) -> Storage:
    return context.application.bot_data["storage"]


def pick_emoji(caption: str | None) -> str:
    """Use the caption's first emoji, if the caption is nothing but emoji."""
    match = _EMOJI_CAPTION.fullmatch((caption or "").strip())
    return match.group(1) if match else DEFAULT_EMOJI


def new_pack_name(user_id: int, bot_username: str) -> str:
    # Telegram: letters, digits, underscores; starts with a letter; must end
    # in _by_<bot username>; 64 characters at most.
    return f"v{user_id}x{secrets.token_hex(3)}_by_{bot_username}"


def choose_pack_keyboard(packs: list[Pack], emoji: str) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(f"➕ {pack.title}"[:60], callback_data=f"add:{pack.id}:{emoji}")]
        for pack in packs
    ]
    rows.append([InlineKeyboardButton("🆕 New pack", callback_data=f"new:{emoji}")])
    return InlineKeyboardMarkup(rows)


def friendly_error(exc: TelegramError) -> str:
    text = str(exc)
    lowered = text.lower()
    if "stickers_too_much" in lowered or "too much" in lowered:
        return "That pack is full. Create a new pack for this sticker."
    if "stickerset_invalid" in lowered:
        return "Telegram can't find that pack any more. It may have been deleted."
    if "emoji" in lowered:
        return "Telegram didn't accept that emoji. Send the video again with a single emoji as caption."
    if "peer_id_invalid" in lowered or "user not found" in lowered:
        return "Telegram wouldn't let me create a pack for you. Send /start and try again."
    return f"Telegram refused: {text}"


def outcome_unknown(exc: TelegramError) -> bool:
    """True if the request may have worked although no answer came back."""
    # BadRequest is a NetworkError to python-telegram-bot, but it is an answer.
    return isinstance(exc, NetworkError) and not isinstance(exc, BadRequest)


async def best_effort(call: Awaitable[object]) -> None:
    """Await a cosmetic Telegram call whose failure shouldn't stop the handler."""
    try:
        await call
    except TelegramError as exc:
        log.info("ignored: %s", exc)


# --- commands ---------------------------------------------------------------


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    had_step = context.user_data.pop("awaiting_title", None)
    await update.effective_message.reply_text(
        "Cancelled." if had_step else "Nothing to cancel."
    )


async def packs_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    packs = storage(context).list_packs(update.effective_user.id)
    if not packs:
        await update.effective_message.reply_text(
            "You have no packs yet. Send me a video to make your first sticker."
        )
        return
    lines = [
        f'• <a href="{pack.link}">{html.escape(pack.title)}</a>' for pack in packs
    ]
    await update.effective_message.reply_text(
        "<b>Your sticker packs</b>\n" + "\n".join(lines),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def newpack_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "A pack needs at least one sticker. Send me a video, then tap "
        "“🆕 New pack” under the sticker I send back."
    )


async def mode_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    current = storage(context).get_fit(update.effective_user.id, FIT_SPEEDUP)

    def label(mode: str, text: str) -> str:
        return ("✅ " if mode == current else "") + text

    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(label(FIT_SPEEDUP, "Speed up to fit"), callback_data=f"mode:{FIT_SPEEDUP}")],
            [InlineKeyboardButton(label(FIT_TRIM, "Trim to first 3 seconds"), callback_data=f"mode:{FIT_TRIM}")],
        ]
    )
    await update.effective_message.reply_text(
        "Stickers can be at most 3 seconds long. What should I do with videos "
        "between 3 and 5 seconds?",
        reply_markup=keyboard,
    )


async def delpack_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    packs = storage(context).list_packs(update.effective_user.id)
    if not packs:
        await update.effective_message.reply_text("You have no packs to delete.")
        return
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton(f"🗑 {p.title}"[:60], callback_data=f"del:{p.id}")] for p in packs]
    )
    await update.effective_message.reply_text(
        "Which pack do you want to delete?", reply_markup=keyboard
    )


async def remove_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    target = message.reply_to_message
    if not target or not target.sticker:
        await message.reply_text(
            "Send a sticker from one of your packs, then reply to it with /remove."
        )
        return
    set_name = target.sticker.set_name
    pack = set_name and storage(context).find_pack_by_name(update.effective_user.id, set_name)
    if not pack:
        await message.reply_text("That sticker isn't in one of the packs you made with me.")
        return
    try:
        await context.bot.delete_sticker_from_set(target.sticker.file_id)
    except TelegramError as exc:
        await message.reply_text(friendly_error(exc))
        return
    await message.reply_text(
        f"Removed from “{pack.title}”. Telegram apps can take a while to show the change."
    )


# --- video in, sticker out ----------------------------------------------------


def _find_video(message: Message):
    """Return (file object, duration or None) for any video-like attachment."""
    if message.video:
        return message.video, message.video.duration
    if message.animation:
        return message.animation, message.animation.duration
    if message.video_note:
        return message.video_note, message.video_note.duration
    doc = message.document
    if doc and (doc.mime_type or "").startswith(("video/", "image/gif")):
        return doc, None
    return None, None


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    user = update.effective_user
    media, duration = _find_video(message)
    if media is None:
        return

    if duration is not None and duration > MAX_INPUT_SECONDS:
        await message.reply_text(
            f"That video is {duration}s long. Please send one that is "
            f"{MAX_INPUT_SECONDS:g} seconds or shorter."
        )
        return
    if (media.file_size or 0) > MAX_DOWNLOAD_BYTES:
        await message.reply_text("That file is too big for me to download (20 MB max).")
        return

    context.user_data.pop("awaiting_title", None)
    emoji = pick_emoji(message.caption)
    fit = storage(context).get_fit(user.id, FIT_SPEEDUP)
    await message.reply_chat_action(ChatAction.CHOOSE_STICKER)

    # This handler doesn't block other updates (see build_application). Each
    # user's videos still go one by one, so one user can't take every slot.
    user_turn = context.user_data.setdefault("conversion_lock", asyncio.Lock())
    async with user_turn:
        await _convert_and_reply(message, context, user.id, media, emoji, fit)


async def _convert_and_reply(
    message: Message, context: ContextTypes.DEFAULT_TYPE, user_id: int, media, emoji: str, fit: str
) -> None:
    with tempfile.TemporaryDirectory(prefix="sticker-") as tmp:
        src, dst = Path(tmp) / "input", Path(tmp) / "sticker.webm"
        try:
            tg_file = await media.get_file()
            await tg_file.download_to_drive(src)
            async with context.application.bot_data["conversion_slots"]:
                result = await asyncio.to_thread(convert_to_sticker, src, dst, fit)
        except ConversionError as exc:
            await message.reply_text(str(exc))
            return
        except TelegramError as exc:
            log.warning("download failed: %s", exc)
            await message.reply_text("I couldn't download that video. Please try again.")
            return

        packs = storage(context).list_packs(user_id)
        await message.reply_sticker(
            # Telegram goes by the file name: without .webm it stores the video
            # as a broken image that can't be added to a pack.
            InputFile(dst.read_bytes(), filename="sticker.webm"),
            emoji=emoji,
            reply_markup=choose_pack_keyboard(packs, emoji),
        )

    if result.speed_factor > 1:
        await message.reply_text(
            f"Sped up {result.speed_factor:.2f}× to fit Telegram's 3-second limit. "
            "Use /mode if you'd rather trim."
        )
    elif result.trimmed:
        await message.reply_text(
            "Trimmed to the first 3 seconds (Telegram's limit). Use /mode to speed up instead."
        )


async def handle_unsupported(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # An album arrives as one message per item; answer it once.
    album = update.effective_message.media_group_id
    if album and context.user_data.get("unsupported_album") == album:
        return
    context.user_data["unsupported_album"] = album
    await update.effective_message.reply_text(
        "I can only make stickers from videos, GIFs and video notes up to "
        f"{MAX_INPUT_SECONDS:g} seconds long. /help"
    )


# --- buttons ------------------------------------------------------------------


def _input_sticker(file_id: str, emoji: str) -> InputSticker:
    return InputSticker(sticker=file_id, emoji_list=[emoji], format=StickerFormat.VIDEO)


async def on_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    _, pack_id, emoji = query.data.split(":", 2)
    user = query.from_user
    sticker = query.message.sticker if query.message else None
    pack = storage(context).get_pack(user.id, int(pack_id))
    if not sticker or not pack:
        await query.answer("That pack or sticker is no longer available.", show_alert=True)
        return
    # A second tap can arrive before the buttons are gone.
    added = context.user_data.setdefault("added", deque(maxlen=100))
    if (query.message.message_id, pack.id) in added:
        await best_effort(query.answer("Already added."))
        return
    try:
        await context.bot.add_sticker_to_set(
            user.id, pack.name, _input_sticker(sticker.file_id, emoji)
        )
    except TelegramError as exc:
        await best_effort(query.answer())
        if outcome_unknown(exc):
            await query.message.reply_text(
                "Telegram didn't answer in time, so the sticker may or may not be in "
                f'<a href="{pack.link}">{html.escape(pack.title)}</a>. '
                "Check the pack before you try again.",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        else:
            await query.message.reply_text(friendly_error(exc))
        return
    added.append((query.message.message_id, pack.id))
    await best_effort(query.answer("Added!"))
    await best_effort(query.edit_message_reply_markup(None))
    await query.message.reply_text(
        f'Added to <a href="{pack.link}">{html.escape(pack.title)}</a>.',
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def on_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    emoji = query.data.split(":", 1)[1]
    sticker = query.message.sticker if query.message else None
    if not sticker:
        await query.answer("That sticker is no longer available.", show_alert=True)
        return
    if len(storage(context).list_packs(query.from_user.id)) >= MAX_PACKS_PER_USER:
        await query.answer(
            f"You already have {MAX_PACKS_PER_USER} packs. Delete one with /delpack first.",
            show_alert=True,
        )
        return
    context.user_data["awaiting_title"] = {
        "file_id": sticker.file_id,
        "emoji": emoji,
        "chat_id": query.message.chat_id,
        "message_id": query.message.message_id,
    }
    await query.answer()
    await query.message.reply_text(
        "What should the new pack be called? Send me its title (or /cancel)."
    )


async def _find_created_pack(
    context: ContextTypes.DEFAULT_TYPE, name: str, exc: TelegramError
) -> StickerSet | None:
    """After a failed create, return the pack if Telegram made it after all."""
    # Names are random, so an occupied one was taken by our own earlier attempt.
    if not outcome_unknown(exc) and "occupied" not in str(exc).lower():
        return None
    try:
        return await context.bot.get_sticker_set(name)
    except TelegramError:
        return None


async def handle_title(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    pending = context.user_data.get("awaiting_title")
    if not pending:
        await message.reply_text("Send me a video up to 5 seconds long to make a sticker. /help")
        return
    title = " ".join(message.text.split())
    if not title or len(title) > MAX_TITLE_LENGTH:
        await message.reply_text(f"Titles need 1–{MAX_TITLE_LENGTH} characters. Try another.")
        return

    user = update.effective_user
    # Keep the name across attempts, so a retry can't create a second pack.
    name = pending.setdefault("name", new_pack_name(user.id, context.bot.username))
    try:
        await context.bot.create_new_sticker_set(
            user.id, name, title, [_input_sticker(pending["file_id"], pending["emoji"])]
        )
    except TelegramError as exc:
        created = await _find_created_pack(context, name, exc)
        if created is None:
            await message.reply_text(
                "Telegram didn't answer in time. Send the title again to retry."
                if outcome_unknown(exc)
                else friendly_error(exc)
            )
            return
        title = created.title
    context.user_data.pop("awaiting_title", None)
    pack = storage(context).add_pack(user.id, name, title)
    try:
        await context.bot.edit_message_reply_markup(
            chat_id=pending["chat_id"], message_id=pending["message_id"], reply_markup=None
        )
    except TelegramError:
        pass
    await message.reply_text(
        f'Created <a href="{pack.link}">{html.escape(pack.title)}</a>. '
        "Open the link to add it to your Telegram, and send more videos to grow it.",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )


async def on_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    mode = query.data.split(":", 1)[1]
    if mode not in FIT_MODES:
        await query.answer()
        return
    storage(context).set_fit(query.from_user.id, mode)
    await query.answer("Saved")
    await query.edit_message_text(
        "Videos over 3 seconds will be "
        + ("sped up to fit." if mode == FIT_SPEEDUP else "trimmed to the first 3 seconds.")
    )


async def on_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    action, pack_id = query.data.split(":", 1)
    pack = storage(context).get_pack(query.from_user.id, int(pack_id))
    if not pack:
        await query.answer("That pack is already gone.", show_alert=True)
        return
    await query.answer()

    if action == "del":
        keyboard = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("Yes, delete it", callback_data=f"delyes:{pack.id}"),
                InlineKeyboardButton("Keep it", callback_data="delno"),
            ]]
        )
        await query.edit_message_text(
            f"Delete “{pack.title}” for everyone who uses it? This can't be undone.",
            reply_markup=keyboard,
        )
        return

    try:
        await context.bot.delete_sticker_set(pack.name)
    except BadRequest as exc:
        # Already gone on Telegram's side: still drop our record of it.
        if "stickerset_invalid" not in str(exc).lower():
            await query.edit_message_text(friendly_error(exc))
            return
    except TelegramError as exc:
        await query.edit_message_text(friendly_error(exc))
        return
    storage(context).remove_pack(query.from_user.id, pack.id)
    await query.edit_message_text(f"Deleted “{pack.title}”.")


async def on_delete_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.callback_query.answer()
    await update.callback_query.edit_message_text("Okay, nothing was deleted.")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("unhandled error", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("Something went wrong. Please try again.")
        except TelegramError:
            pass


# --- wiring -------------------------------------------------------------------


async def _post_init(app: Application) -> None:
    await app.bot.set_my_commands(
        [
            BotCommand("packs", "List your sticker packs"),
            BotCommand("newpack", "Start a new pack"),
            BotCommand("delpack", "Delete a pack"),
            BotCommand("remove", "Reply to a sticker to remove it"),
            BotCommand("mode", "Speed up or trim long videos"),
            BotCommand("help", "How this bot works"),
            BotCommand("cancel", "Cancel the current step"),
        ]
    )


def build_application(token: str, store: Storage) -> Application:
    app = ApplicationBuilder().token(token).post_init(_post_init).build()
    app.bot_data["storage"] = store
    app.bot_data["conversion_slots"] = asyncio.Semaphore(MAX_CONVERSIONS)

    private = filters.ChatType.PRIVATE
    video_like = (
        filters.VIDEO
        | filters.ANIMATION
        | filters.VIDEO_NOTE
        | filters.Document.VIDEO
        | filters.Document.GIF
    )
    app.add_handler(CommandHandler(["start", "help"], start, filters=private))
    app.add_handler(CommandHandler("cancel", cancel, filters=private))
    app.add_handler(CommandHandler("packs", packs_command, filters=private))
    app.add_handler(CommandHandler("newpack", newpack_command, filters=private))
    app.add_handler(CommandHandler("delpack", delpack_command, filters=private))
    app.add_handler(CommandHandler("remove", remove_command, filters=private))
    app.add_handler(CommandHandler("mode", mode_command, filters=private))
    app.add_handler(MessageHandler(private & video_like, handle_video, block=False))
    # Not stickers: people send those to reply to them with /remove.
    app.add_handler(
        MessageHandler(
            private
            & filters.UpdateType.MESSAGE  # not again when a caption is edited
            & (filters.PHOTO | filters.Document.ALL | filters.AUDIO | filters.VOICE),
            handle_unsupported,
        )
    )
    app.add_handler(MessageHandler(private & filters.TEXT & ~filters.COMMAND, handle_title))
    app.add_handler(CallbackQueryHandler(on_add, pattern=r"^add:\d+:"))
    app.add_handler(CallbackQueryHandler(on_new, pattern=r"^new:"))
    app.add_handler(CallbackQueryHandler(on_mode, pattern=r"^mode:"))
    app.add_handler(CallbackQueryHandler(on_delete, pattern=r"^(del|delyes):\d+$"))
    app.add_handler(CallbackQueryHandler(on_delete_cancel, pattern=r"^delno$"))
    app.add_error_handler(on_error)
    return app


def main() -> None:
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("Set BOT_TOKEN to the token you got from @BotFather.")
    data_dir = Path(os.environ.get("DATA_DIR", "data"))
    store = Storage(data_dir / "stickerbot.sqlite3")
    build_application(token, store).run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
