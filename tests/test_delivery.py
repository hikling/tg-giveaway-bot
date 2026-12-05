from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from bot.db.models import ShopAccount, WinnerLog
from bot.handlers import build_router
from bot.handlers import prize as prize_handler
from bot.handlers.points import shop
from bot.handlers.prize import _send_claim_offer
from bot.prize_policy import CLAIM_WINDOW
from bot.services import points, prize
from tests.conftest import ADMIN_ID
from tests.test_poetry import choose
from tests.test_points import fund, start_paid

UID = 1001
TERMS = "该咕咕嘎嘎号由越南仔所提供，无售后也无保证首登，全凭运气。"
SHOP = "群主的卡网小店：https://shop.28.al/ 双倍售后"


async def checkout():
    async with points.write() as s:
        await fund(s, UID, 600)
        await points.load_stock(s, None, ["sample-1", "sample-2"])
    message = SimpleNamespace(answer=AsyncMock())
    await shop(message, UID)
    call = message.answer.await_args
    assert TERMS in call.args[0] and "sample-" not in call.args[0]
    assert [r[0].text for r in call.kwargs["reply_markup"].inline_keyboard] == [
        "我已了解并知晓",
        "我不能接受",
    ]
    return UID, call.args[0], call.kwargs


@pytest.mark.parametrize("accepted", [True, False])
async def test_shop_choice_only_takes_effect_once(sessionmaker, bot, press_delivery, accepted):
    prompt = await checkout()
    # Another user cannot choose for the recipient.
    unauthorized = await press_delivery(prompt, actor=UID + 1)
    assert unauthorized.answer.await_args.kwargs["show_alert"] and not bot.sent
    async with sessionmaker() as s:
        assert await points.balance(s, UID) == 600
        assert await points.daily_used(s, UID, datetime.now(UTC)) == 0

    await asyncio.gather(*(press_delivery(prompt, accepted=accepted) for _ in range(3)))
    await press_delivery(prompt, accepted=not accepted)
    assert len(bot.sent) == 1 and bot.sent[0][0] == UID
    if accepted:
        assert "sample-1" in bot.sent[0][1] and SHOP not in bot.sent[0][1]
    else:
        assert bot.sent[0][1] == SHOP
    async with sessionmaker() as s:
        assert await points.balance(s, UID) == (400 if accepted else 600)
        assert await points.daily_used(s, UID, datetime.now(UTC)) == int(accepted)
        assert (await s.get(ShopAccount, 1)).user_id == (UID if accepted else None)


async def test_conflicting_shop_clicks_have_one_result(sessionmaker, bot, press_delivery):
    prompt = await checkout()
    await asyncio.gather(press_delivery(prompt), press_delivery(prompt, accepted=False))
    assert len(bot.sent) == 1
    purchased = "sample-1" in bot.sent[0][1]
    assert purchased or bot.sent[0][1] == SHOP
    async with sessionmaker() as s:
        assert await points.balance(s, UID) == (400 if purchased else 600)
        assert await points.daily_used(s, UID, datetime.now(UTC)) == int(purchased)


@pytest.mark.parametrize("accepted", [True, False])
async def test_guarantee_and_regular_win_share_one_decision(
    sessionmaker, new_giveaway, bot, press_delivery, accepted
):
    gid = await new_giveaway(prize_mode="unique", draw_mode="count", target_participants=1)
    tier = "Steam card"
    async with points.write() as s:
        await fund(s, UID, points.GUARANTEE_PRICE)
        await points.load_stock(s, gid, ["guarantee-sample", "second-account"])
    await prize.add_codes(gid, tier, ["regular-sample"])
    challenge = await start_paid(sessionmaker, bot, gid)
    await choose(bot, challenge, correct=True)
    bot.sent.clear()
    await _send_claim_offer(bot, gid, UID, -1)
    prompt = bot.sent.pop()
    assert TERMS in prompt[1] and "30 积分退回" in prompt[1] and "sample" not in prompt[1]
    async with sessionmaker() as s:
        assert not (await points.reservation(s, gid, UID)).claimed_at
    assert not await prize.claimed_by(UID)

    await press_delivery(prompt, accepted=accepted)
    await press_delivery(prompt, accepted=not accepted)
    assert len(bot.sent) == 1 and bot.sent[0][0] == UID
    if accepted:
        assert "regular-sample" in bot.sent[0][1] and "guarantee-sample" in bot.sent[0][1] and "second-account" in bot.sent[0][1]
    else:
        assert bot.sent[0][1] == SHOP
    assert len(await prize.claimed_by(UID)) == int(accepted)
    async with sessionmaker() as s:
        assert await points.balance(s, UID) == (0 if accepted else points.GUARANTEE_PRICE)
        item = await points.reservation(s, gid, UID)
        assert (item is not None and item.claimed_at is not None) == accepted
        assert (await prize.stock(gid))[tier].remaining == int(not accepted)


