import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageCaption,
    EditMessageText,
    GetChatAdministrators,
    GetChatMember,
    SendMessage,
    SendPhoto,
)
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from bot.db.models import PointsEntry, PointsRedPacket
from bot.db.repo import ban_user
from bot.handlers import build_router
from bot.services import points, red_packets
from bot.services.scheduler import GiveawayScheduler

GROUP = Chat(id=-10040001, type="supergroup")
HOST = User(id=11, is_bot=False, first_name="发起人")
GUEST = User(id=12, is_bot=False, first_name="领红包")


async def fund_host():
    async with points.write() as session:
        await points.change(session, HOST.id, 200, "opening:host", "测试")


async def fund_players(user_ids, units):
    async with points.write() as session:
        for uid in user_ids:
            await points.change(session, uid, units, f"opening:{uid}", "测试")


@pytest.mark.parametrize("rate_limited", [False, True])
async def test_contended_button_shares_neither_network_calls_nor_failed_claims(sessionmaker, monkeypatch, rate_limited):
    clock = 100.0
    monkeypatch.setattr("bot.handlers.red_packets.monotonic", lambda: clock)
    await fund_host()
    await fund_players([20, 21, 23], 10)
    async with sessionmaker.begin() as session:
        await ban_user(session, 23)
    packet = await red_packets.open_packet(GROUP.id, 1, HOST.id, HOST.full_name, 90)
    await red_packets.bind_message(packet.id, 20)
    slot = next(i for i, amount in enumerate(packet.amounts) if amount)
    started, finish = asyncio.Event(), asyncio.Event()
    async with Bot("777000:fake-token") as bot:
        posted = Message(chat=GROUP, date=datetime.now(UTC), message_id=20,
                         from_user=User(id=bot.id, is_bot=True, first_name="机器人"))
        checks = 0

        async def telegram(_bot, method, timeout=None):
            nonlocal checks
            if isinstance(method, GetChatMember):
                checks += 1
                if checks == 1:
                    started.set()
                    await finish.wait()
                    if rate_limited:
                        raise TelegramRetryAfter(method, "Busy", retry_after=45)
                    raise TimeoutError
                return SimpleNamespace(status="member")
            assert isinstance(method, AnswerCallbackQuery)
            return True

        bot.session.make_request = telegram
        dp = Dispatcher()
        dp.include_router(build_router())

        async def click(uid, number, which):
            query = CallbackQuery(id=str(number), data=red_packets.RedPacketButton(
                packet_id=packet.id, slot=which).pack(), chat_instance="test", message=posted,
                from_user=User(id=uid, first_name=str(uid), is_bot=False))
            await dp.feed_update(bot, Update(update_id=number, callback_query=query))

        await click(22, 30, slot)
        await click(23, 31, slot)
        assert checks == 0
        first = asyncio.create_task(click(20, 1, slot))
        try:
            await asyncio.wait_for(started.wait(), 2)
            await asyncio.gather(*(click(21, i, slot) for i in range(2, 22)),
                                 click(20, 22, (slot + 1) % 9))
            assert checks == 1
        finally:
            finish.set()
            await first
        if rate_limited:
            clock += 44.99
            await click(21, 26, slot)
            assert checks == 1
            clock = 145.0
        await click(21, 23, slot)
        await click(20, 24, slot)
        await click(21, 25, (slot + 1) % 9)
        assert checks == 2
        async with sessionmaker() as session:
            live = await session.get(PointsRedPacket, packet.id)
            assert [claim["user_id"] for claim in live.claims] == [21]
            assert await points.balance(session, 21) == 10 + packet.amounts[slot]


async def test_red_packet_revisions_respect_flood_wait_during_another_claim(sessionmaker):
    await fund_host()
    await fund_players([20, 21], 10)
    packet = await red_packets.open_packet(GROUP.id, 1, HOST.id, HOST.full_name, 90)
    await red_packets.bind_message(packet.id, 20)
    await red_packets.grab(packet.id, GROUP.id, 20, 0, 20, "甲")

    async def edit(**kwargs):
        await red_packets.grab(packet.id, GROUP.id, 20, 1, 21, "乙")
        raise TelegramRetryAfter(EditMessageText(text="红包"), "Busy", retry_after=45)

    bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=edit))
    now = datetime.now(UTC)
    await red_packets.sweep(bot)
    await red_packets.sweep(bot)
    bot.edit_message_text.assert_awaited_once()
    async with sessionmaker() as session:
        current = await session.get(PointsRedPacket, packet.id)
        assert len(current.claims) == 2 and current.refresh_after >= now + timedelta(seconds=45)


