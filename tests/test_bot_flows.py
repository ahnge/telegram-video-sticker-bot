"""Drive the real handlers through the application, with Telegram's API faked."""
import asyncio
import json
import threading

import pytest
from telegram import Update
from telegram.error import TimedOut
from telegram.ext import ApplicationBuilder
from telegram.request import BaseRequest

from stickerbot.bot import build_application
from stickerbot.convert import StickerResult
from stickerbot.storage import Storage

STICKER = {
    "file_id": "STK", "file_unique_id": "s", "type": "regular", "width": 512, "height": 288,
    "is_animated": False, "is_video": True,
}


class FakeTelegram(BaseRequest):
    """Records calls. ``fail`` maps a method to an error text or an exception."""

    def __init__(self):
        self.calls, self.fail, self.titles = [], {}, {}

    read_timeout = 5

    async def initialize(self): ...

    async def shutdown(self): ...

    async def do_request(self, url, method, request_data=None, **kwargs):
        if "/file/" in url:
            return 200, b"video"
        name = url.rsplit("/", 1)[1]
        params = request_data.parameters if request_data else {}
        self.calls.append((name, params))
        failure = self.fail.get(name)
        if name == "createNewStickerSet" and not isinstance(failure, str):
            if params["name"] in self.titles:
                failure = "Bad Request: sticker set name is already occupied"
            else:
                self.titles[params["name"]] = params["title"]
        if isinstance(failure, Exception):
            raise failure
        if failure:
            body = {"ok": False, "error_code": 400, "description": failure}
            return 400, json.dumps(body).encode()
        message = {"message_id": 1000, "date": 1, "chat": {"id": 1, "type": "private"}}
        result = {
            "getMe": {"id": 9, "is_bot": True, "first_name": "b", "username": "test_bot"},
            "getFile": {"file_id": "f", "file_unique_id": "f", "file_path": "v.mp4"},
            "sendMessage": {**message, "text": "x"},
            "editMessageReplyMarkup": message,
            "sendSticker": {**message, "sticker": STICKER},
        }.get(name, True)
        if name == "getStickerSet":
            if params["name"] not in self.titles:
                body = {"ok": False, "error_code": 400, "description": "Bad Request: STICKERSET_INVALID"}
                return 400, json.dumps(body).encode()
            result = {
                "name": params["name"], "title": self.titles[params["name"]],
                "sticker_type": "regular", "stickers": [],
            }
        return 200, json.dumps({"ok": True, "result": result}).encode()

    def count(self, name):
        return sum(call == name for call, _ in self.calls)

    def texts(self):
        return [params["text"] for call, params in self.calls if call == "sendMessage"]


@pytest.fixture
def telegram(monkeypatch):
    fake = FakeTelegram()

    class Builder(ApplicationBuilder):
        def __init__(self):
            super().__init__()
            self.request(fake).get_updates_request(FakeTelegram())

    monkeypatch.setattr("stickerbot.bot.ApplicationBuilder", Builder)
    return fake


async def send(app, user_id=1, message_id=1, **content):
    user = {"id": user_id, "is_bot": False, "first_name": "T"}
    message = {"message_id": message_id, "date": 1, "chat": {"id": user_id, "type": "private"}}
    if "data" in content:
        update = {"callback_query": {
            "id": "q", "from": user, "chat_instance": "c", "data": content["data"],
            "message": {**message, "sticker": STICKER},
        }}
    else:
        update = {"message": {**message, "from": user, **content}}
    await app.process_update(Update.de_json({"update_id": 1, **update}, app.bot))


def video(n=1):
    return {"video": {"file_id": f"v{n}", "file_unique_id": f"v{n}", "width": 1, "height": 1, "duration": 2}}


def run(store, scenario):
    async def main():
        app = build_application("1:T", store)
        await app.initialize()
        await scenario(app)
        await app.shutdown()

    asyncio.run(main())


