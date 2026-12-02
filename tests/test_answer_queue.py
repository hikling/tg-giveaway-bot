import asyncio

from bot.db.repo import count_participants
from bot.handlers import participate
from bot.i18n import t
from bot.services.notifier import winner_delivery_lock
from tests.test_poetry import begin, choose


async def test_queued_answer_returns_while_final_winner_dm_is_pending(
    sessionmaker, new_giveaway, bot, monkeypatch,
):
    gid = await new_giveaway(draw_mode="count", target_participants=1)
    first, _ = await begin(bot, gid, uid=1001)
    second, _ = await begin(bot, gid, uid=1002)
    first_entered = asyncio.Event()
    second_queued = asyncio.Event()
    sending_dm = asyncio.Event()
    finish_dm = asyncio.Event()
    eligibility = participate._locked_eligibility
    delivery_lock = winner_delivery_lock(gid)
    acquire = delivery_lock.acquire
    send = bot.send_message

    async def check(session, giveaway_id, uid):
        if uid == 1001:
            first_entered.set()
            await second_queued.wait()
        return await eligibility(session, giveaway_id, uid)

    async def observe_lock():
        if delivery_lock.locked():
            second_queued.set()
        return await acquire()

    async def send_slowly(chat_id, text, **kwargs):
        if chat_id == 1001:
            sending_dm.set()
            await finish_dm.wait()
        await send(chat_id, text, **kwargs)

    monkeypatch.setattr(participate, "_locked_eligibility", check)
    monkeypatch.setattr(delivery_lock, "acquire", observe_lock)
    monkeypatch.setattr(bot, "send_message", send_slowly)
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        winner = tasks.create_task(choose(bot, first, correct=True, uid=1001))
        await first_entered.wait()
        waiting = tasks.create_task(choose(bot, second, correct=True, uid=1002))
        await sending_dm.wait()
        try:
            query = await asyncio.wait_for(waiting, timeout=3)
            query.answer.assert_awaited_once_with(t("join.ended"), show_alert=True)
            assert not winner.done()
        finally:
            finish_dm.set()
    async with sessionmaker() as session:
        assert await count_participants(session, gid) == 1