async def test_red_packet_concurrent_claims_charge_and_credit_exactly_once(sessionmaker):
    await fund_host()
    await fund_players(range(20, 28), 1)
    packets = await asyncio.gather(*(
        red_packets.open_packet(GROUP.id, 1, HOST.id, HOST.full_name, 145) for _ in range(3)
    ))
    (packet,) = [item for item in packets if item is not None]
    await red_packets.bind_message(packet.id, 20)
    assert len(packet.amounts) == 9 and sum(packet.amounts) == 145
    assert packet.amounts.count(0) == 1 and min(packet.amounts) == 0
    slot = next(i for i, amount in enumerate(packet.amounts) if amount > 0)
    another_slot = (slot + 1) % 9

    with pytest.raises(points.RuleError, match="原消息"):
        await red_packets.grab(packet.id, GROUP.id, 21, 0, GUEST.id, GUEST.full_name)
    with pytest.raises(points.RuleError, match="不能领取"):
        await red_packets.grab(packet.id, GROUP.id, 20, 0, HOST.id, HOST.full_name)

    results = await asyncio.gather(*(
        red_packets.grab(packet.id, GROUP.id, 20, slot, uid, str(uid)) for uid in range(20, 28)
    ), return_exceptions=True)
    assert [result for result in results if isinstance(result, int)] == [packet.amounts[slot]]
    winner = results.index(packet.amounts[slot]) + 20
    with pytest.raises(points.RuleError, match="已抢过"):
        await red_packets.grab(packet.id, GROUP.id, 20, another_slot, winner, str(winner))
    async with points.write() as session:
        live = await session.get(PointsRedPacket, packet.id)
        live.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    with pytest.raises(points.RuleError, match="已结束"):
        await red_packets.grab(packet.id, GROUP.id, 20, 1, GUEST.id, GUEST.full_name)

    bot = SimpleNamespace(edit_message_text=AsyncMock())
    await asyncio.gather(red_packets.sweep(bot), red_packets.sweep(bot))
    bot.edit_message_text.assert_awaited_once()
    assert "已过期" in bot.edit_message_text.await_args.kwargs["text"]
    assert bot.edit_message_text.await_args.kwargs["reply_markup"] is None
    async with sessionmaker() as session:
        assert await points.balance(session, HOST.id) == 200 - packet.amounts[slot]
        assert await points.balance(session, winner) == 1 + packet.amounts[slot]


async def test_full_packet_ranks_signed_payouts_and_retries_throttled_edit(sessionmaker, monkeypatch):
    await fund_host()
    await fund_players(range(20, 29), 100)
    packet = await red_packets.open_packet(GROUP.id, 1, HOST.id, HOST.full_name, 90)
    await red_packets.bind_message(packet.id, 20)
    monkeypatch.setattr(red_packets.secrets, "randbelow", lambda limit: limit - 1)
    payouts = await asyncio.gather(*(
        red_packets.grab(packet.id, GROUP.id, 20, slot, 20 + slot, str(slot))
        for slot in range(9)
    ))
    assert sum(amount for amount in payouts if amount > 0) == 90
    assert [amount for amount in payouts if amount < 0] == [-27]

    retry = TelegramRetryAfter(EditMessageText(text="红包"), "Flood control", retry_after=25)
    bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=[retry, True]))
    await red_packets.refresh(bot, packet.id)
    await red_packets.sweep(bot)
    bot.edit_message_text.assert_awaited_once()
    async with points.write() as session:
        row = await session.get(PointsRedPacket, packet.id)
        assert row.closed == "full"
        row.refresh_after = datetime.now(UTC) - timedelta(seconds=1)
    await red_packets.sweep(bot)
    assert bot.edit_message_text.await_count == 2
    text = bot.edit_message_text.await_args.kwargs["text"]
    assert "红包已抢完 · 领取排行" in text
    places = text.split("领取排行\n")[1].splitlines()
    assert len(places) == 9
    assert [line.split()[2] for line in places] == [
        ("+" if amount > 0 else "") + points.fmt(amount) for amount in sorted(payouts, reverse=True)
    ]
    mine = packet.amounts.index(0)
    assert places[-1] == f"9. {mine} -2.7 分 💥 踩雷"
    assert bot.edit_message_text.await_args.kwargs["reply_markup"] is None
    async with sessionmaker() as session:
        assert await points.balance(session, HOST.id) == 110
        for slot, amount in enumerate(payouts):
            assert await points.balance(session, 20 + slot) == 100 + amount
    assert await red_packets.open_packet(GROUP.id, 2, HOST.id, HOST.full_name, 90) is not None


