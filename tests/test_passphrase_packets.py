import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import DeleteMessage, DeleteMessages, EditMessageText, SendMessage
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import func, select

from bot.db import base
from bot.db.models import PointsEntry, PointsRedPacket, ScheduledGroupDeletion
from bot.db.repo import ban_user
from bot.main import build_dispatcher
from bot.service_scope import GROUP_ID
from bot.services import points, red_packets
from bot.services.scheduler import GiveawayScheduler

PHRASE = "今晚  吃 <火锅>"
HOST = 123


async def fund_host(units=200):
    async with points.write() as session:
        await points.change(session, HOST, units, "initial", "测试")


async def open_phrase(*, shares=5, units=200, command_id=1):
    return await red_packets.open_packet(GROUP_ID, command_id, HOST, "小林", units, passphrase=PHRASE, shares=shares)


async def claim(packet, user, mid):
    return await red_packets.claim_by_phrase(packet.id, GROUP_ID, mid, PHRASE, user, f"群友{user}")


async def test_concurrent_claims_conserve_points_and_cleanup_only_live_inputs(sessionmaker):
    await fund_host()
    packet = await open_phrase()
    assert sum(packet.amounts) == 200 and min(packet.amounts) >= 1
    assert await open_phrase() is None
    assert not await claim(packet, 9, 99)  # Publication has not finished.
    await red_packets.bind_message(packet.id, 10)
    assert red_packets.match_passphrase(GROUP_ID, 9, PHRASE) is None
    for slot in (0, red_packets.STOP):
        with pytest.raises(points.RuleError, match="发送口令"):
            await red_packets.check_click(packet.id, GROUP_ID, 10, slot, 99)
    with pytest.raises(points.RuleError, match="发送口令"):
        await red_packets.grab(packet.id, GROUP_ID, 10, 0, 99, "群友")
    with pytest.raises(points.RuleError, match="已有口令红包"):
        await red_packets.open_packet(GROUP_ID, 2, HOST, "小林", 20)
    async with sessionmaker.begin() as session:
        await ban_user(session, 65)
    assert await claim(packet, HOST, 11) and await claim(packet, 65, 12)
    assert all(await asyncio.gather(*(claim(packet, 66, mid) for mid in range(13, 20))))
    results = await asyncio.gather(*(claim(packet, uid, uid) for uid in range(100, 140)))
    assert results.count(True) == 4
    assert red_packets.match_passphrase(GROUP_ID, 141, PHRASE) is None
    assert not await claim(packet, 150, 150)
    async with sessionmaker() as s:
        row = await s.get(PointsRedPacket, packet.id)
        assert row.closed == "full" and len({c["user_id"] for c in row.claims}) == 5
        assert sum([await points.balance(s, c["user_id"]) for c in row.claims]) == 200
        assert await points.balance(s, HOST) == await points.balance(s, 65) == 0
        assert await s.scalar(select(func.count()).select_from(PointsEntry).where(PointsEntry.reason == "抢红包")) == 5
        queued = set(await s.scalars(select(ScheduledGroupDeletion.message_id)))
        assert queued == {1, *range(11, 20), *(i for i, ok in enumerate(results, 100) if ok)}
        text, keyboard = red_packets.render(row)
        assert keyboard is None and "已领 5/5" in text and "已领完" in text and text.count("•") == 5


