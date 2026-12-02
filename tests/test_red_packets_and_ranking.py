import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageText,
    GetChatAdministrators,
    GetChatMember,
    SendMessage,
)
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from bot.db.models import PointsRedPacket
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


async def test_red_packet_concurrent_claims_charge_and_credit_exactly_once(sessionmaker):
    await fund_host()
    packets = await asyncio.gather(*(
        red_packets.open_packet(GROUP.id, 1, HOST.id, HOST.full_name, 145) for _ in range(3)
    ))
    (packet,) = [item for item in packets if item is not None]
    await red_packets.bind_message(packet.id, 20)
    assert len(packet.amounts) == 9 and sum(packet.amounts) == 145 and min(packet.amounts) > 0

    with pytest.raises(points.RuleError, match="原消息"):
        await red_packets.grab(packet.id, GROUP.id, 21, 0, GUEST.id, GUEST.full_name)
    with pytest.raises(points.RuleError, match="不能领取"):
        await red_packets.grab(packet.id, GROUP.id, 20, 0, HOST.id, HOST.full_name)

    results = await asyncio.gather(*(
        red_packets.grab(packet.id, GROUP.id, 20, 0, uid, str(uid)) for uid in range(20, 28)
    ), return_exceptions=True)
    assert [result for result in results if isinstance(result, int)] == [packet.amounts[0]]
    winner = results.index(packet.amounts[0]) + 20
    with pytest.raises(points.RuleError, match="已抢过"):
        await red_packets.grab(packet.id, GROUP.id, 20, 1, winner, str(winner))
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
        assert await points.balance(session, HOST.id) == 200 - packet.amounts[0]
        assert await points.balance(session, winner) == packet.amounts[0]


async def test_full_packet_retries_throttled_edit_and_has_no_refund(sessionmaker):
    await fund_host()
    packet = await red_packets.open_packet(GROUP.id, 1, HOST.id, HOST.full_name, 90)
    await red_packets.bind_message(packet.id, 20)
    payouts = await asyncio.gather(*(
        red_packets.grab(packet.id, GROUP.id, 20, slot, 20 + slot, str(slot))
        for slot in range(9)
    ))
    assert sum(payouts) == 90 and all(amount >= 1 for amount in payouts)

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
    assert "红包已抢完" in bot.edit_message_text.await_args.kwargs["text"]
    assert bot.edit_message_text.await_args.kwargs["reply_markup"] is None
    async with sessionmaker() as session:
        assert await points.balance(session, HOST.id) == 110


@pytest.mark.parametrize("send_fails", [False, True])
async def test_group_text_posts_nine_buttons_and_admin_stop_returns_remaining(sessionmaker, send_fails):
    await fund_host()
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
            if isinstance(method, SendMessage):
                attempts += 1
                if send_fails and attempts == 1:
                    raise TelegramForbiddenError(method, "Forbidden")
                return posted
            if isinstance(method, GetChatMember):
                return SimpleNamespace(status=role)
            return True

        bot.session.make_request = calls = AsyncMock(side_effect=telegram)
        await dispatcher.feed_update(bot, Update(update_id=1, message=Message(
            message_id=1, chat=GROUP, from_user=HOST, date=now, text="红包 20",
        )))
        opened = calls.await_args_list[0].args[1]
        assert isinstance(opened, SendMessage)
        keyboard = opened.reply_markup.inline_keyboard
        assert [len(row) for row in keyboard] == [3, 3, 3, 1]
        if send_fails:
            assert "积分已退回" in calls.await_args.args[1].text
        else:
            posted = posted.model_copy(update={"reply_markup": opened.reply_markup})

            async def click(button, update_id):
                await dispatcher.feed_update(bot, Update(update_id=update_id, callback_query=CallbackQuery(
                    id=str(update_id), from_user=GUEST, chat_instance="group", message=posted,
                    data=button.callback_data,
                )))

            await click(keyboard[3][0], 2)
            refused = calls.await_args.args[1]
            assert isinstance(refused, AnswerCallbackQuery) and "只有本群管理员" in refused.text
            await click(keyboard[0][0], 3)
            edited = calls.await_args.args[1]
            assert isinstance(edited, EditMessageText) and "余位：8/9" in edited.text
            assert edited.reply_markup.inline_keyboard[0][0].text.startswith("✅")
            role = "administrator"
            await click(keyboard[3][0], 4)
            closed = calls.await_args.args[1]
            assert isinstance(closed, EditMessageText) and closed.reply_markup is None
            assert "已终止" in closed.text
    async with sessionmaker() as session:
        balance = await points.balance(session, GUEST.id)
        assert (balance == 0) == send_fails
        assert await points.balance(session, HOST.id) + balance == 200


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
