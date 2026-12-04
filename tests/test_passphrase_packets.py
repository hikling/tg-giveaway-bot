import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import (
    DeleteMessage,
    DeleteMessages,
    EditMessageCaption,
    EditMessageText,
    SendMessage,
    SendPhoto,
)
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import func, select

from bot.db import base
from bot.db.models import PointsEntry, PointsRedPacket, ScheduledGroupDeletion
from bot.db.repo import ban_user
from bot.main import build_dispatcher
from bot.service_scope import GROUP_ID
from bot.services import points, red_packets
from bot.services.scheduler import GiveawayScheduler
from bot.utils.esc import telegram_text_length

PHRASE = "今晚  吃 <火锅>"
HOST = 123


async def fund_host(units=200):
    async with points.write() as session:
        await points.change(session, HOST, units, "initial", "测试")


async def fund_players(users, units=1):
    async with points.write() as session:
        for uid in users:
            await points.change(session, uid, units, f"initial:{uid}", "测试")


async def open_phrase(*, shares=5, units=200, command_id=1):
    return await red_packets.open_packet(GROUP_ID, command_id, HOST, "小林", units, passphrase=PHRASE, shares=shares)


async def claim(packet, user, mid):
    return await red_packets.claim_by_phrase(packet.id, GROUP_ID, mid, PHRASE, user, f"群友{user}")


@pytest.mark.parametrize(("shares", "mines"), [(2, 1), (10, 1), (11, 2), (20, 2), (21, 3), (30, 3)])
async def test_mine_counts_at_tier_boundaries(sessionmaker, shares, mines):
    await fund_host()
    packet = await open_phrase(shares=shares)
    assert len(packet.amounts) == shares and packet.amounts.count(0) == mines
    rewards = [amount for amount in packet.amounts if amount > 0]
    assert len(rewards) == shares - mines and sum(rewards) == 200
    assert f"{shares - mines} 份奖励 · {mines} 个雷包" in red_packets.render(packet)[0]


@pytest.mark.parametrize(("balance", "pick_max", "expected"), [
    (1, True, 0), (2, True, 0), (3, True, 0), (4, True, 1), (7, True, 1),
    (8, True, 2), (100, True, 25), (100, False, 1),
])
async def test_passphrase_mine_uses_quarter_of_live_balance_only_once(sessionmaker, monkeypatch, balance, pick_max, expected):
    await fund_host(23)
    await fund_players([50], 100)
    monkeypatch.setattr(red_packets.secrets, "randbelow", lambda limit: 0)
    packet = await open_phrase(shares=2, units=23)
    await red_packets.bind_message(packet.id, 10)
    assert packet.balance_based_mines and packet.amounts == [0, 23]
    if balance < 100:
        async with points.write() as s:
            await points.change(s, 50, balance - 100, "spent", "测试")
    monkeypatch.setattr(red_packets.secrets, "randbelow", lambda limit: limit - 1 if pick_max else 0)
    assert all(await asyncio.gather(*(claim(packet, 50, mid) for mid in range(11, 19))))
    assert await claim(packet, 51, 19)  # The balance requirement also applies to a remaining reward.
    async with sessionmaker() as s:
        row = await s.get(PointsRedPacket, packet.id)
        assert row.closed is None and len(row.claims) == 1
        assert row.claims[0]["units"] == -expected and row.claims[0]["slot"] == 0
        entry = await s.get(PointsEntry, f"red-packet:{packet.id}:grab:0")
        if expected:
            assert entry.units == -expected and entry.reason == "红包踩雷回收"
        else:
            text, _ = red_packets.render(row)
            assert "💥 踩雷 扣 0 分" in text and "+0 分" not in text
            assert entry is None
        assert await points.balance(s, 50) == balance - expected
        assert await points.balance(s, HOST) == 0
        assert red_packets.unclaimed_units(row) == 23
    await fund_players([51])
    assert await claim(packet, 51, 20)
    async with sessionmaker() as s:
        assert (await s.get(PointsRedPacket, packet.id)).closed == "full"
        assert await points.balance(s, 51) == 24


