import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import UnpinChatMessage
from aiogram.types import Chat, InaccessibleMessage, Message, MessageOriginChannel, Update

from bot.db import base
from bot.db.models import GiveawayChannelPost, GiveawayPost
from bot.handlers import build_router
from bot.services.giveaway_pins import (
    pending_unpin_groups,
    record_channel_post,
    retry_discussion_unpins,
)

CHANNEL = Chat(id=-10010, type="channel")
GROUP = Chat(id=-10020, type="supergroup")
NOW = datetime.now(UTC)


def forwarded(group=GROUP, channel_message_id=11):
    return Message(
        chat=group, message_id=58, date=NOW, text="抽奖",
        is_automatic_forward=True,
        forward_origin=MessageOriginChannel(chat=CHANNEL, message_id=channel_message_id, date=NOW),
    )


def pinned(target):
    return Message(chat=target.chat, message_id=61, date=NOW, pinned_message=target)


def dispatcher():
    dp = Dispatcher()
    dp.include_router(build_router())
    return dp


async def add_group(sessionmaker, gid):
    async with sessionmaker.begin() as session:
        session.add(GiveawayPost(giveaway_id=gid, chat_id=GROUP.id, label="讨论群"))


@pytest.mark.parametrize("receipt_first", [False, True])
async def test_unpin_only_matching_automatic_copy_in_selected_group(
    new_giveaway, sessionmaker, receipt_first,
):
    gid = await new_giveaway()
    await add_group(sessionmaker, gid)
    copy = forwarded()
    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = AsyncMock(return_value=True)
        dp = dispatcher()
        if receipt_first:
            await record_channel_post(bot, gid, CHANNEL.id, 11)
        await dp.feed_update(bot, Update(update_id=1, message=copy))
        if not receipt_first:
            bot.session.make_request.assert_not_awaited()
            await record_channel_post(bot, gid, CHANNEL.id, 11)
        # A separate pin update can follow a forward that arrived before Telegram pinned it.
        await dp.feed_update(bot, Update(update_id=2, message=pinned(copy)))
        await dp.feed_update(bot, Update(update_id=3, message=pinned(
            InaccessibleMessage(chat=GROUP, message_id=copy.message_id, date=0),
        )))
        calls = bot.session.make_request.await_args_list
        assert len(calls) == 3
        for call in calls:
            method = call.args[1]
            assert isinstance(method, UnpinChatMessage)
            assert (method.chat_id, method.message_id) == (GROUP.id, copy.message_id)
    async with sessionmaker() as session:
        stored = await session.get(GiveawayChannelPost, (CHANNEL.id, 11))
        assert (stored.group_id, stored.group_message_id) == (GROUP.id, copy.message_id)


async def test_unrelated_manual_and_channel_only_posts_are_left_alone(new_giveaway, sessionmaker):
    gid = await new_giveaway()
    await add_group(sessionmaker, gid)
    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = AsyncMock(return_value=True)
        await record_channel_post(bot, gid, CHANNEL.id, 11)
        dp = dispatcher()
        manual = forwarded().model_copy(update={"is_automatic_forward": None})
        other = Chat(id=-10099, type="supergroup")
        unrelated = forwarded(channel_message_id=12)
        for index, message in enumerate((
            pinned(manual), pinned(unrelated), unrelated, forwarded(other),
            pinned(InaccessibleMessage(chat=GROUP, message_id=42, date=0)),
        )):
            await dp.feed_update(bot, Update(update_id=index, message=message))
        # A channel-only giveaway in the same channel still leaves this group untouched.
        channel_only = await new_giveaway()
        await record_channel_post(bot, channel_only, CHANNEL.id, 12)
        bot.session.make_request.assert_not_awaited()


async def test_missing_pin_rights_keeps_verified_copy_for_later_pin_update(new_giveaway, sessionmaker):
    gid = await new_giveaway()
    await add_group(sessionmaker, gid)
    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = AsyncMock(side_effect=[
            TelegramForbiddenError("unpinChatMessage", "forbidden"), True,
        ])
        await record_channel_post(bot, gid, CHANNEL.id, 11)
        dp = dispatcher()
        await dp.feed_update(bot, Update(update_id=1, message=forwarded()))
        async with sessionmaker() as session:
            assert await pending_unpin_groups(session, gid) == {GROUP.id}
        await dp.feed_update(bot, Update(update_id=2, message=pinned(forwarded())))
        assert bot.session.make_request.await_count == 2
        async with sessionmaker() as session:
            assert not await pending_unpin_groups(session, gid)


async def test_retry_after_restart_only_revisits_failed_copy_of_selected_giveaway(
    new_giveaway, sessionmaker,
):
    gid, other = await new_giveaway(), await new_giveaway()
    await add_group(sessionmaker, gid)
    await add_group(sessionmaker, other)
    async with Bot("777000:fake-token") as bot:
        blocked = TelegramForbiddenError("unpinChatMessage", "forbidden")
        bot.session.make_request = AsyncMock(side_effect=[blocked, True, blocked])
        dp = dispatcher()
        for idx, mid in enumerate([11, 12, 13]):
            await record_channel_post(bot, other if mid == 13 else gid, CHANNEL.id, mid)
            copy = forwarded(channel_message_id=mid).model_copy(update={"message_id": mid + 50})
            await dp.feed_update(bot, Update(update_id=idx + 1, message=copy))
        url = base.get_engine().url.render_as_string(hide_password=False)
        await base.get_engine().dispose()
        await base.init_db(url)
        bot.session.make_request = AsyncMock(return_value=True)
        await asyncio.gather(retry_discussion_unpins(bot, gid), retry_discussion_unpins(bot, gid))
        bot.session.make_request.assert_awaited_once()
        method = bot.session.make_request.await_args.args[1]
        assert isinstance(method, UnpinChatMessage)
        assert (method.chat_id, method.message_id) == (GROUP.id, 61)
        async with base.get_sessionmaker()() as session:
            assert not await pending_unpin_groups(session, gid)
            assert await pending_unpin_groups(session, other) == {GROUP.id}
        bot.session.make_request = AsyncMock(side_effect=TelegramBadRequest(
            "unpinChatMessage", "message is not pinned",
        ))
        await retry_discussion_unpins(bot, other)
        await retry_discussion_unpins(bot, other)
        bot.session.make_request.assert_awaited_once()
        async with base.get_sessionmaker()() as session:
            assert not await pending_unpin_groups(session, other)


async def test_upgrade_adds_retry_flag_without_unpinning_historical_copies(new_giveaway, sessionmaker):
    gid = await new_giveaway()
    async with sessionmaker.begin() as session:
        session.add(GiveawayChannelPost(
            giveaway_id=gid, channel_id=CHANNEL.id, message_id=11,
            group_id=GROUP.id, group_message_id=58,
        ))
    async with base.get_engine().begin() as conn:
        await conn.exec_driver_sql("DROP INDEX ix_channel_post_pending_unpin")
        await conn.exec_driver_sql("ALTER TABLE giveaway_channel_posts DROP COLUMN unpin_pending")
        await base._apply_lightweight_migrations(conn)
    async with sessionmaker() as session:
        row = await session.get(GiveawayChannelPost, (CHANNEL.id, 11))
        assert row.group_message_id == 58 and not row.unpin_pending
        assert not await pending_unpin_groups(session, gid)
