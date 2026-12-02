import asyncio
from datetime import UTC, datetime

from bot.db.models import Giveaway, GiveawayStatus, PrizeClaim, PrizeCode, WinnerLog
from bot.db.repo import log_winners, mark_winner_notified
from bot.prize_policy import CLAIM_WINDOW
from bot.services.notifier import retry_pending
from bot.services.scheduler import GiveawayScheduler


async def test_restart_only_notifies_current_unattempted_unclaimed_winners(
    sessionmaker, new_giveaway, bot,
):
    gid = await new_giveaway(prize_mode="unique")
    async with sessionmaker() as session:
        gw = await session.get(Giveaway, gid)
        gw.status = GiveawayStatus.finished
        gw.chat_id, gw.message_id = -100, 33
        fresh, failed, success, expired, replaced, claimed = await log_winners(
            session, gid, [(uid, "Steam card") for uid in range(1, 7)]
        )
        await mark_winner_notified(session, failed.id, ok=False, error="failed")
        await mark_winner_notified(session, success.id)
        expired.drawn_at -= CLAIM_WINDOW
        replaced.replaced_at = datetime.now(UTC)
        code = PrizeCode(giveaway_id=gid, tier_name=claimed.tier_name, code="test")
        session.add(code)
        await session.flush()
        session.add(PrizeClaim(giveaway_id=gid, tier_name=claimed.tier_name,
                               user_id=claimed.user_id, code_id=code.id))
        await session.commit()
    scheduler = GiveawayScheduler(bot)
    await scheduler.restore_from_db()
    await scheduler.restore_from_db()
    assert [chat for chat, _, _ in bot.sent] == [fresh.user_id]
    async with sessionmaker() as session:
        assert (await session.get(WinnerLog, failed.id)).notify_error == "failed"


async def test_restart_after_interrupted_dm_leaves_uncertain_delivery_for_manual_retry(
    sessionmaker, new_giveaway, bot, monkeypatch,
):
    gid = await new_giveaway()
    async with sessionmaker() as session:
        (await session.get(Giveaway, gid)).status = GiveawayStatus.finished
        await log_winners(session, gid, [(10, "Steam card"), (11, "Steam card")])
        await session.commit()
    scheduler = GiveawayScheduler(bot)
    sending = asyncio.Event()

    async def interrupted(chat_id, text, **kwargs):
        assert chat_id == 10
        sending.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as patch:
        patch.setattr(bot, "send_message", interrupted)
        try:
            await scheduler.restore_from_db(background=True)
            await asyncio.wait_for(sending.wait(), timeout=5)
        finally:
            await scheduler.stop_recovery()
    await scheduler.restore_from_db()
    assert [chat for chat, _, _ in bot.sent] == [11]
    assert await retry_pending(bot, gid) == 1
    assert [chat for chat, _, _ in bot.sent] == [11, 10]