async def test_claim_deadline_is_rechecked_after_prompt(
    sessionmaker, new_giveaway, bot, press_delivery
):
    from sqlalchemy import update

    from tests.test_prize_safety import _record_winners

    gid = await new_giveaway(prize_mode="unique", end_at=datetime.now(UTC) - CLAIM_WINDOW - timedelta(minutes=1))
    await _record_winners(sessionmaker, gid, [(UID, "Steam card")])
    await prize.add_codes(gid, "Steam card", ["sample"])
    await _send_claim_offer(bot, gid, UID, None)
    prompt = bot.sent.pop()
    async with points.write() as s:
        await s.execute(
            update(WinnerLog)
            .where(WinnerLog.giveaway_id == gid)
            .values(drawn_at=datetime.now(UTC) - CLAIM_WINDOW)
        )
    cq = await press_delivery(prompt)
    assert "48" in cq.answer.await_args.args[0]
    assert not bot.sent and not await prize.claimed_by(UID)


async def test_guarantee_delivery_alerts_creator_if_regular_stock_needs_restock(
    sessionmaker, new_giveaway, bot, press_delivery, monkeypatch
):
    monkeypatch.setattr(prize_handler, "_warned", OrderedDict())
    gid = await new_giveaway(prize_mode="unique", draw_mode="count", target_participants=1)
    async with points.write() as s:
        await fund(s, UID, points.GUARANTEE_PRICE)
        await points.load_stock(s, gid, ["guarantee-sample", "second-account"])
    challenge = await start_paid(sessionmaker, bot, gid)
    await choose(bot, challenge, correct=True)
    bot.sent.clear()
    await _send_claim_offer(bot, gid, UID, -1)
    prompt = bot.sent.pop()
    await press_delivery(prompt)
    sent = {recipient: content for recipient, content, _ in bot.sent}
    assert len(bot.sent) == 2 and set(sent) == {ADMIN_ID, UID}
    assert "已经发完" in sent[ADMIN_ID] and "guarantee-sample" not in sent[ADMIN_ID]
    assert "guarantee-sample" in sent[UID] and f"/claim {gid}" in sent[UID]
    assert not await prize.claimed_by(UID)

    await prize.add_codes(gid, "Steam card", ["regular-after-restock"])
    bot.sent.clear()
    await press_delivery(prompt)
    assert not bot.sent
    await _send_claim_offer(bot, gid, UID, None)
    await press_delivery(bot.sent.pop(), message_id=26)
    assert len(bot.sent) == 1 and "regular-after-restock" in bot.sent[0][1]
    assert "guarantee-sample" not in bot.sent[0][1]
    async with sessionmaker() as s:
        assert await points.balance(s, UID) == 0
        assert (await points.reservation(s, gid, UID)).claimed_at is not None


async def test_legacy_checkout_with_existing_debit_but_missing_receipt_cannot_reassign_stock(
    sessionmaker, bot, press_delivery
):
    prompt = await checkout()
    async with points.write() as s:
        await points.change(s, UID, -points.PRICE, f"shop:{UID}:25", "历史兑换扣款")

    cq = await press_delivery(prompt)
    assert "记录不完整" in cq.answer.await_args.args[0]
    assert not bot.sent
    async with sessionmaker() as s:
        assert await points.balance(s, UID) == 400
        assert (await s.get(ShopAccount, 1)).user_id is None


async def test_legacy_buy_button_upgrades_in_place_and_reuses_existing_receipt(sessionmaker):
    await checkout()
    private = Chat(id=UID, type="private")
    user = User(id=UID, is_bot=False, first_name="甲")
    mid = 77
    old_code = await points.redeem(UID, mid)
    async with Bot("777000:fake-token") as bot:
        dispatcher = Dispatcher()
        dispatcher.include_router(build_router())
        bot.session.make_request = AsyncMock(return_value=True)
        message = Message(
            message_id=mid,
            date=datetime.now(UTC),
            chat=private,
            text="旧版兑换确认",
            from_user=User(id=bot.id, is_bot=True, first_name="Bot"),
        )

        async def press(i, data, displayed):
            query = CallbackQuery(
                id=str(i), chat_instance="private", from_user=user, message=displayed, data=data
            )
            await dispatcher.feed_update(bot, Update(update_id=i, callback_query=query))

        await press(1, "pts:buy", message)
        edit = bot.session.make_request.await_args_list[0].args[1]
        assert isinstance(edit, EditMessageText) and edit.message_id == mid
        assert TERMS in edit.text and old_code not in edit.text
        assert not any(
            isinstance(c.args[1], SendMessage) for c in bot.session.make_request.await_args_list
        )
        updated = message.model_copy(update={"text": edit.text, "reply_markup": edit.reply_markup})
        yes = edit.reply_markup.inline_keyboard[0][0].callback_data
        await press(2, yes, updated)
        sent = [
            c.args[1]
            for c in bot.session.make_request.await_args_list
            if isinstance(c.args[1], SendMessage)
        ]
        assert len(sent) == 1 and sent[0].chat_id == UID and old_code in sent[0].text
    async with sessionmaker() as s:
        assert await points.balance(s, UID) == 400
        assert await points.daily_used(s, UID, datetime.now(UTC)) == 1
