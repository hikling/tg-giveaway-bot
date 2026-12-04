from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile

from bot.services.game_media import send_game_post


@pytest.mark.parametrize("kind", ["red_packet", "passphrase", "robbery", "tip"])
async def test_upload_reuse_and_refresh_game_image(kind):
    photo = SimpleNamespace(photo=[SimpleNamespace(file_id="server-photo")])
    expired = TelegramBadRequest("sendPhoto", "wrong file identifier")
    bot = SimpleNamespace(id=80001, send_photo=AsyncMock(side_effect=[photo, expired, photo]))
    for _ in range(2):
        sent, is_photo = await send_game_post(bot, -100, kind, "积分", message_thread_id=77)
        assert sent is photo and is_photo
    first, reused, refreshed = bot.send_photo.await_args_list
    assert reused.kwargs["photo"] == "server-photo"
    for upload in (first, refreshed):
        asset = upload.kwargs["photo"]
        assert isinstance(asset, FSInputFile)
        data = asset.path.read_bytes()
        assert data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")
        assert len(data) <= 10 * 1024
        assert upload.kwargs["message_thread_id"] == 77


async def test_group_forbids_photos_preserves_text_and_keyboard():
    bot = SimpleNamespace(id=80002, send_photo=AsyncMock(side_effect=TelegramBadRequest(
        "sendPhoto", "CHAT_SEND_PHOTOS_FORBIDDEN",
    )), send_message=AsyncMock())
    opts = {"reply_markup": object(), "message_thread_id": 42}
    sent, is_photo = await send_game_post(bot, -100, "red_packet", "领取", **opts)
    assert sent is bot.send_message.return_value and not is_photo
    bot.send_message.assert_awaited_once_with(chat_id=-100, text="领取", **opts)