async def test_exact_phrase_routing_membership_panel_and_post_completion_chat(sessionmaker):
    await fund_host(2)
    chat = Chat(id=GROUP_ID, type="supergroup")
    async with Bot("777000:fake-token") as bot:
        dp = build_dispatcher(bot)
        dp["scheduler"] = GiveawayScheduler(bot)
        role = SimpleNamespace(status="member")
        bot.get_chat_member = AsyncMock(return_value=role)
        seen = []
        visible, release = asyncio.Event(), asyncio.Event()

        async def telegram(_bot, method, timeout=None):
            seen.append(method)
            if isinstance(method, SendMessage):
                visible.set()
                await release.wait()
                return Message(chat=chat, date=datetime.now(UTC), message_id=10)
            return True

        bot.session.make_request = telegram

        async def send(uid, mid, text=None, **kwargs):
            msg = Message(chat=chat, date=datetime.now(UTC), from_user=User(id=uid, is_bot=False, first_name="<甲>"),
                          message_id=mid, text=text, **kwargs)
            await dp.feed_update(bot, Update(update_id=mid, message=msg))

        opening = asyncio.create_task(send(HOST, 1, f"口令 0.2 2 {PHRASE}", is_topic_message=True, message_thread_id=4))
        try:
            await asyncio.wait_for(visible.wait(), 3)
            first = asyncio.create_task(send(51, 11, f"  {PHRASE}  "))
            await asyncio.sleep(0)
        finally:
            release.set()
            await opening
        await first
        bot.get_chat_member.reset_mock()
        await send(52, 12, PHRASE + "？")
        await send(52, 13, PHRASE.replace("  ", " "))
        await send(52, 14, None, caption=PHRASE)
        await send(52, 15, PHRASE, via_bot=User(id=900, is_bot=True, first_name="转发"))
        bot.get_chat_member.assert_not_awaited()
        await send(51, 16, PHRASE)
        role.status = "left"
        await send(53, 17, PHRASE)
        role.status = "member"
        await red_packets.sweep(bot)
        await send(54, 18, PHRASE)
        await red_packets.sweep(bot)
        bot.get_chat_member.reset_mock()
        await send(55, 19, PHRASE)
        bot.get_chat_member.assert_not_awaited()
        sends = [m for m in seen if isinstance(m, SendMessage)]
        assert len(sends) == 1 and sends[0].reply_markup is None and sends[0].message_thread_id == 4
        edits = [m for m in seen if isinstance(m, EditMessageText)]
        assert [m.message_id for m in edits] == [10, 10]
        assert "已领 1/2" in edits[0].text and "&lt;甲&gt;　+0.1 分" in edits[0].text
        assert "今晚  吃 &lt;火锅&gt;" in edits[1].text and "已领完" in edits[1].text
        deleted = {m.message_id for m in seen if isinstance(m, DeleteMessage)}
        for method in seen:
            if isinstance(method, DeleteMessages):
                deleted.update(method.message_ids)
        assert deleted == {1, 11, 16, 18}
        async with sessionmaker() as s:
            assert await points.balance(s, 51) == await points.balance(s, 54) == 1
            assert await points.balance(s, 53) == 0
            assert await s.scalar(select(func.count()).select_from(ScheduledGroupDeletion)) == 0


async def test_restore_expiry_and_reuse_of_same_phrase(sessionmaker):
    await fund_host()
    packet = await open_phrase()
    await red_packets.bind_message(packet.id, 9)
    assert await claim(packet, 50, 10)
    red_packets._active_phrases.cache_clear()
    assert red_packets.match_passphrase(GROUP_ID, 11, PHRASE) is None
    await red_packets.restore_passphrases()
    assert red_packets.match_passphrase(GROUP_ID, 11, PHRASE) == packet.id
    async with points.write() as s:
        (await s.get(PointsRedPacket, packet.id)).expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert not await claim(packet, 51, 11)
    edits = SimpleNamespace(edit_message_text=AsyncMock())
    await red_packets.sweep(edits)
    await red_packets.sweep(edits)
    edits.edit_message_text.assert_awaited_once()
    assert "已退回" in edits.edit_message_text.await_args.kwargs["text"]
    async with sessionmaker() as s:
        assert await points.balance(s, HOST) == 200 - packet.amounts[0]
        assert await s.get(PointsEntry, f"red-packet:{packet.id}:refund")
    replacement = await open_phrase(command_id=15, units=1, shares=1)
    await red_packets.bind_message(replacement.id, 16)
    assert not await claim(replacement, 52, 11)
    assert not await claim(packet, 53, 17)
    assert red_packets.match_passphrase(GROUP_ID, 17, PHRASE) == replacement.id
    assert await claim(replacement, 52, 17)
    await red_packets.restore_passphrases()
    assert red_packets.match_passphrase(GROUP_ID, 18, PHRASE) is None