@pytest.mark.parametrize("send_fails", [False, True])
async def test_group_photo_posts_nine_buttons_and_admin_stop_returns_remaining(sessionmaker, send_fails, monkeypatch):
    await fund_host()
    mine_player = User(id=13, is_bot=False, first_name="踩雷人")
    await fund_players([GUEST.id, mine_player.id], 6)
    monkeypatch.setattr(red_packets.secrets, "randbelow", lambda limit: limit - 1)
    async with Bot("777000:fake-token") as bot:
        scheduler = GiveawayScheduler(bot)
        dispatcher = Dispatcher(scheduler=scheduler)
        dispatcher.include_router(build_router())
        now = datetime.now(UTC)
        author = User(id=bot.id, is_bot=True, first_name="机器人")
        posted = Message(message_id=20, chat=GROUP, date=now, from_user=author)
        attempts = 0
        role = "member"

        async def telegram(_bot, method, timeout=None):
            nonlocal attempts
            if isinstance(method, (SendPhoto, SendMessage)):
                attempts += 1
                if send_fails and attempts == 1:
                    raise TelegramForbiddenError(method, "Forbidden")
                return posted
            if isinstance(method, GetChatMember):
                return SimpleNamespace(status=role)
            return True

        bot.session.make_request = calls = AsyncMock(side_effect=telegram)
        await dispatcher.feed_update(bot, Update(update_id=1, message=Message(
            message_id=1, chat=GROUP, from_user=HOST, date=now,
            text="红包 20" if send_fails else "红包 20积分 春日 <平安> & 好运🌸",
        )))
        opened = calls.await_args_list[0].args[1]
        assert isinstance(opened, SendPhoto)
        keyboard = opened.reply_markup.inline_keyboard
        assert [len(row) for row in keyboard] == [3, 3, 3, 1]
        assert [b.text for row in keyboard[:3] for b in row] == [f"🧧 {i}" for i in range(1, 10)]
        assert "1 个雷包" in opened.caption and "最高扣 6 分" in opened.caption
        if send_fails:
            assert "积分已退回" in calls.await_args.args[1].text
        else:
            assert "送来祝福红包" in opened.caption and "春日 &lt;平安&gt; &amp; 好运🌸" in opened.caption
            posted = posted.model_copy(update={"reply_markup": opened.reply_markup})

            async def click(button, update_id, actor=GUEST):
                await dispatcher.feed_update(bot, Update(update_id=update_id, callback_query=CallbackQuery(
                    id=str(update_id), from_user=actor, chat_instance="group", message=posted,
                    data=button.callback_data,
                )))

            await click(keyboard[3][0], 2)
            refused = calls.await_args.args[1]
            assert isinstance(refused, AnswerCallbackQuery) and "只有本群管理员" in refused.text
            await click(keyboard[0][0], 3)
            assert isinstance(calls.await_args.args[1], AnswerCallbackQuery)
            await red_packets.sweep(bot)
            edited = calls.await_args.args[1]
            assert isinstance(edited, EditMessageCaption) and "余位：8/9" in edited.caption
            assert "春日 &lt;平安&gt; &amp; 好运🌸" in edited.caption
            assert edited.reply_markup.inline_keyboard[0][0].text.startswith("✅")
            await click(keyboard[2][2], 4, mine_player)
            mine_alert = calls.await_args.args[1]
            assert isinstance(mine_alert, AnswerCallbackQuery) and "系统已回收 0.6 积分" in mine_alert.text
            await red_packets.sweep(bot)
            mine_edit = calls.await_args.args[1]
            assert "踩雷人 -0.6 分" in mine_edit.caption
            assert mine_edit.reply_markup.inline_keyboard[2][2].text == "💥 9"
            role = "administrator"
            await click(keyboard[3][0], 5)
            await red_packets.sweep(bot)
            closed = calls.await_args.args[1]
            assert isinstance(closed, EditMessageCaption) and closed.reply_markup is None
            assert "已终止" in closed.caption
            assert "春日 &lt;平安&gt; &amp; 好运🌸" in closed.caption
    async with sessionmaker() as session:
        balance = await points.balance(session, GUEST.id)
        assert (balance == 6) == send_fails
        assert await points.balance(session, HOST.id) + balance == 206
        assert await points.balance(session, mine_player.id) == (6 if send_fails else 0)
    if send_fails:
        assert await red_packets.open_packet(GROUP.id, 2, HOST.id, HOST.full_name, 200) is not None


