from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.methods import GetChat
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from bot.main import build_dispatcher
from bot.service_scope import CHANNEL_ID, GROUP_ID, OutsideServiceChat, permits_chat
from bot.services.scheduler import GiveawayScheduler


async def test_production_dispatcher_accepts_only_home_chats_and_private_messages(sessionmaker):
    now = datetime.now(UTC)
    user = User(id=411, is_bot=False, first_name="测试")
    async with Bot("777000:fake-token") as bot:
        dp = build_dispatcher(bot)
        dp["scheduler"] = GiveawayScheduler(bot)
        calls = bot.session.make_request = AsyncMock()
        for index, (cid, kind) in enumerate([(-11, "supergroup"), (-12, "channel"),
                                             (GROUP_ID, "supergroup"), (CHANNEL_ID, "channel"),
                                             (user.id, "private")], 1):
            chat = Chat(id=cid, type=kind)
            msg = Message(message_id=index, chat=chat, date=now, text="/points", from_user=user)
            calls.return_value = msg
            update = Update(update_id=index, **{"channel_post" if kind == "channel" else "message": msg})
            assert permits_chat(chat) == (cid in {GROUP_ID, CHANNEL_ID, user.id})
            await dp.feed_update(bot, update)
            if cid in {GROUP_ID, user.id}:
                assert any("积分" in str(call.args[1]) for call in calls.await_args_list)
            elif cid in {-11, -12}:
                calls.assert_not_awaited()
                query = CallbackQuery(id="q", from_user=user, chat_instance="g", data="baodi2:1", message=msg)
                await dp.feed_update(bot, Update(update_id=index + 10, callback_query=query))
                calls.assert_not_awaited()
            calls.reset_mock()


async def test_outbound_guard_covers_aliases_stored_destinations_and_private_delivery():
    async with Bot("777000:fake-token") as bot:
        build_dispatcher(bot)

        async def transport(_bot, method, **kwargs):
            if isinstance(method, GetChat):
                cid = CHANNEL_ID if method.chat_id == "@home" else -17
                return SimpleNamespace(id=cid, type="channel")
            return True

        calls = bot.session.make_request = AsyncMock(side_effect=transport)
        with pytest.raises(OutsideServiceChat):
            await bot.send_message(-17, "公告")
        calls.assert_not_awaited()
        with pytest.raises(OutsideServiceChat):
            await bot.send_message("@other", "公告")
        assert isinstance(calls.await_args.args[1], GetChat)
        await bot.send_message("@home", "公告")
        assert calls.await_args.args[1].chat_id == CHANNEL_ID
        await bot.send_message(GROUP_ID, "群公告")
        await bot.send_message(411, "领奖")
        assert calls.await_args.args[1].chat_id == 411
