from datetime import UTC, datetime, timedelta

from bot.db.models import Blacklist, Giveaway, GiveawayStatus, PointsAccount
from bot.services import points
from bot.services.notifier import notify_guarantees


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
