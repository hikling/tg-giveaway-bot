import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendPhoto
from aiogram.types import Chat, FSInputFile, Message, Update, User
from sqlalchemy import select

from bot.db.models import CardTable
from bot.handlers import build_router
from bot.handlers.points import GAME, GAME_PREFIX
from bot.services import cards
from bot.services.scheduler import GiveawayScheduler
from bot.utils.esc import telegram_text_length
from tests.test_points import game_setup


def photo_bot(uid):
    post = SimpleNamespace(message_id=100, photo=[SimpleNamespace(file_id="photo-id")])
    return SimpleNamespace(
        id=uid,
        send_photo=AsyncMock(return_value=post),
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=101)),
        edit_message_caption=AsyncMock(),
        edit_message_text=AsyncMock(),
    )


async def test_photo_opener_and_result_share_one_post(sessionmaker):
    await game_setup(8)
    tid = await cards.open_table(-1, 1, "牛牛", 2, 1, "<小林>🌷")
    bot = photo_bot(100)
    await cards.publish(bot, tid)
    bot.send_photo.assert_awaited_once()
    start = bot.send_photo.await_args
    assert start.args[0] == -1 and isinstance(start.args[1], FSInputFile)
    assert start.args[1].path.name == "niuniu.jpg"
    uploaded = b"".join([chunk async for chunk in start.args[1].read(bot)])
    assert uploaded.startswith(b"\xff\xd8") and uploaded.endswith(b"\xff\xd9")
    assert start.kwargs["caption"] == cards.opening_caption(tid, 2, "<小林>🌷", 1)
    assert "牛牛" in start.kwargs["caption"] and "&lt;小林&gt;" in start.kwargs["caption"]
    join = start.kwargs["reply_markup"].inline_keyboard[0][0]
    assert join.text == cards.JOIN_LABEL and join.callback_data == f"cards:{tid}"

    await cards.join_table(-1, tid, 2, "🌷" * 150)
    await cards.publish(bot, tid)
    update = bot.edit_message_caption.await_args.kwargs
    assert update["message_id"] == 100 and "<b>2/8</b>" in update["caption"]
    for uid in range(3, 9):
        await cards.join_table(-1, tid, uid, "🌷" * 150)
    await asyncio.gather(cards.publish(bot, tid), cards.publish(bot, tid))
    assert bot.edit_message_caption.await_count == 2
    final = bot.edit_message_caption.await_args.kwargs
    assert final["reply_markup"] is None and final["message_id"] == 100
    assert "到账 14.4" in final["caption"] and telegram_text_length(final["caption"]) <= 1024
    async with sessionmaker() as s:
        table = await s.get(CardTable, tid)
        assert table.announced and table.photo_post
    bot.send_message.assert_not_awaited()
    bot.edit_message_text.assert_not_awaited()

    second = await cards.open_table(-2, 2, "牛牛", 1, 1, "小林")
    await cards.publish(bot, second)
    assert bot.send_photo.await_args.args == (-2, "photo-id")
    # Restart refunds an unstarted table and edits its photo caption.
    await cards.tick(bot, restart=True)
    assert "散桌" in bot.edit_message_caption.await_args.kwargs["caption"]


async def test_group_without_photo_permission_still_opens_one_text_table(sessionmaker):
    await game_setup(2)
    tid = await cards.open_table(-1, 3, "牛牛", 1, 1, "甲")
    bot = photo_bot(300)
    bot.send_photo.side_effect = TelegramBadRequest("sendPhoto", "CHAT_SEND_PHOTOS_FORBIDDEN")
    await cards.publish(bot, tid)
    await cards.join_table(-1, tid, 2, "乙")
    await cards.publish(bot, tid)
    bot.send_photo.assert_awaited_once()
    bot.send_message.assert_awaited_once()
    bot.edit_message_caption.assert_not_awaited()
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 101
    async with sessionmaker() as s:
        assert not (await s.get(CardTable, tid)).photo_post


