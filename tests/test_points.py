from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.callbacks.factories import GuaranteeCb
from bot.db.models import CardTable, PoetryAttempt, PointsGroup
from bot.services import cards, giveaway, poetry, points, prize
from bot.services.notifier import notify_guarantees
from tests.test_poetry import choose, cq, handler


async def fund(s, uid, units=200):
    await points.change(s, uid, units, f"test:{uid}", "测试")


async def test_cross_group_daily_credit(sessionmaker):
    async with points.write() as s:
        s.add_all([PointsGroup(chat_id=-1), PointsGroup(chat_id=-2)])
    when = datetime(2026, 12, 1, 15, 59, tzinfo=UTC)
    await asyncio.gather(*(points.credit_speech(-1 - i % 2, 33, when) for i in range(8)))
    await points.credit_speech(-3, 33, when + timedelta(minutes=1))
    async with sessionmaker() as s:
        assert await points.balance(s, 33) == 10
    await points.credit_speech(-1, 33, when + timedelta(minutes=1))
    async with sessionmaker() as s:
        assert await points.balance(s, 33) == 20


async def test_shop_receipt_concurrency_and_daily_cap(sessionmaker):
    async with points.write() as s:
        await points.load_stock(s, None, ["a", "b", "c", "d"])
        await fund(s, 1, 1000)
    assert await asyncio.gather(points.redeem(1, 9), points.redeem(1, 9)) == ["a", "a"]
    assert await points.redeem(1, 10) == "b"
    assert await points.redeem(1, 11) == "c"
    with pytest.raises(points.RuleError, match="名额"):
        await points.redeem(1, 12)
    async with sessionmaker() as s:
        assert await points.balance(s, 1) == 400


async def test_race_for_last_shop_account(sessionmaker):
    async with points.write() as s:
        await points.load_stock(s, None, ["one"])
        await fund(s, 1)
        await fund(s, 2)
    results = await asyncio.gather(points.redeem(1, 1), points.redeem(2, 1), return_exceptions=True)
    assert results.count("one") == 1
    async with sessionmaker() as s:
        assert await points.eligible_count(s) == 1


async def start_paid(sm, bot, gid, uid=1001):
    query = cq(bot, uid)
    await handler("on_join")(query, GuaranteeCb(giveaway_id=gid))
    async with sm() as s:
        return poetry.view(await s.get(PoetryAttempt, (gid, uid)))


@pytest.mark.parametrize("win", [False, True])
async def test_paid_full_flow(bot, sessionmaker, new_giveaway, win):
    gid = await new_giveaway(
        prize_mode="unique",
        draw_mode="count",
        target_participants=1,
        prize_tiers=[{"name": "普通", "count": int(win)}],
    )
    async with points.write() as s:
        await fund(s, 1001)
        await points.load_stock(s, gid, ["bonus"])
    assert await prize.add_codes(gid, "普通", ["regular", "bonus"]) == 1
    first, second = await asyncio.gather(*(start_paid(sessionmaker, bot, gid) for _ in range(2)))
    assert first.nonce == second.nonce
    assert not await points.claim_bundle(gid, 1001)
    await choose(bot, first, correct=True)
    await notify_guarantees(bot)
    assert any("保底账户可以领取" in msg for msg in bot.texts())
    assert not await points.claim_bundle(gid, 1002)
    receipts = await asyncio.gather(*(points.claim_bundle(gid, 1001) for _ in range(3)))
    assert all("bonus" in r and ("regular" in r) == win for r in receipts)
    async with sessionmaker() as s:
        assert await points.balance(s, 1001) == 0
        assert (await points.reservation(s, gid, 1001)).claimed_at


@pytest.mark.parametrize("ending", ["wrong", "timeout", "cancel", "expired", "unfinished"])
async def test_full_refund_once(bot, sessionmaker, new_giveaway, ending):
    gid = await new_giveaway(prize_mode="unique", draw_mode="count", target_participants=1)
    async with points.write() as s:
        await fund(s, 1001)
        await points.load_stock(s, gid, ["bonus"])
    first = await start_paid(sessionmaker, bot, gid)
    if ending == "cancel":
        await giveaway.cancel(gid)
    elif ending == "unfinished":
        from tests.test_poetry import begin

        other, _ = await begin(bot, gid, uid=1002)
        await choose(bot, other, uid=1002, correct=True)
    elif ending == "expired":
        await choose(bot, first, correct=True)
        async with points.write() as s:
            (await points.reservation(s, gid, 1001)).deadline = datetime.now(UTC) - timedelta(
                seconds=1
            )
        await asyncio.gather(points.expire_reservations(), points.claim_bundle(gid, 1001))
    else:
        async with points.write() as s:
            row = await s.get(PoetryAttempt, (gid, 1001))
            row.wrong_count = 4
            if ending == "timeout":
                row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        if ending == "wrong":
            await choose(bot, first, correct=False)
        else:
            await poetry.expire_due_questions(bot)
    assert not await points.claim_bundle(gid, 1001)
    async with sessionmaker() as s:
        assert await points.balance(s, 1001) == 200
        assert not await points.reservation(s, gid, 1001)
        assert await s.scalar(points.available(gid))


async def game_setup(n):
    async with points.write() as s:
        s.add_all([PointsGroup(chat_id=-1), PointsGroup(chat_id=-2)])
        for i in range(n):
            await fund(s, i + 1, 200)