@pytest.mark.parametrize("broken", ["answerCallbackQuery", "editMessageReplyMarkup"])
def test_add_succeeds_and_is_not_repeated_when_buttons_cannot_be_updated(telegram, broken):
    store = Storage(":memory:")
    pack = store.add_pack(1, "p_by_test_bot", "Cats")
    telegram.fail[broken] = "Bad Request: query is too old"

    async def scenario(app):
        await send(app, data=f"add:{pack.id}:🔥")
        await send(app, data=f"add:{pack.id}:🔥")
        assert telegram.count("addStickerToSet") == 1
        assert len(telegram.texts()) == 1 and telegram.texts()[0].startswith("Added to")
        await send(app, message_id=2, data=f"add:{pack.id}:🔥")  # another sticker
        assert telegram.count("addStickerToSet") == 2

    run(store, scenario)


def test_add_can_be_retried_after_a_refusal(telegram):
    store = Storage(":memory:")
    pack = store.add_pack(1, "p_by_test_bot", "Cats")

    async def scenario(app):
        telegram.fail["addStickerToSet"] = "Bad Request: STICKERS_TOO_MUCH"
        await send(app, data=f"add:{pack.id}:🔥")
        assert "full" in telegram.texts()[-1]
        telegram.fail["addStickerToSet"] = TimedOut()
        await send(app, data=f"add:{pack.id}:🔥")
        assert "Check the pack" in telegram.texts()[-1]
        telegram.fail.clear()
        await send(app, data=f"add:{pack.id}:🔥")
        assert telegram.texts()[-1].startswith("Added to")

    run(store, scenario)


def test_pack_is_saved_when_creating_it_times_out(telegram):
    store = Storage(":memory:")
    telegram.fail["createNewStickerSet"] = TimedOut()  # but Telegram made it

    async def scenario(app):
        await send(app, data="new:🔥")
        await send(app, text="Cats")
        assert telegram.texts()[-1].startswith("Created")

    run(store, scenario)
    assert [(p.name, p.title) for p in store.list_packs(1)] == list(telegram.titles.items())


def test_retry_after_timeout_finds_the_first_pack(telegram):
    store = Storage(":memory:")
    telegram.fail = {"createNewStickerSet": TimedOut(), "getStickerSet": TimedOut()}

    async def scenario(app):
        await send(app, data="new:🔥")
        await send(app, text="Cats")
        assert "Send the title again" in telegram.texts()[-1]
        assert store.list_packs(1) == []
        telegram.fail.clear()
        await send(app, text="Dogs")

    run(store, scenario)
    assert len(telegram.titles) == 1
    assert [p.title for p in store.list_packs(1)] == ["Cats"]  # its real title


def test_refused_pack_is_not_saved(telegram):
    store = Storage(":memory:")
    telegram.fail["createNewStickerSet"] = "Bad Request: invalid sticker emojis"

    async def scenario(app):
        await send(app, data="new:🔥")
        await send(app, text="Cats")
        assert "emoji" in telegram.texts()[-1]

    run(store, scenario)
    assert store.list_packs(1) == []
    assert telegram.count("getStickerSet") == 0


def test_others_are_served_while_videos_convert(telegram, monkeypatch):
    release, lock = threading.Event(), threading.Lock()
    running, peak = 0, 0

    def slow_convert(src, dst, fit):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        assert release.wait(10)
        with lock:
            running -= 1
        dst.write_bytes(b"webm")
        return StickerResult(dst, 4, 2.0, 512, 288, 1.0, False)

    async def until(condition):
        for _ in range(500):
            if condition():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("timed out")

    monkeypatch.setattr("stickerbot.bot.convert_to_sticker", slow_convert)

    async def scenario(app):
        try:
            await send(app, user_id=1, **video(1))
            await send(app, user_id=1, **video(2))
            await until(lambda: running == 1)
            await asyncio.sleep(0.1)
            assert running == 1  # one user's videos take turns
            await send(app, user_id=2, **video(3))
            await send(app, user_id=3, **video(4))
            await until(lambda: running == 2)
            await send(app, user_id=4, text="hello")
            assert telegram.texts()[-1].startswith("Send me a video")
            assert telegram.count("sendSticker") == 0
        finally:
            release.set()
        await until(lambda: telegram.count("sendSticker") == 4)
        assert peak == 2

    run(Storage(":memory:"), scenario)
