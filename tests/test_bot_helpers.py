import asyncio
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update

from stickerbot.bot import (
    DEFAULT_EMOJI,
    build_application,
    handle_unsupported,
    handle_video,
    new_pack_name,
    pick_emoji,
)
from stickerbot.convert import StickerResult
from stickerbot.storage import Storage


def test_pick_emoji():
    assert pick_emoji("🔥") == "🔥"
    assert pick_emoji(" 👍🏽 ") == "👍🏽"
    assert pick_emoji(None) == DEFAULT_EMOJI
    assert pick_emoji("my cat lol") == DEFAULT_EMOJI
    assert pick_emoji("🔥 fire") == DEFAULT_EMOJI


@pytest.mark.parametrize("text", ["привет", "မင်္ဂလာပါ", "ကြောင်", "猫", "สวัสดี", "123", "!", "🔥ကြောင်"])
def test_pick_emoji_ignores_words_in_any_script(text):
    assert pick_emoji(text) == DEFAULT_EMOJI


@pytest.mark.parametrize("emoji", ["❤️", "🇲🇲", "1️⃣", "👨‍👩‍👧‍👦", "👩🏽‍❤️‍💋‍👩🏽", "🏴󠁧󠁢󠁳󠁣󠁴󠁿", "🏳️‍🌈", "☺️", "🫠"])
def test_pick_emoji_accepts_multi_codepoint_emoji(emoji):
    assert pick_emoji(emoji) == emoji
    assert pick_emoji(f"{emoji}{emoji} 🔥") == emoji
    assert len(f"add:{2**40}:{emoji}".encode()) <= 64  # callback data limit


@pytest.mark.parametrize(
    ("content", "handler"),
    [
        ({"photo": [{"file_id": "p", "file_unique_id": "p", "width": 1, "height": 1}]}, "handle_unsupported"),
        ({"document": {"file_id": "d", "file_unique_id": "d", "mime_type": "application/pdf"}}, "handle_unsupported"),
        ({"document": {"file_id": "d", "file_unique_id": "d", "mime_type": "video/mp4"}}, "handle_video"),
        ({"text": "My pack"}, "handle_title"),
        (
            {"sticker": {"file_id": "s", "file_unique_id": "s", "type": "regular", "width": 512,
                         "height": 512, "is_animated": False, "is_video": True}},
            None,
        ),
    ],
)
def test_message_routing(content, handler):
    app = build_application("123456:TEST-TOKEN", Storage(":memory:"))
    chat = {"id": 1, "type": "private", "first_name": "T"}
    user = {"id": 1, "is_bot": False, "first_name": "T"}
    update = Update.de_json(
        {"update_id": 1, "message": {"message_id": 1, "date": 1, "chat": chat, "from": user, **content}},
        app.bot,
    )
    matched = [h.callback.__name__ for h in app.handlers[0] if h.check_update(update)]
    assert (matched[0] if matched else None) == handler


def test_pack_name_is_valid_for_telegram():
    name = new_pack_name(1234567890123, "a" * 32)  # longest possible inputs
    assert len(name) <= 64
    assert re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*_by_a{32}", name)
    assert "__" not in name


def test_callback_data_fits_telegram_limit():
    assert len(f"add:{2**40}:👨‍👩‍👧‍👦".encode()) <= 64


def test_storage_roundtrip():
    store = Storage(":memory:")
    a = store.add_pack(1, "one_by_bot", "One")
    b = store.add_pack(1, "two_by_bot", "Two")
    store.add_pack(2, "other_by_bot", "Other")
    assert [p.title for p in store.list_packs(1)] == ["One", "Two"]
    assert store.get_pack(1, a.id) == a
    assert store.get_pack(2, a.id) is None  # other users can't touch it
    assert store.find_pack_by_name(1, "two_by_bot") == b
    assert not store.remove_pack(2, a.id)
    assert store.remove_pack(1, a.id)
    assert [p.title for p in store.list_packs(1)] == ["Two"]

    assert store.get_fit(1, "speedup") == "speedup"
    store.set_fit(1, "trim")
    store.set_fit(1, "trim")
    assert store.get_fit(1, "speedup") == "trim"


def test_application_builds():
    app = build_application("123456:TEST-TOKEN", Storage(":memory:"))
    assert sum(len(group) for group in app.handlers.values()) >= 14


def test_unsupported_album_gets_one_reply():
    reply = AsyncMock()
    context = SimpleNamespace(user_data={})
    for album in ["a", "a", "a", "b", None, None]:
        message = SimpleNamespace(media_group_id=album, reply_text=reply)
        asyncio.run(handle_unsupported(SimpleNamespace(effective_message=message), context))
    assert reply.await_count == 4  # one per album, one per single photo


def test_editing_a_photo_caption_is_ignored():
    app = build_application("123456:TEST-TOKEN", Storage(":memory:"))
    message = {
        "message_id": 1, "date": 1, "edit_date": 2, "caption": "new",
        "chat": {"id": 1, "type": "private", "first_name": "T"},
        "from": {"id": 1, "is_bot": False, "first_name": "T"},
        "photo": [{"file_id": "p", "file_unique_id": "p", "width": 1, "height": 1}],
    }
    update = Update.de_json({"update_id": 1, "edited_message": message}, app.bot)
    assert not any(h.check_update(update) for h in app.handlers[0])


def test_sticker_is_uploaded_as_webm(monkeypatch):
    def fake_convert(src, dst, fit):
        dst.write_bytes(b"webm")
        return StickerResult(dst, 4, 2.0, 512, 288, 1.0, False)

    monkeypatch.setattr("stickerbot.bot.convert_to_sticker", fake_convert)
    tg_file = SimpleNamespace(download_to_drive=AsyncMock())
    video = SimpleNamespace(duration=2, file_size=10, get_file=AsyncMock(return_value=tg_file))
    message = SimpleNamespace(
        video=video, caption=None, reply_text=AsyncMock(),
        reply_chat_action=AsyncMock(), reply_sticker=AsyncMock(),
    )
    context = SimpleNamespace(
        user_data={},
        application=SimpleNamespace(bot_data={"storage": Storage(":memory:"), "conversion_slots": asyncio.Semaphore(1)}),
    )
    update = SimpleNamespace(effective_message=message, effective_user=SimpleNamespace(id=1))
    asyncio.run(handle_video(update, context))

    upload = message.reply_sticker.await_args.args[0]
    assert (upload.filename, upload.mimetype) == ("sticker.webm", "video/webm")