@pytest.mark.parametrize("kind", ["牛牛", "花花"])
async def test_one_global_table_and_full_settlement(sessionmaker, kind):
    await game_setup(9)
    gid = await cards.open_table(-1, 8, kind, 2, 1, "<玩家>")
    with pytest.raises(points.RuleError):
        await cards.open_table(-2, 88, "花花", 1, 9, "x")
    await cards.join_table(-1, gid, 1, "repeat")
    async with sessionmaker() as s:
        assert await points.eligible_count(s) == 8
    await asyncio.gather(*(cards.join_table(-1, gid, i, str(i)) for i in range(2, 9)))
    with pytest.raises(points.RuleError):
        await cards.join_table(-1, gid, 9, "late")
    async with sessionmaker() as s:
        table = await s.get(CardTable, gid)
        assert not table.active and "抽水 1.6" in table.result and "净赢 12.4" in table.result
        assert "<玩家>" not in table.result
        assert sum([await points.balance(s, i) for i in range(1, 10)]) == 9 * 200 - 16


@pytest.mark.parametrize(("seats", "restart"), [(1, False), (2, False), (2, True)])
async def test_timeout_and_recovery(sessionmaker, seats, restart):
    await game_setup(2)
    gid = await cards.open_table(-1, 1, "牛牛", 1, 1, "A")
    if seats == 2:
        await cards.join_table(-1, gid, 2, "B")
    async with points.write() as s:
        table = await s.get(CardTable, gid)
        table.message_id = 123
        table.closes_at = datetime.now(UTC) - timedelta(seconds=1)
    bot = SimpleNamespace(edit_message_text=AsyncMock())
    await cards.tick(bot, restart=restart)
    await cards.tick(bot)
    bot.edit_message_text.assert_awaited_once()
    async with sessionmaker() as s:
        total = sum([await points.balance(s, i) for i in (1, 2)])
        assert total == (398 if seats == 2 and not restart else 400)


async def test_dispatch_points_command_and_admin_report(sessionmaker):
    from aiogram import Bot, Dispatcher
    from aiogram.types import Chat, Message, Update, User

    from bot.db.repo import add_admin
    from bot.handlers import build_router
    from bot.services.scheduler import GiveawayScheduler

    user = User(id=41, is_bot=False, first_name="甲")
    group = Chat(id=-1001234, type="supergroup")
    private = Chat(id=41, type="private")
    async with points.write() as s:
        await add_admin(s, user.id)
    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = AsyncMock(
            return_value=Message(message_id=34, date=datetime.now(UTC), chat=group)
        )
        dp = Dispatcher(scheduler=GiveawayScheduler(bot))
        dp.include_router(build_router())

        async def feed(i, chat, **data):
            msg = Message(chat=chat, date=datetime.now(UTC), from_user=user, message_id=i, **data)
            await dp.feed_update(bot, Update(update_id=i, message=msg))

        await feed(1, group, text="/pointsgroup on")
        await feed(2, group, text="/points")
        assert "0 分" in bot.session.make_request.await_args.args[1].text
        await feed(3, group, text="🌻")
        await feed(30, group, text="1️⃣ 2⃣")
        await feed(
            4,
            group,
            photo=[{"file_id": "a", "file_unique_id": "b", "width": 2, "height": 2}],
            caption="配文",
        )
        await feed(
            5,
            group,
            text="转发",
            forward_origin={"type": "hidden_user", "sender_user_name": "某人", "date": 10},
        )
        async with sessionmaker() as s:
            assert await points.balance(s, user.id) == 0
        await feed(6, group, text="今天好")
        await feed(7, group, text="/points")
        assert "1 分" in bot.session.make_request.await_args.args[1].text
        async with points.write() as s:
            await fund(s, user.id, 590)
        await feed(8, private, text="/baodi")
        assert (
            bot.session.make_request.await_args.args[1].text
            == "🎁 当前积分够保底的玩家有 1 人，本场保底需准备 1 个账户。"
        )


def test_card_rankings_and_ties():
    def hand(*tokens):
        return [cards.RANKS.index(x[0]) * 4 + cards.SUITS.index(x[1]) for x in tokens]

    ranked = [
        hand("A♠", "A♦", "A♥"),
        hand("2♠", "3♠", "4♠"),
        hand("A♠", "K♠", "9♠"),
        hand("A♠", "2♥", "3♣"),
        hand("A♠", "A♥", "8♣"),
        hand("A♠", "K♦", "9♥"),
    ]
    scores = [cards.evaluate("花花", h)[0] for h in ranked]
    assert scores == sorted(scores, reverse=True)
    assert cards.evaluate("牛牛", hand("A♠", "4♥", "5♣", "T♦", "K♣"))[1] == "牛牛"
    assert cards.evaluate("牛牛", hand("A♠", "4♥", "5♣", "T♦", "7♣"))[1] == "牛7"


async def test_failed_question_delivery_refunds_and_invalidates(bot, sessionmaker, new_giveaway):
    gid = await new_giveaway(prize_mode="unique")
    async with points.write() as s:
        await fund(s, 1001)
        await points.load_stock(s, gid, ["一"])
    bot.fail_for.add(1001)
    await handler("on_join")(cq(bot), GuaranteeCb(giveaway_id=gid))
    async with sessionmaker() as s:
        assert await points.balance(s, 1001) == 200
        assert not await points.reservation(s, gid, 1001)
        assert not (await s.get(PoetryAttempt, (gid, 1001))).nonce
