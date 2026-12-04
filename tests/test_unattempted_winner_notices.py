import asyncio
from datetime import UTC, datetime, timedelta

from aiogram.exceptions import TelegramRetryAfter

from bot.db.models import Giveaway, GiveawayStatus, PrizeClaim, PrizeCode, WinnerLog
from bot.db.repo import (
    add_participant,
    ban_user,
    count_pending_notifications,
    get_giveaway_view,
    log_winners,
    mark_winner_notified,
)
from bot.prize_policy import CLAIM_WINDOW
from bot.services.giveaway import finalize_and_publish
from bot.services.notifier import publish_winners, retry_announcements, retry_pending
from bot.services.scheduler import GiveawayScheduler


async def test_slow_winner_dm_releases_draw_and_retries_only_after_deadline(sessionmaker, new_giveaway, bot):
    gid = await new_giveaway(prize_mode="unique")
    async with sessionmaker.begin() as session:
        (await session.get(Giveaway, gid)).status = GiveawayStatus.finished
        delayed, other = await log_winners(session, gid, [(10, "Steam card"), (11, "Steam card")])
    send = bot.send_message
    attempts = []

    async def throttled(uid, *args, **kwargs):
        attempts.append(uid)
        if attempts == [10]:
            raise TelegramRetryAfter("sendMessage", "busy", 600)
        return await send(uid, *args, **kwargs)

    bot.send_message = throttled
    async with asyncio.timeout(5):
        assert await retry_pending(bot, gid, only_unattempted=True) == 1
    assert attempts == [delayed.user_id, other.user_id]
    await retry_announcements(bot)
    assert await retry_pending(bot, gid) == 0 and len(attempts) == 2
    async with sessionmaker.begin() as session:
        assert await count_pending_notifications(session, gid) == 1
        row = await session.get(WinnerLog, delayed.id)
        assert row.notify_retry_at > datetime.now(UTC) + timedelta(minutes=9)
        row.notify_retry_at = datetime.now(UTC) - timedelta(seconds=1)
    await retry_announcements(bot)
    await retry_announcements(bot)
    assert attempts == [10, 11, 10] and [m[0] for m in bot.sent] == [11, 10]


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


async def test_winner_notices_recheck_blacklist_and_claims_after_queueing(
    sessionmaker, new_giveaway, bot, monkeypatch,
):
    gid = await new_giveaway(prize_mode="unique")
    tiers = [(uid, "Steam card") for uid in (1001, 1002, 1003)]
    async with sessionmaker.begin() as session:
        (await session.get(Giveaway, gid)).status = GiveawayStatus.finished
        await log_winners(session, gid, tiers)
        view = await get_giveaway_view(session, gid)

    send = bot.send_message

    async def send_and_update_eligibility(chat_id, text, **kwargs):
        await send(chat_id, text, **kwargs)
        if chat_id == 1001:
            async with sessionmaker.begin() as session:
                await ban_user(session, 1002)
                code = PrizeCode(giveaway_id=gid, tier_name="Steam card", code="claimed-code")
                session.add(code)
                await session.flush()
                session.add(PrizeClaim(giveaway_id=gid, tier_name=code.tier_name, user_id=1003, code_id=code.id))

    monkeypatch.setattr(bot, "send_message", send_and_update_eligibility)
    await publish_winners(bot, view, tiers)
    assert await retry_pending(bot, gid) == 0
    assert [chat for chat, _, _ in bot.sent] == [1001]


async def test_original_post_edits_do_not_precede_result_announcements_or_winner_dms(
    sessionmaker, due_giveaway, bot, monkeypatch,
):
    gid = await due_giveaway()
    async with sessionmaker.begin() as session:
        giveaway = await session.get(Giveaway, gid)
        giveaway.chat_id, giveaway.message_id = -100, 33
        await add_participant(session, giveaway_id=gid, user_id=1001, username=None)

    delivered = []
    send = bot.send_message

    async def send_message(chat_id, text, **kwargs):
        delivered.append(chat_id)
        await send(chat_id, text, **kwargs)

    async def edit_message_text(text, **kwargs):
        delivered.append("edit")

    monkeypatch.setattr(bot, "send_message", send_message)
    monkeypatch.setattr(bot, "edit_message_text", edit_message_text, raising=False)
    await finalize_and_publish(gid, bot)
    assert delivered == [-100, 1001, "edit"]