async def test_concurrent_senders_can_open_only_one_packet_per_group(sessionmaker):
    await fund_players([HOST.id, GUEST.id], 200)
    with pytest.raises(points.RuleError, match="160"):
        await red_packets.open_packet(GROUP.id, 7, HOST.id, HOST.full_name, 90, "祝" * 161)
    async with sessionmaker() as s:
        assert await points.balance(s, HOST.id) == 200
    with pytest.raises(points.RuleError, match="积分不足"):
        await red_packets.open_packet(GROUP.id, 8, 99, "未扣款", 90)
    results = await asyncio.gather(
        red_packets.open_packet(GROUP.id, 1, HOST.id, HOST.full_name, 90),
        red_packets.open_packet(GROUP.id, 2, GUEST.id, GUEST.full_name, 90),
        return_exceptions=True,
    )
    (opened,) = [result for result in results if isinstance(result, PointsRedPacket)]
    (rejected,) = [result for result in results if isinstance(result, points.RuleError)]
    assert "本群已有红包" in str(rejected)
    other_sender = GUEST.id if opened.sender_id == HOST.id else HOST.id
    async with sessionmaker() as session:
        assert await points.balance(session, opened.sender_id) == 110
        assert await points.balance(session, other_sender) == 200
    assert await red_packets.open_packet(GROUP.id, opened.command_id, opened.sender_id, "重试", 90) is None
    assert await red_packets.open_packet(GROUP.id - 1, 7, opened.sender_id, "跨群", 90) is not None
    await red_packets.bind_message(opened.id, 20)
    await red_packets.stop_packet(opened.id, GROUP.id, 20)
    assert await red_packets.open_packet(GROUP.id, 3, other_sender, "下一包", 90) is not None


async def test_expired_packet_refunds_before_next_open_and_late_post_cannot_revive_it(sessionmaker):
    await fund_host()
    old = await red_packets.open_packet(GROUP.id, 1, HOST.id, HOST.full_name, 200)
    async with points.write() as session:
        row = await session.get(PointsRedPacket, old.id)
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    new = await red_packets.open_packet(GROUP.id, 2, HOST.id, HOST.full_name, 200)
    await red_packets.bind_message(old.id, 20)
    await red_packets.bind_message(old.id, 21)
    async with sessionmaker() as session:
        row = await session.get(PointsRedPacket, old.id)
        assert row.closed == "expired" and row.message_id == 20
        assert await points.balance(session, HOST.id) == 0
    with pytest.raises(points.RuleError, match="本群已有红包"):
        await red_packets.open_packet(GROUP.id, 3, HOST.id, HOST.full_name, 90)
    await red_packets.cancel_unpublished(new.id)
    async with sessionmaker() as session:
        assert await points.balance(session, HOST.id) == 200


@pytest.mark.parametrize(("total", "wallet", "pick_max", "deduction"), [
    (9, 50, True, 2), (31, 100, True, 9), (100_000, 100_000, True, 30_000),
    (145, 3, True, 3), (145, 100, False, 1),
])
async def test_mine_debits_once_and_burns_only_the_random_affordable_amount(
    sessionmaker, monkeypatch, total, wallet, pick_max, deduction,
):
    await fund_players([HOST.id], total)
    await fund_players([GUEST.id], wallet)
    packet = await red_packets.open_packet(GROUP.id, 1, HOST.id, HOST.full_name, total)
    await red_packets.bind_message(packet.id, 20)
    mine = packet.amounts.index(0)
    for slot in (mine, (mine + 1) % 9):
        with pytest.raises(points.RuleError, match="至少需要 0.1"):
            await red_packets.grab(packet.id, GROUP.id, 20, slot, 99, "空钱包")
    monkeypatch.setattr(red_packets.secrets, "randbelow", lambda limit: limit - 1 if pick_max else 0)
    results = await asyncio.gather(*(
        red_packets.grab(packet.id, GROUP.id, 20, mine, GUEST.id, GUEST.full_name) for _ in range(4)
    ), return_exceptions=True)
    assert [item for item in results if isinstance(item, int)] == [-deduction]
    assert sum(isinstance(item, points.RuleError) for item in results) == 3
    await red_packets.stop_packet(packet.id, GROUP.id, 20)
    async with sessionmaker() as session:
        assert await points.balance(session, HOST.id) == total
        assert await points.balance(session, GUEST.id) == wallet - deduction
        entry = await session.get(PointsEntry, f"red-packet:{packet.id}:grab:{mine}")
        assert entry.reason == "红包踩雷回收" and entry.units == -deduction