async def test_concurrent_claims_conserve_points_and_cleanup_only_live_inputs(sessionmaker):
    await fund_host()
    players = range(200, 240)
    await fund_players([65, 66, *players], units=4)
    packet = await open_phrase(shares=21)
    assert sum(packet.amounts) == 200 and packet.amounts.count(0) == 3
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
    assert await claim(packet, 67, 20)  # Empty wallet: clean up the phrase without using a slot.
    results = await asyncio.gather(*(claim(packet, uid, uid) for uid in players))
    assert results.count(True) == 20
    accepted = {uid for uid, ok in zip(players, results, strict=True) if ok}
    assert red_packets.match_passphrase(GROUP_ID, 241, PHRASE) is None
    assert not await claim(packet, 250, 250)
    async with sessionmaker() as s:
        row = await s.get(PointsRedPacket, packet.id)
        claimants = {c["user_id"] for c in row.claims}
        assert row.closed == "full" and len(claimants) == len(row.claims) == 21
        assert claimants == {66, *accepted}
        assert sum(c["units"] for c in row.claims if c["units"] > 0) == 200
        assert [c["units"] for c in row.claims if c["units"] < 0] == [-1, -1, -1]
        for c in row.claims:
            assert await points.balance(s, c["user_id"]) == 4 + c["units"]
        assert await points.balance(s, HOST) == await points.balance(s, 67) == 0
        assert await points.balance(s, 65) == 4
        payouts = await s.scalars(select(PointsEntry).where(PointsEntry.key.like(f"red-packet:{packet.id}:grab:%")))
        records = {entry.user_id: (entry.units, entry.reason) for entry in payouts}
        assert records == {c["user_id"]: (c["units"], "红包踩雷回收" if c["units"] < 0 else "抢红包") for c in row.claims}
        queued = set(await s.scalars(select(ScheduledGroupDeletion.message_id)))
        assert queued == {1, *range(11, 21), *accepted}
        text, keyboard = red_packets.render(row)
        assert keyboard is None and "已领 21/21" in text
        ranked = sorted(row.claims, key=lambda c: c["units"], reverse=True)
        results = text.split("🏆 红包已领完 · 领取排行\n")[1].splitlines()
        assert [line.split("　")[0] for line in results] == [
            f"{place}. {c['name']}" for place, c in enumerate(ranked, 1)
        ]
        assert "18 份奖励 · 3 个雷包" in text and text.count("💥 踩雷 -0.1 分") == 3


def test_passphrase_ranks_only_at_close_and_preserves_claim_history():
    # The three mine slots have nominal value zero but three different settled payouts.
    amounts = [0, 12, 0, 12, 0, 31] + [1] * 15
    payouts = [("扣三", -3), ("先领<&>", 12), ("免扣", 0), ("后领", 12), ("扣一", -1), ("最高", 31)]
    packet = PointsRedPacket(
        sender_id=HOST, sender_name="小林", passphrase="A</blockquote> & B", amounts=amounts,
        claims=[{"slot": slot, "name": name, "units": units, "user_id": 100 + slot}
                for slot, (name, units) in enumerate(payouts)],
    )
    active, _ = red_packets.render(packet)
    assert "<blockquote><b>A&lt;/blockquote&gt; &amp; B</b></blockquote>" in active
    assert active.count("<blockquote>") == active.count("</blockquote>") == 1
    assert [line for line in active.splitlines() if line.startswith("• ")] == [
        "• 扣三　💥 踩雷 -0.3 分", "• 先领&lt;&amp;&gt;　+1.2 分", "• 免扣　💥 踩雷 扣 0 分",
        "• 后领　+1.2 分", "• 扣一　💥 踩雷 -0.1 分", "• 最高　+3.1 分",
    ]
    assert "领取记录" in active and "领取排行" not in active

    packet.closed = "expired"
    ended, _ = red_packets.render(packet)
    assert "领取排行" in ended and "已过期，剩余 1.5 积分已退回。" in ended
    assert [line for line in ended.splitlines() if line[:1].isdigit()] == [
        "1. 最高　+3.1 分", "2. 先领&lt;&amp;&gt;　+1.2 分", "3. 后领　+1.2 分", "4. 免扣　💥 踩雷 扣 0 分",
        "5. 扣一　💥 踩雷 -0.1 分", "6. 扣三　💥 踩雷 -0.3 分",
    ]
    assert [(c["name"], c["units"]) for c in packet.claims] == payouts


def test_expired_unclaimed_passphrase_shows_refund_without_empty_ranking():
    packet = PointsRedPacket(sender_id=HOST, sender_name="小林", passphrase=PHRASE,
                             amounts=[10, 0], claims=[], closed="expired")
    text, keyboard = red_packets.render(packet)
    assert "领取排行" not in text and "领取记录" not in text
    assert keyboard is None and "已过期，剩余 1 积分已退回。" in text