async def test_uneditable_opener_gets_one_separate_result(sessionmaker):
    await game_setup(2)
    tid = await cards.open_table(-1, 4, "牛牛", 1, 1, "甲")
    bot = photo_bot(401)
    await cards.publish(bot, tid)
    await cards.join_table(-1, tid, 2, "乙")
    async with sessionmaker.begin() as s:
        table = await s.get(CardTable, tid)
        table.closes_at = datetime.now(UTC) - timedelta(seconds=1)
    bot.edit_message_caption.side_effect = TelegramBadRequest(
        "editMessageCaption", "message can't be edited"
    )

    await cards.tick(bot)
    await cards.tick(bot)

    bot.edit_message_caption.assert_awaited_once()
    bot.send_message.assert_awaited_once()
    async with sessionmaker() as s:
        table = await s.get(CardTable, tid)
        assert table.announced and not table.photo_post and table.message_id == 101
        assert "到账 1.8" in table.result
        bot.send_message.assert_awaited_once_with(-1, table.result)


@pytest.mark.parametrize("text", ["斗牛 1", "斗牛2", "斗牛 2 分", "斗牛 1积分"])
def test_table_command_spellings(text):
    assert GAME_PREFIX.match(text) and GAME.fullmatch(text)
    assert not GAME.fullmatch(text + " 测试")
    assert not GAME_PREFIX.match("斗牛今天有人玩吗")


@pytest.mark.parametrize("text", ["牛牛 1", "花花 1", "扎金花 2", "炸金花 2", "/斗牛 1", "/炸金花 2"])
def test_only_niuniu_command_is_recognized(text):
    assert not GAME_PREFIX.match(text) and not GAME.fullmatch(text)


@pytest.mark.parametrize(("text", "stake"), [("斗牛 1", 10), ("斗牛 2", 20)])
async def test_chinese_game_commands_open_a_group_table(sessionmaker, text, stake):
    await game_setup(1)
    group = Chat(id=-1, type="group")
    incoming = Message(
        chat=group, message_id=7, date=datetime.now(UTC), text=text,
        from_user=User(id=1, is_bot=False, first_name="玩家"),
    )
    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = AsyncMock(
            return_value=Message(chat=group, message_id=42, date=datetime.now(UTC))
        )
        dispatcher = Dispatcher(scheduler=GiveawayScheduler(bot))
        dispatcher.include_router(build_router())
        before = datetime.now(UTC) + timedelta(seconds=15)
        await dispatcher.feed_update(bot, Update(update_id=1, message=incoming))
        after = datetime.now(UTC) + timedelta(seconds=15)

        bot.session.make_request.assert_awaited_once()
        assert isinstance(bot.session.make_request.await_args.args[1], SendPhoto)
        jobs = dispatcher["scheduler"]._scheduler.get_jobs()
        assert len(jobs) == 1
        assert jobs[0].kwargs == {"chat_id": group.id, "message_id": 7}
        assert before <= jobs[0].trigger.run_date <= after
    async with sessionmaker() as session:
        table = await session.scalar(select(CardTable))
        assert (table.kind, table.stake, table.message_id) == ("牛牛", stake, 42)


async def test_settled_card_result_is_scheduled_for_deletion_after_fifteen_seconds(sessionmaker):
    await game_setup(2)
    tid = await cards.open_table(-1, 10, "牛牛", 1, 1, "甲")
    bot = photo_bot(400)
    scheduler = GiveawayScheduler(bot)
    await cards.publish(bot, tid, scheduler=scheduler)
    assert scheduler._scheduler.get_jobs() == []

    await cards.join_table(-1, tid, 2, "乙")
    async with sessionmaker.begin() as s:
        table = await s.get(CardTable, tid)
        table.closes_at = datetime.now(UTC) - timedelta(seconds=1)
    before = datetime.now(UTC) + timedelta(seconds=15)
    await cards.tick(bot, scheduler=scheduler)
    after = datetime.now(UTC) + timedelta(seconds=15)
    jobs = scheduler._scheduler.get_jobs()
    assert len(jobs) == 1
    assert jobs[0].kwargs == {"chat_id": -1, "message_id": 100}
    assert before <= jobs[0].trigger.run_date <= after