async def test_legacy_packet_keeps_positive_shares_and_ranks_old_claims_in_order_for_ties(sessionmaker):
    amounts = [2, 4, 4, 3, 2, 1, 1, 1, 1]
    await fund_host()
    async with points.write() as session:
        packet = PointsRedPacket(
            chat_id=GROUP.id, command_id=1, message_id=20, sender_id=HOST.id, sender_name=HOST.full_name,
            amounts=amounts, claims=[{"slot": 2, "user_id": GUEST.id, "name": "<先到>"}],
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        session.add(packet)
        await session.flush()
        await points.change(session, HOST.id, -sum(amounts), f"red-packet:{packet.id}:open", "发红包")
        await points.change(session, GUEST.id, 4, f"red-packet:{packet.id}:grab:2", "抢红包")
    assert "雷包" not in red_packets.render(packet)[0]
    with pytest.raises(points.RuleError, match="本群已有红包"):
        await red_packets.open_packet(GROUP.id, 2, HOST.id, HOST.full_name, 90)
    for slot, amount in enumerate(amounts):
        if slot != 2:
            result = await red_packets.grab(packet.id, GROUP.id, 20, slot, 20 + slot, f"玩家{slot}")
            assert result == amount
    async with sessionmaker() as session:
        text, keyboard = red_packets.render(await session.get(PointsRedPacket, packet.id))
    assert keyboard is None
    assert text.split("领取排行\n")[1].splitlines()[:3] == [
        "1. &lt;先到&gt; +0.4 分", "2. 玩家1 +0.4 分", "3. 玩家3 +0.3 分",
    ]


async def test_ranking_from_group_excludes_owner_admin_departed_banned_and_bots(sessionmaker):
    async with points.write() as session:
        for uid, units in [(10, 100), (20, 90), (30, 80), (40, 70), (50, 60), (60, 50), (70, 40)]:
            await points.change(session, uid, units, f"opening:{uid}", "测试")
        for uid in range(100, 110):
            await points.change(session, uid, 90, f"opening:{uid}", "测试")
        await points.change(session, 999, 120, "opening:999", "测试")
        await ban_user(session, 50)

    async with Bot("777000:fake-token") as bot:
        scheduler = GiveawayScheduler(bot)
        dispatcher = Dispatcher(scheduler=scheduler)
        dispatcher.include_router(build_router())
        now = datetime.now(UTC)

        async def telegram(_bot, method, timeout=None):
            if isinstance(method, GetChatAdministrators):
                return [SimpleNamespace(user=SimpleNamespace(id=uid)) for uid in (10, 20)]
            if isinstance(method, GetChatMember):
                if method.user_id == 999:
                    raise TelegramBadRequest(method, "USER_ID_INVALID")
                return SimpleNamespace(
                    status="left" if method.user_id == 30 or method.user_id >= 100 else "member",
                    user=User(id=method.user_id, is_bot=method.user_id == 40, first_name=f"<用户{method.user_id}>"),
                )
            return Message(message_id=20, date=now, chat=GROUP)

        bot.session.make_request = calls = AsyncMock(side_effect=telegram)
        await dispatcher.feed_update(bot, Update(update_id=1, message=Message(
            message_id=1, chat=GROUP, from_user=GUEST, date=now, text="积分排行榜",
        )))
        response = calls.await_args.args[1]
        assert isinstance(response, SendMessage)
        assert "本群积分排行榜" in response.text
        assert response.text.index("用户60") < response.text.index("用户70")
        assert "&lt;用户60&gt;" in response.text
        assert all(f"用户{uid}" not in response.text for uid in (10, 20, 30, 40, 50))
