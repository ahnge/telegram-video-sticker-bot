import re

from stickerbot.bot import DEFAULT_EMOJI, build_application, new_pack_name, pick_emoji
from stickerbot.storage import Storage


def test_pick_emoji():
    assert pick_emoji("🔥") == "🔥"
    assert pick_emoji(" 👍🏽 ") == "👍🏽"
    assert pick_emoji(None) == DEFAULT_EMOJI
    assert pick_emoji("my cat lol") == DEFAULT_EMOJI
    assert pick_emoji("🔥 fire") == DEFAULT_EMOJI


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