@pytest.mark.parametrize("closed", [None, "full", "expired"])
def test_photo_caption_fits_every_claim_with_long_names(closed):
    count = 30 if closed == "full" else 29
    amounts = [0] * 3 + [3700] * 27
    packet = PointsRedPacket(
        sender_id=HOST, sender_name="🧧" * 64, passphrase="🎁" * 64, amounts=amounts, closed=closed,
        balance_based_mines=True,
        claims=[{"slot": i, "name": f"{i:02}<&" + "🎉" * 44, "user_id": i + 1,
                 "units": amount or -(2**61)} for i, amount in enumerate(amounts[:count])],
    )
    text, markup = red_packets.render(packet, photo=True)
    assert markup is None and telegram_text_length(text) <= 1024
    assert packet.passphrase in text and text.count("💥 踩雷") == 3
    for i in range(count):
        assert f'tg://user?id={i + 1}">' in text and f"{i:02}" in text
    assert len([s for s in text.splitlines() if "　" in s]) == count


@pytest.mark.parametrize("text_only", [False, True])
async def test_exact_phrase_routing_membership_panel_and_post_completion_chat(sessionmaker, monkeypatch, text_only):
    await fund_host(4)
    await fund_players([51, 53, 54])
    monkeypatch.setattr(red_packets.secrets, "randbelow", lambda limit: limit - 1)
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
            if isinstance(method, SendPhoto) and text_only:
                raise TelegramBadRequest(method, "CHAT_SEND_PHOTOS_FORBIDDEN")
            if isinstance(method, (SendPhoto, SendMessage)):
                visible.set()
                await release.wait()
                return Message(chat=chat, date=datetime.now(UTC), message_id=10)
            return True

        bot.session.make_request = telegram

        async def send(uid, mid, text=None, **kwargs):
            msg = Message(chat=chat, date=datetime.now(UTC), from_user=User(id=uid, is_bot=False, first_name="<甲>"),
                          message_id=mid, text=text, **kwargs)
            await dp.feed_update(bot, Update(update_id=mid, message=msg))

        opening = asyncio.create_task(send(HOST, 1, f"口令 0.4 2 {PHRASE}", is_topic_message=True, message_thread_id=4))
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
        await send(52, 16, PHRASE)  # Empty wallet, with the mine still outstanding.
        await send(51, 17, PHRASE)
        role.status = "left"
        await send(53, 18, PHRASE)
        role.status = "member"
        await red_packets.sweep(bot)
        await send(54, 19, PHRASE)
        await red_packets.sweep(bot)
        bot.get_chat_member.reset_mock()
        await send(55, 20, PHRASE)
        bot.get_chat_member.assert_not_awaited()
        sends = [m for m in seen if isinstance(m, SendMessage if text_only else SendPhoto)]
        assert len(sends) == 1 and sends[0].reply_markup is None and sends[0].message_thread_id == 4
        edits = [m for m in seen if isinstance(m, EditMessageText if text_only else EditMessageCaption)]
        assert [m.message_id for m in edits] == [10, 10]
        panels = [m.text if text_only else m.caption for m in [*sends, *edits]]
        for text in panels:
            assert "<blockquote><b>今晚  吃 &lt;火锅&gt;</b></blockquote>" in text
            assert text.count("<blockquote>") == text.count("</blockquote>") == 1
            assert "1 份奖励 · 1 个雷包" in text
        assert all(m.reply_markup is None for m in edits)
        assert "余额至少 0.1 分" in panels[0] and "25%" in panels[0]
        assert "已领 1/2" in panels[1] and "&lt;甲&gt;　+0.4 分" in panels[1]
        assert "&lt;甲&gt;　💥 踩雷 扣 0 分" in panels[2] and "已领完" in panels[2]
        deleted = {m.message_id for m in seen if isinstance(m, DeleteMessage)}
        for method in seen:
            if isinstance(method, DeleteMessages):
                deleted.update(method.message_ids)
        assert deleted == {1, 11, 16, 17, 19}
        async with sessionmaker() as s:
            assert await points.balance(s, 51) == 5 and await points.balance(s, 54) == 1
            assert await points.balance(s, 52) == 0 and await points.balance(s, 53) == 1
            assert await s.scalar(select(func.count()).select_from(ScheduledGroupDeletion)) == 0


