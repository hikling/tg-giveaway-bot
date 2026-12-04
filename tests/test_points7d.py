from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.methods import SendMessage
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import select

from bot.db.models import GroupSpeech, PointsEntry, PointsGroup, PointsWallet
from bot.db.repo import add_admin, ban_user
from bot.handlers import build_router
from bot.services import points
from bot.services.scheduler import GiveawayScheduler

ADMIN = User(id=70801, is_bot=False, first_name="管理员")
MEMBER = User(id=70802, is_bot=False, first_name="群友")
GROUP_A = -1003511277189
GROUP_B = -1002802
DISABLED_GROUP = -1002803


@pytest_asyncio.fixture
async def send_points7d(sessionmaker):
    async with sessionmaker.begin() as session:
        await add_admin(session, ADMIN.id)

    async with Bot("777000:fake-token") as bot:
        scheduler = GiveawayScheduler(bot)
        dispatcher = Dispatcher(scheduler=scheduler)
        dispatcher.include_router(build_router())

        async def send(text, message_id, *, group_id=None, actor=ADMIN):
            chat = Chat(id=group_id or actor.id, type="supergroup" if group_id else "private")
            now = datetime.now(UTC)
            message = Message(message_id=message_id, date=now, chat=chat, from_user=actor, text=text)
            send_reply = AsyncMock(return_value=Message(message_id=100, date=now, chat=chat))
            bot.session.make_request = send_reply
            await dispatcher.feed_update(bot, Update(update_id=message_id, message=message))
            if send_reply.await_args is None:
                return None
            sent = send_reply.await_args.args[1]
            assert isinstance(sent, SendMessage)
            assert sent.chat_id == chat.id
            return sent.text

        yield send


async def test_targeted_points7d_grants_only_requested_user_once(sessionmaker, send_points7d):
    recipient = 9386214789
    command = f"/points7d {recipient} 2.5"
    assert await send_points7d(command, 1, actor=MEMBER) is None

    for message_id, invalid in enumerate((
        "/points7d 9386214789",
        "/points7d 9386214789 0",
        "/points7d 9386214789 1.25",
        "/points7d 9223372036854775808 2.5",
        "/points7d 9386214789 2.5 7",
    ), start=2):
        assert "/points7d 123456789 5" in await send_points7d(invalid, message_id)
    async with sessionmaker() as session:
        assert not (await session.scalars(select(PointsEntry))).all()

    reply = await send_points7d(command, 7, group_id=DISABLED_GROUP)
    assert str(recipient) in reply and "2.5" in reply
    await send_points7d(command, 7, group_id=DISABLED_GROUP)
    await send_points7d(f"/points7d {recipient} 1", 8)

    async with sessionmaker() as session:
        wallets = await session.execute(select(PointsWallet.user_id, PointsWallet.units))
        assert dict(wallets.tuples().all()) == {recipient: 35}
        entries = (await session.scalars(select(PointsEntry).order_by(PointsEntry.units))).all()
        assert [(entry.user_id, entry.units, entry.reason) for entry in entries] == [
            (recipient, 10, "管理员加分"), (recipient, 25, "管理员加分"),
        ]


async def test_points7d_overflow_rolls_back_batch_and_allows_retry(sessionmaker, send_points7d):
    now = datetime.now(UTC)
    maximum = 2**63 - 1
    async with points.write() as session:
        session.add(PointsGroup(chat_id=GROUP_A, enabled_at=now - timedelta(days=1)))
        session.add_all([GroupSpeech(chat_id=GROUP_A, user_id=uid, last_spoke_at=now) for uid in (101, 102)])
        await points.change(session, 101, maximum, "opening:101", "测试")
    assert "上限" in await send_points7d("/points7d", 8)
    async with points.write() as session:
        assert await points.balance(session, 101) == maximum
        assert await points.balance(session, 102) == 0
        assert await session.scalar(select(PointsEntry.key).where(PointsEntry.reason == "7天活跃奖励")) is None
        await points.change(session, 101, -10, "spent", "测试")
    assert "2 位成员" in await send_points7d("/points7d", 8)
    assert "已处理" in await send_points7d("/points7d", 8)
    async with points.write() as session:
        assert await points.balance(session, 101) == maximum
        assert await points.balance(session, 102) == 10


async def test_points7d_counts_only_the_service_group(sessionmaker, send_points7d):
    now = datetime.now(UTC)
    async with points.write() as session:
        session.add_all([
            PointsGroup(chat_id=GROUP_A, enabled_at=now - timedelta(days=3)),
            PointsGroup(chat_id=GROUP_B, enabled_at=now - timedelta(days=10)),
        ])
        session.add_all([
            GroupSpeech(chat_id=chat_id, user_id=user_id, last_spoke_at=now - timedelta(days=days))
            for chat_id, user_id, days in (
                (GROUP_A, 101, 1), (GROUP_A, 102, 1), (GROUP_B, 102, 1), (GROUP_B, 103, 1),
                (GROUP_B, 104, 1), (GROUP_B, 105, 8), (DISABLED_GROUP, 106, 1), (GROUP_A, 107, 4),
            )
        ])
        await ban_user(session, 104)

    reply = await send_points7d("/points7d", 1, group_id=DISABLED_GROUP)
    assert "2 位成员" in reply and "1 分" in reply
    await send_points7d("/points7d", 1, group_id=DISABLED_GROUP)
    reply = await send_points7d("/points7d 2.5", 2, group_id=GROUP_B)
    assert "2 位成员" in reply and "2.5 分" in reply
    await send_points7d(f"/points7d 1 {GROUP_A}", 3)

    async with sessionmaker() as session:
        balances = {uid: await points.balance(session, uid) for uid in range(101, 108)}
        assert balances == {101: 45, 102: 45, 103: 0, 104: 0, 105: 0, 106: 0, 107: 0}


async def test_points7d_replay_keeps_original_recipients_even_after_activity_changes(sessionmaker, send_points7d):
    now = datetime.now(UTC)
    async with points.write() as session:
        session.add(PointsGroup(chat_id=GROUP_A, enabled_at=now - timedelta(days=2)))

    reply = await send_points7d("/points7d", 1, group_id=DISABLED_GROUP)
    assert "暂无可加分的发言记录" in reply

    async with points.write() as session:
        session.add(GroupSpeech(chat_id=GROUP_A, user_id=101, last_spoke_at=now))
        await points.change(session, 102, 10, f"active7d:{DISABLED_GROUP}:2:102", "7天活跃奖励")

    for message_id in (1, 2):
        assert "已处理" in await send_points7d("/points7d", message_id, group_id=DISABLED_GROUP)

    async with sessionmaker() as session:
        assert await points.balance(session, 101) == 0
        assert await points.balance(session, 102) == 10

    reply = await send_points7d("/points7d", 3, group_id=DISABLED_GROUP)
    assert "1 位成员" in reply
    async with sessionmaker() as session:
        assert await points.balance(session, 101) == 10