async def test_restart_after_last_credit_restores_panel_and_input_cleanup(sessionmaker):
    await fund_host(1)
    packet = await open_phrase(shares=1, units=1)
    await red_packets.bind_message(packet.id, 10)
    assert await claim(packet, 55, 11)
    red_packets._active_phrases.cache_clear()
    await red_packets.restore_passphrases()
    bot = SimpleNamespace(delete_message=AsyncMock(), delete_messages=AsyncMock(), edit_message_text=AsyncMock())
    scheduler = GiveawayScheduler(bot)
    await scheduler.restore_from_db()
    jobs = scheduler._scheduler.get_jobs()
    assert {job.kwargs["message_id"] for job in jobs} == {1, 11}
    for job in jobs:
        await job.func(**job.kwargs)
    await red_packets.sweep(bot)
    assert [call.kwargs["message_id"] for call in bot.delete_message.await_args_list] == [
        job.kwargs["message_id"] for job in jobs
    ]
    assert "已领完" in bot.edit_message_text.await_args.kwargs["text"]
    assert red_packets.match_passphrase(GROUP_ID, 12, PHRASE) is None
    async with sessionmaker() as s:
        assert await points.balance(s, 55) == 1
        assert await s.scalar(select(func.count()).select_from(ScheduledGroupDeletion)) == 0


async def test_passphrase_validation_and_failed_post_refunds(sessionmaker):
    await fund_host(100_000)
    for phrase in ("签到", "抢劫", "积分", "积分排行榜", "黑白2", "打赏 1", "红包 2", "口令", "/start",
                   " ", "字" * 65, "跨\n行"):
        with pytest.raises(points.RuleError):
            await red_packets.open_packet(GROUP_ID, 1, HOST, "发起人", 100, passphrase=phrase, shares=1)
    for shares, units in [(0, 5), (31, 31), (30, 29), (1, 100_001)]:
        with pytest.raises(points.RuleError):
            await open_phrase(shares=shares, units=units)
    packet = await open_phrase(shares=30, units=100_000)
    assert len(packet.amounts) == 30 and sum(packet.amounts) == 100_000 and min(packet.amounts) >= 1
    await red_packets.cancel_unpublished(packet.id)
    ordinary = await red_packets.open_packet(GROUP_ID, 2, HOST, "发起人", 10)
    with pytest.raises(points.RuleError, match="本群已有红包"):
        await open_phrase(command_id=3, shares=1, units=1)
    await red_packets.cancel_unpublished(ordinary.id)
    async with Bot("777000:fake-token") as bot:
        dp = build_dispatcher(bot)
        dp["scheduler"] = GiveawayScheduler(bot)
        bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
        bot.session.make_request = AsyncMock(side_effect=TelegramForbiddenError(SendMessage(chat_id=GROUP_ID, text="x"),
                                                                                "Forbidden"))
        msg = Message(chat=Chat(id=GROUP_ID, type="supergroup"), date=datetime.now(UTC),
                      from_user=User(id=HOST, first_name="发起人", is_bot=False), message_id=4, text=f"口令 1 1 {PHRASE}")
        await dp.feed_update(bot, Update(update_id=4, message=msg))
    assert red_packets.match_passphrase(GROUP_ID, 10, PHRASE) is None
    async with sessionmaker() as s:
        assert await points.balance(s, HOST) == 100_000
        assert (await s.scalar(select(PointsRedPacket).where(PointsRedPacket.command_id == 4))).closed == "failed"


async def test_upgrade_preserves_live_button_packet(sessionmaker):
    await fund_host()
    ordinary = await red_packets.open_packet(GROUP_ID, 1, HOST, "发起人", 50)
    await red_packets.bind_message(ordinary.id, 9)
    async with base.get_engine().begin() as conn:
        await conn.exec_driver_sql("ALTER TABLE points_red_packets DROP COLUMN passphrase")
        await base._apply_lightweight_migrations(conn)
        await base._apply_lightweight_migrations(conn)
    await red_packets.restore_passphrases()
    async with sessionmaker() as s:
        row = await s.get(PointsRedPacket, ordinary.id)
        assert row.passphrase is None and row.amounts == ordinary.amounts
        assert red_packets.render(row)[1] is not None
