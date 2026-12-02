import asyncio

from bot.db.models import CardTable, Giveaway, GiveawayStatus
from bot.db.repo import add_participant
from bot.services import cards, giveaway, points
from bot.services import scheduler as scheduler_module
from bot.services.scheduler import GiveawayScheduler
from tests.test_points import game_setup


async def test_recovery_refunds_only_old_table_while_winner_delivery_waits(
    sessionmaker, new_giveaway, bot, monkeypatch,
):
    await game_setup(2)
    old_table = await cards.open_table(-1, 10, "牛牛", 2, 1, "甲")
    gid = await new_giveaway(draw_mode="count", target_participants=1)
    async with sessionmaker() as s:
        await add_participant(s, giveaway_id=gid, user_id=99, username="winner")
        await s.commit()

    sending, release = asyncio.Event(), asyncio.Event()

    async def slow_dm(chat_id, text, **kwargs):
        assert chat_id == 99
        sending.set()
        await release.wait()

    monkeypatch.setattr(bot, "send_message", slow_dm)
    scheduler = GiveawayScheduler(bot)
    try:
        await asyncio.wait_for(scheduler.restore_from_db(background=True), 5)
        await asyncio.wait_for(sending.wait(), 5)
        new_table = await cards.open_table(-2, 11, "花花", 1, 2, "乙")
        async with sessionmaker() as s:
            assert (await s.get(Giveaway, gid)).status == GiveawayStatus.finished
            assert (await s.get(CardTable, old_table)).active is None
            assert await points.balance(s, 1) == 200
        release.set()
        await asyncio.wait_for(scheduler._recovery_task, 5)
        async with sessionmaker() as s:
            assert (await s.get(CardTable, new_table)).active == 1
            assert await points.balance(s, 2) == 190
    finally:
        release.set()
        await scheduler.stop_recovery()


async def test_recovery_retries_only_failed_giveaway_and_is_cancellable(
    sessionmaker, new_giveaway, bot, monkeypatch,
):
    gid = await new_giveaway(draw_mode="count", target_participants=1)
    calls = []
    retried, cancelled = asyncio.Event(), asyncio.Event()

    async def recover(giveaway_id, bot):
        calls.append(giveaway_id)
        if len(calls) == 1:
            raise RuntimeError("temporary failure")
        retried.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(giveaway, "restore_count_draw", recover)
    monkeypatch.setattr(scheduler_module, "_RESTORE_RETRY_SECONDS", 0)
    scheduler = GiveawayScheduler(bot)
    try:
        await scheduler.restore_from_db(background=True)
        await asyncio.wait_for(retried.wait(), 5)
    finally:
        await scheduler.stop_recovery()
    assert cancelled.is_set()
    assert calls == [gid, gid]