async def test_restore_expiry_and_reuse_of_same_phrase(sessionmaker, monkeypatch):
    await fund_host(204)
    await fund_players([50, 51, 52], units=4)
    monkeypatch.setattr(red_packets.secrets, "randbelow", lambda limit: min(1, limit - 1))
    packet = await open_phrase()
    assert packet.amounts[0] > 0 and packet.amounts[1] == 0
    await red_packets.bind_message(packet.id, 9)
    assert await claim(packet, 50, 10)
    red_packets._active_phrases.cache_clear()
    assert red_packets.match_passphrase(GROUP_ID, 11, PHRASE) is None
    await red_packets.restore_passphrases()
    assert red_packets.match_passphrase(GROUP_ID, 11, PHRASE) == packet.id
    assert await claim(packet, 51, 11)
    async with points.write() as s:
        (await s.get(PointsRedPacket, packet.id)).expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert not await claim(packet, 52, 12)
    edits = SimpleNamespace(edit_message_text=AsyncMock())
    await red_packets.sweep(edits)
    await red_packets.sweep(edits)
    edits.edit_message_text.assert_awaited_once()
    assert "已退回" in edits.edit_message_text.await_args.kwargs["text"]
    async with sessionmaker() as s:
        assert await points.balance(s, HOST) == 204 - packet.amounts[0]
        assert await points.balance(s, 51) == 3
        refund = await s.get(PointsEntry, f"red-packet:{packet.id}:refund")
        assert refund.units == 200 - packet.amounts[0]
    replacement = await open_phrase(command_id=15, units=4, shares=2)
    await red_packets.bind_message(replacement.id, 16)
    assert not await claim(replacement, 52, 11)
    assert not await claim(packet, 53, 17)
    assert red_packets.match_passphrase(GROUP_ID, 17, PHRASE) == replacement.id
    assert await claim(replacement, 52, 17)
    assert await claim(replacement, 50, 18)
    await red_packets.restore_passphrases()
    assert red_packets.match_passphrase(GROUP_ID, 19, PHRASE) is None


async def test_restart_after_last_mine_restores_panel_and_input_cleanup(sessionmaker, monkeypatch):
    await fund_host(4)
    await fund_players([55, 56])
    monkeypatch.setattr(red_packets.secrets, "randbelow", lambda limit: limit - 1)
    packet = await open_phrase(shares=2, units=4)
    await red_packets.bind_message(packet.id, 10)
    assert await claim(packet, 55, 11)
    assert await claim(packet, 56, 12)
    red_packets._active_phrases.cache_clear()
    await red_packets.restore_passphrases()
    bot = SimpleNamespace(delete_message=AsyncMock(), delete_messages=AsyncMock(), edit_message_text=AsyncMock())
    scheduler = GiveawayScheduler(bot)
    await scheduler.restore_from_db()
    jobs = scheduler._scheduler.get_jobs()
    assert {job.kwargs["message_id"] for job in jobs} == {1, 11, 12}
    for job in jobs:
        await job.func(**job.kwargs)
    await red_packets.sweep(bot)
    assert [call.kwargs["message_id"] for call in bot.delete_message.await_args_list] == [
        job.kwargs["message_id"] for job in jobs
    ]
    assert "已领完" in bot.edit_message_text.await_args.kwargs["text"]
    assert "💥 踩雷 扣 0 分" in bot.edit_message_text.await_args.kwargs["text"]
    assert red_packets.match_passphrase(GROUP_ID, 13, PHRASE) is None
    async with sessionmaker() as s:
        assert await points.balance(s, 55) == 5
        assert await points.balance(s, 56) == 1
        assert await s.get(PointsEntry, f"red-packet:{packet.id}:grab:1") is None
        assert await s.scalar(select(func.count()).select_from(ScheduledGroupDeletion)) == 0


