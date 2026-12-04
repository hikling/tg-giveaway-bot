import asyncio
from datetime import UTC, datetime, timedelta

from aiogram.exceptions import TelegramRetryAfter
from sqlalchemy import select

from bot.db.models import Blacklist, Giveaway, GiveawayStatus, PointsAccount
from bot.services import points
from bot.services.notifier import notify_guarantees


async def test_long_guarantee_limit_leaves_other_notices_and_collection_available(sessionmaker, new_giveaway, bot):
    gid = await new_giveaway(prize_mode="unique")
    now = datetime.now(UTC)
    async with points.write() as session:
        (await session.get(Giveaway, gid)).status = GiveawayStatus.finished
        for uid in (11, 22):
            session.add(PointsAccount(giveaway_id=gid, user_id=uid, code=f"test-{uid}", receipt=f"r:{uid}",
                                      deadline=now + timedelta(hours=48), notify_after=now))
    send = bot.send_message
    attempts = []

    async def throttled(uid, *args, **kwargs):
        attempts.append(uid)
        if uid == 11:
            raise TelegramRetryAfter("sendMessage", "busy", 1800)
        return await send(uid, *args, **kwargs)

    bot.send_message = throttled
    async with asyncio.timeout(5):
        await notify_guarantees(bot)
    await notify_guarantees(bot)
    assert attempts == [11, 22]
    async with points.write() as session:
        row = await session.scalar(select(PointsAccount).where(PointsAccount.user_id == 11))
        assert row.notify_after > datetime.now(UTC) + timedelta(minutes=29)
        row.notify_after = now
        await points.collect_bundle(session, gid, 11)
    await notify_guarantees(bot)
    assert attempts == [11, 22]


async def test_notifications_skip_undrawn_banned_and_already_collected(
    sessionmaker, new_giveaway, bot,
):
    running = await new_giveaway(prize_mode="unique")
    finished = await new_giveaway(prize_mode="unique")
    now = datetime.now(UTC)
    async with points.write() as session:
        (await session.get(Giveaway, finished)).status = GiveawayStatus.finished
        session.add(Blacklist(user_id=33))
        for uid, gid in [(11, finished), (22, finished), (33, finished), (44, running)]:
            session.add(PointsAccount(
                giveaway_id=gid, user_id=uid, code=f"test-{uid}", receipt=f"reserve:{uid}",
                deadline=now + timedelta(hours=48), notify_after=now,
            ))

    send = bot.send_message

    async def send_and_collect(chat_id, text, **kwargs):
        await send(chat_id, text, **kwargs)
        if chat_id == 11:
            async with points.write() as session:
                await points.collect_bundle(session, finished, 22)

    bot.send_message = send_and_collect
    await notify_guarantees(bot)
    await notify_guarantees(bot)
    assert [chat for chat, _, _ in bot.sent] == [11]
