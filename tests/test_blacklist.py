"""Bans clear active seats while preserving completed draw history.

The ban was only ever consulted at join time, so a blacklisted account kept
every entry it had already made and could still be drawn.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

from aiogram.exceptions import TelegramForbiddenError

from bot.db.models import GiveawayStatus
from bot.db.repo import (
    add_participant,
    ban_user,
    blacklist_ids,
    count_participants,
    delete_participations,
    get_giveaway,
    is_blacklisted,
    unban_user,
)


async def test_delete_participations_spans_all_giveaways(
    sessionmaker, new_giveaway
):
    first = await new_giveaway()
    second = await new_giveaway()
    finished = await new_giveaway()

    async with sessionmaker() as session:
        await add_participant(session, giveaway_id=first, user_id=1, username="a")
        await add_participant(session, giveaway_id=second, user_id=1, username="a")
        await add_participant(session, giveaway_id=first, user_id=2, username="b")
        await add_participant(session, giveaway_id=finished, user_id=1, username="a")
        completed_draw = await get_giveaway(session, finished)
        completed_draw.status = GiveawayStatus.finished
        await session.commit()

        removed = await delete_participations(session, 1)
        await session.commit()

        assert removed == 2
        assert await count_participants(session, first) == 1
        assert await count_participants(session, second) == 0
        assert await count_participants(session, finished) == 1


async def test_delete_participations_is_idempotent(sessionmaker, new_giveaway):
    gid = await new_giveaway()
    async with sessionmaker() as session:
        assert await delete_participations(session, 12345) == 0


async def test_ban_purge_sequence_matches_the_handler(
    sessionmaker, new_giveaway
):
    # Mirrors bot/handlers/admin_manage.py on_ban().
    gid = await new_giveaway()
    async with sessionmaker() as session:
        await add_participant(session, giveaway_id=gid, user_id=1, username="a")
        await session.commit()

    async with sessionmaker() as session:
        await ban_user(session, 1, reason="abuse", banned_by=42)
        removed = await delete_participations(session, 1)
        await session.commit()

    assert removed == 1
    async with sessionmaker() as session:
        assert await is_blacklisted(session, 1) is True
        assert await count_participants(session, gid) == 0


async def test_unban_clears_the_flag(sessionmaker):
    async with sessionmaker() as session:
        await ban_user(session, 1, reason="x")
        await session.commit()
        assert await is_blacklisted(session, 1) is True

    async with sessionmaker() as session:
        await unban_user(session, 1)
        await session.commit()
        assert await is_blacklisted(session, 1) is False
        assert await blacklist_ids(session, [1]) == set()


async def test_ban_user_refreshes_an_existing_ban(sessionmaker):
    async with sessionmaker() as session:
        await ban_user(session, 1, reason="first")
        await session.commit()

    async with sessionmaker() as session:
        await ban_user(session, 1, reason="second", banned_by=42)
        await session.commit()

    async with sessionmaker() as session:
        from bot.db.models import Blacklist
        from sqlalchemy import select

        rows = (
            await session.execute(select(Blacklist).where(Blacklist.user_id == 1))
        ).scalars().all()

    assert len(rows) == 1, "re-banning must not create a second row"
    assert rows[0].reason == "second"


async def test_blacklist_ids_ignores_absent_users(sessionmaker):
    async with sessionmaker() as session:
        await ban_user(session, 1, reason="x")
        await session.commit()
        assert await blacklist_ids(session, [1, 2, 3]) == {1}
        assert await blacklist_ids(session, []) == set()


async def test_failed_group_ban_preserves_verification_record_and_prompt(sessionmaker):
    from bot.db.models import JoinGateRestriction
    from bot.services import groups

    now = datetime.now(UTC)
    async with sessionmaker.begin() as session:
        session.add(JoinGateRestriction(
            chat_id=-11, user_id=20, until_timestamp=int((now + timedelta(days=365)).timestamp()),
            expires_at=now + timedelta(seconds=50), prompt_message_id=37,
        ))
    bot, scheduler = AsyncMock(), Mock()
    bot.ban_chat_member.side_effect = TelegramForbiddenError("banChatMember", "no rights")
    report = await groups.ban_user_globally(bot, 20, banned_by=1, chat_id=-11, scheduler=scheduler)
    assert report.primary_failed and not report.synced_groups
    scheduler.cancel_join_verification.assert_not_called()
    bot.delete_message.assert_not_called()
    async with sessionmaker() as session:
        assert await is_blacklisted(session, 20)
        assert (await session.get(JoinGateRestriction, (-11, 20))).prompt_message_id == 37

    bot.ban_chat_member.side_effect = None
    bot.ban_chat_member.return_value = True
    report = await groups.ban_user_globally(bot, 20, banned_by=1, chat_id=-11, scheduler=scheduler)
    assert report.synced_groups == 1
    bot.delete_message.assert_awaited_once_with(-11, 37, request_timeout=4)
    scheduler.cancel_join_verification.assert_called_once_with(-11, 20)
    async with sessionmaker() as session:
        assert await session.get(JoinGateRestriction, (-11, 20)) is None


async def test_unban_waits_for_an_inflight_ban_of_same_user(sessionmaker, new_giveaway, monkeypatch):
    from bot.services import groups, publication

    gid = await new_giveaway()
    async with sessionmaker.begin() as session:
        await add_participant(session, giveaway_id=gid, user_id=20, username="tester")
    paused, resume = asyncio.Event(), asyncio.Event()

    async def pause_refresh(_bot):
        paused.set()
        await resume.wait()

    monkeypatch.setattr(publication, "schedule_running_post_counts_sync", pause_refresh)
    bot = AsyncMock()
    ban = asyncio.create_task(groups.ban_user_globally(bot, 20, banned_by=1, chat_id=-11))
    await asyncio.wait_for(paused.wait(), 3)
    undo = asyncio.create_task(groups.unban_user_globally(bot, 20, chat_id=-11))
    try:
        await asyncio.wait([undo], timeout=0.15)
        async with sessionmaker() as session:
            assert await is_blacklisted(session, 20)
        bot.unban_chat_member.assert_not_awaited()
    finally:
        resume.set()
        await asyncio.gather(ban, undo)
    bot.ban_chat_member.assert_awaited_once()
    bot.unban_chat_member.assert_awaited_once()
    async with sessionmaker() as session:
        assert not await is_blacklisted(session, 20)


async def test_concurrent_group_registration_and_admin_grants_are_idempotent(sessionmaker):
    from bot.db.models import AdminUser, BotGroup
    from bot.db.repo import add_admin
    from bot.services.groups import record_bot_group

    async def register(actor, title):
        async with sessionmaker.begin() as session:
            await record_bot_group(session, -11, title)
            await add_admin(session, 21, added_by=actor)

    await asyncio.gather(register(1, None), register(2, "服务群"))
    async with sessionmaker() as session:
        assert (await session.get(BotGroup, -11)).title == "服务群"
        admin = await session.get(AdminUser, 21)
        assert admin.added_by in (1, 2)
        original_actor = admin.added_by
    await register(3, None)
    async with sessionmaker() as session:
        assert (await session.get(AdminUser, 21)).added_by == original_actor
        assert (await session.get(BotGroup, -11)).title == "服务群"


async def test_admin_ban_and_unban_sync_with_known_groups_and_track_bot_membership(
    sessionmaker, monkeypatch, new_giveaway
):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from aiogram import Bot, Dispatcher
    from aiogram.enums import ChatType
    from aiogram.exceptions import TelegramForbiddenError
    from aiogram.methods import BanChatMember, DeleteMessage, SendMessage, UnbanChatMember
    from aiogram.types import (
        Chat,
        ChatMemberLeft,
        ChatMemberMember,
        ChatMemberUpdated,
        Message,
        Update,
        User,
    )

    from bot.db.models import BotGroup, CardTable, JoinGateRestriction, PointsGroup
    from bot.filters import admin as admin_filter
    from bot.handlers import build_router
    from bot.services.scheduler import GiveawayScheduler

    admin = User(id=42, is_bot=False, first_name="Admin")
    monkeypatch.setattr(admin_filter, "get_settings", lambda: SimpleNamespace(admin_ids=[admin.id]))
    gid = await new_giveaway()
    group_tracked = Chat(id=-100991, type=ChatType.SUPERGROUP, title="Tracked Group")
    group_points = -100992

    async with sessionmaker.begin() as session:
        await add_participant(session, giveaway_id=gid, user_id=5555, username="target")
        session.add(PointsGroup(chat_id=group_points))
        session.add_all(CardTable(
            chat_id=group_points, command_id=i, kind="bw", stake=10, closes_at=datetime.now(UTC), players=[],
        ) for i in range(30))
        session.add(
            JoinGateRestriction(
                chat_id=group_tracked.id,
                user_id=5555,
                until_timestamp=int((datetime.now(UTC) + timedelta(days=365)).timestamp()),
                expires_at=datetime.now(UTC) + timedelta(seconds=50),
                prompt_message_id=71,
                join_message_id=72,
            )
        )

    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = requests = AsyncMock(return_value=True)
        scheduler = GiveawayScheduler(bot)
        scheduler.schedule_join_verification(
            group_tracked.id, 5555, datetime.now(UTC) + timedelta(seconds=50)
        )
        dispatcher = Dispatcher(scheduler=scheduler)
        dispatcher.include_router(build_router())
        bot_user = User(id=bot.id, is_bot=True, first_name="Bot")

        await dispatcher.feed_update(
            bot,
            Update(
                update_id=1,
                my_chat_member=ChatMemberUpdated(
                    chat=group_tracked,
                    from_user=admin,
                    date=datetime.now(UTC),
                    old_chat_member=ChatMemberLeft(user=bot_user),
                    new_chat_member=ChatMemberMember(user=bot_user),
                ),
            ),
        )
        async with sessionmaker() as session:
            assert await session.get(BotGroup, group_tracked.id) is not None

        requests.side_effect = [True, True, True, True, True]
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=2,
                message=Message(
                    message_id=10,
                    date=datetime.now(UTC),
                    chat=Chat(id=admin.id, type=ChatType.PRIVATE),
                    from_user=admin,
                    text="/ban 5555 广告刷屏",
                ),
            ),
        )
        actions = [call.args[1] for call in requests.await_args_list]
        deletes = {(m.chat_id, m.message_id) for m in actions if isinstance(m, DeleteMessage)}
        assert deletes == {(group_tracked.id, 71), (group_tracked.id, 72)}
        bans = [m for m in actions if isinstance(m, BanChatMember)]
        assert [(m.chat_id, m.user_id, m.until_date) for m in bans] == [
            (group_points, 5555, None),
            (group_tracked.id, 5555, None),
        ]
        reply = next(m for m in actions if isinstance(m, SendMessage))
        assert "已拉黑 5555" in reply.text and "2 个群组踢出并永久拉黑" in reply.text
        assert scheduler._scheduler.get_jobs() == []
        async with sessionmaker() as session:
            assert await is_blacklisted(session, 5555) is True
            assert await count_participants(session, gid) == 0
            assert await session.get(JoinGateRestriction, (group_tracked.id, 5555)) is None

        # Bot leaves group_tracked -> only group_points stays tracked
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=3,
                my_chat_member=ChatMemberUpdated(
                    chat=group_tracked,
                    from_user=admin,
                    date=datetime.now(UTC),
                    old_chat_member=ChatMemberMember(user=bot_user),
                    new_chat_member=ChatMemberLeft(user=bot_user),
                ),
            ),
        )
        async with sessionmaker() as session:
            assert await session.get(BotGroup, group_tracked.id) is None

        requests.reset_mock()
        requests.side_effect = [True, True]
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=4,
                message=Message(
                    message_id=11,
                    date=datetime.now(UTC),
                    chat=Chat(id=admin.id, type=ChatType.PRIVATE),
                    from_user=admin,
                    text="/unban 5555",
                ),
            ),
        )
        unban_actions = [call.args[1] for call in requests.await_args_list]
        unbans = [m for m in unban_actions if isinstance(m, UnbanChatMember)]
        assert [(m.chat_id, m.user_id, m.only_if_banned) for m in unbans] == [
            (group_points, 5555, True)
        ]
        unban_reply = next(m for m in unban_actions if isinstance(m, SendMessage))
        assert "移出黑名单" in unban_reply.text and "1 个群组解除黑名单" in unban_reply.text
        async with sessionmaker() as session:
            assert await is_blacklisted(session, 5555) is False

        # Group /ban inside an unrecorded group still records it and surfaces permission failures
        unrecorded_group = Chat(id=-100995, type=ChatType.SUPERGROUP, title="Unrecorded Group")
        requests.reset_mock()
        requests.side_effect = [
            TelegramForbiddenError(BanChatMember(chat_id=unrecorded_group.id, user_id=5556), "no rights"),
            True,
            Message(message_id=12, date=datetime.now(UTC), chat=unrecorded_group),
        ]
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=5,
                message=Message(
                    message_id=13,
                    date=datetime.now(UTC),
                    chat=unrecorded_group,
                    from_user=admin,
                    text="/ban 5556",
                ),
            ),
        )
        async with sessionmaker() as session:
            assert await is_blacklisted(session, 5556) is True
            assert await session.get(BotGroup, unrecorded_group.id) is not None
        notice = next(
            call.args[1]
            for call in requests.await_args_list
            if isinstance(call.args[1], SendMessage)
        )
        assert "已在 1 个其他群组踢出并永久拉黑；当前群组失败" in notice.text