async def test_passphrase_validation_and_failed_post_refunds(sessionmaker):
    await fund_host(100_000)
    for phrase in ("签到", "抢劫", "积分", "积分排行榜", "黑白2", "打赏 1", "红包 2", "口令", "/start",
                   " ", "字" * 65, "跨\n行"):
        with pytest.raises(points.RuleError):
            await red_packets.open_packet(GROUP_ID, 1, HOST, "发起人", 100, passphrase=phrase, shares=2)
    for shares, units in [(0, 5), (1, 100), (31, 31), (30, 29), (2, 100_001), (2, 2), (3, 3)]:
        with pytest.raises(points.RuleError):
            await open_phrase(shares=shares, units=units)
    packet = await open_phrase(shares=30, units=100_000)
    assert len(packet.amounts) == 30 and sum(packet.amounts) == 100_000 and packet.amounts.count(0) == 3
    await red_packets.cancel_unpublished(packet.id)
    ordinary = await red_packets.open_packet(GROUP_ID, 2, HOST, "发起人", 10)
    with pytest.raises(points.RuleError, match="本群已有红包"):
        await open_phrase(command_id=3, shares=2, units=4)
    await red_packets.cancel_unpublished(ordinary.id)
    async with Bot("777000:fake-token") as bot:
        dp = build_dispatcher(bot)
        dp["scheduler"] = GiveawayScheduler(bot)
        bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
        bot.session.make_request = AsyncMock(side_effect=TelegramForbiddenError(SendMessage(chat_id=GROUP_ID, text="x"),
                                                                                "Forbidden"))
        msg = Message(chat=Chat(id=GROUP_ID, type="supergroup"), date=datetime.now(UTC),
                      from_user=User(id=HOST, first_name="发起人", is_bot=False), message_id=4, text=f"口令 1 2 {PHRASE}")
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
        await conn.exec_driver_sql("ALTER TABLE points_red_packets DROP COLUMN photo_panel")
        await base._apply_lightweight_migrations(conn)
        await base._apply_lightweight_migrations(conn)
    await red_packets.restore_passphrases()
    async with sessionmaker() as s:
        row = await s.get(PointsRedPacket, ordinary.id)
        assert row.passphrase is None and row.amounts == ordinary.amounts and not row.photo_panel
        assert red_packets.render(row)[1] is not None


@pytest.mark.parametrize(("balance", "deduction"), [(2, 0), (7, 1), (100, 6)])
async def test_upgrade_of_live_passphrase_enforces_both_caps(sessionmaker, monkeypatch, balance, deduction):
    await fund_host(23)
    await fund_players([50], units=balance)
    monkeypatch.setattr(red_packets.secrets, "randbelow", lambda limit: 0)
    packet = await open_phrase(shares=2, units=23)
    await red_packets.bind_message(packet.id, 10)
    async with base.get_engine().begin() as conn:
        await conn.exec_driver_sql("ALTER TABLE points_red_packets DROP COLUMN balance_based_mines")
        await base._apply_lightweight_migrations(conn)
    red_packets._active_phrases.cache_clear()
    await red_packets.restore_passphrases()
    bot = SimpleNamespace(edit_message_text=AsyncMock())
    await red_packets.sweep(bot)
    bot.edit_message_text.assert_awaited_once()
    panel = bot.edit_message_text.await_args.kwargs["text"]
    assert "25%" in panel and "最多扣 0.6 分" in panel
    async with base.get_engine().begin() as conn:
        await base._apply_lightweight_migrations(conn)
    await red_packets.sweep(bot)
    bot.edit_message_text.assert_awaited_once()
    monkeypatch.setattr(red_packets.secrets, "randbelow", lambda limit: limit - 1)
    assert await claim(packet, 50, 11)
    async with sessionmaker() as s:
        row = await s.get(PointsRedPacket, packet.id)
        assert not row.balance_based_mines and row.claims[0]["units"] == -deduction
        assert await points.balance(s, 50) == balance - deduction


async def test_pre_upgrade_single_share_passphrase_keeps_its_promised_payout(sessionmaker):
    await fund_host(1)
    async with points.write() as session:
        old = PointsRedPacket(chat_id=GROUP_ID, command_id=1, message_id=10, sender_id=HOST, sender_name="小林",
                              passphrase=PHRASE, amounts=[1], expires_at=datetime.now(UTC) + timedelta(minutes=8))
        session.add(old)
        await session.flush()
        await points.change(session, HOST, -1, f"red-packet:{old.id}:open", "发红包")
    assert await open_phrase(command_id=old.command_id, units=1, shares=1) is None
    await red_packets.restore_passphrases()
    assert red_packets.match_passphrase(GROUP_ID, 11, PHRASE) == old.id
    text, keyboard = red_packets.render(old)
    assert keyboard is None and "雷包" not in text and "余额至少" not in text
    assert await claim(old, 55, 11)
    async with sessionmaker() as s:
        row = await s.get(PointsRedPacket, old.id)
        assert row.closed == "full" and row.claims[0]["units"] == 1
        assert await points.balance(s, 55) == 1
