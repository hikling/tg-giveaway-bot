from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from bot.callbacks.factories import GuaranteeCb
from bot.db.models import CardTable, PoetryAttempt, PointsGroup
from bot.services import cards, giveaway, poetry, points, prize
from bot.services.notifier import notify_guarantees
from tests.test_poetry import choose, cq, handler


async def fund(s, uid, units=200):
    await points.change(s, uid, units, f"test:{uid}", "测试")


async def test_cross_group_daily_credit(sessionmaker):
    when = datetime(2026, 12, 1, 15, 59, tzinfo=UTC)
    async with points.write() as s:
        s.add_all([PointsGroup(chat_id=chat, enabled_at=when) for chat in (-1, -2)])
    assert await points.check_in(-1, 33, when - timedelta(seconds=1)) is None
    await asyncio.gather(*(points.check_in(-1 - i % 2, 33, when) for i in range(8)))
    assert await points.check_in(-3, 33, when + timedelta(minutes=1)) is None
    async with sessionmaker() as s:
        assert await points.balance(s, 33) == 5
    result = await points.check_in(-1, 33, when + timedelta(minutes=1))
    assert result == (True, 10)
    async with sessionmaker() as s:
        assert await points.balance(s, 33) == 10


async def test_existing_one_point_checkin_stays_credited_until_next_beijing_day(sessionmaker):
    when = datetime(2026, 12, 1, 15, 59, tzinfo=UTC)
    async with points.write() as session:
        session.add(PointsGroup(chat_id=-1, enabled_at=when))
        await points.change(session, 19, 10, points.speech_key(19, when), "每日签到", created_at=when)
    assert await points.check_in(-1, 19, when) == (False, 10)
    assert await points.check_in(-1, 19, when + timedelta(minutes=1)) == (True, 15)


async def test_shop_receipt_concurrency_and_daily_cap(sessionmaker, monkeypatch):
    now = datetime(2026, 12, 1, 15, 59, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz is not None else now.replace(tzinfo=None)

    monkeypatch.setattr(points, "datetime", Clock)
    async with points.write() as s:
        await points.load_stock(s, None, ["a", "b", "c", "d", "e", "f"])
        await fund(s, 1, 1400)
    assert await asyncio.gather(points.redeem(1, 9), points.redeem(1, 9)) == ["a", "a"]
    for receipt, expected in enumerate(("b", "c", "d", "e"), start=10):
        assert await points.redeem(1, receipt) == expected
    with pytest.raises(points.RuleError, match="名额"):
        await points.redeem(1, 14)
    async with sessionmaker() as s:
        assert await points.balance(s, 1) == 400
        assert await points.daily_used(s, 1, now) == 5
    now += timedelta(minutes=1)
    assert await points.redeem(1, 14) == "f"
    async with sessionmaker() as s:
        assert await points.balance(s, 1) == 200
        assert await points.daily_used(s, 1, now) == 1


async def test_race_for_last_shop_account(sessionmaker):
    async with points.write() as s:
        await points.load_stock(s, None, ["one"])
        await fund(s, 1, 300)
        await fund(s, 2, 300)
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
        await fund(s, 1001, points.GUARANTEE_PRICE)
        await points.load_stock(s, gid, ["bonus-A", "bonus-B"])
    assert await prize.add_codes(gid, "普通", ["regular", "bonus-A"]) == 1
    first, second = await asyncio.gather(*(start_paid(sessionmaker, bot, gid) for _ in range(2)))
    assert first.nonce == second.nonce
    assert not await points.claim_bundle(gid, 1001)
    await choose(bot, first, correct=True)
    await notify_guarantees(bot)
    assert any("保底账户可以领取" in msg for msg in bot.texts())
    assert not await points.claim_bundle(gid, 1002)
    receipts = await asyncio.gather(*(points.claim_bundle(gid, 1001) for _ in range(3)))
    assert all("bonus-A" in r and "bonus-B" in r and ("regular" in r) == win for r in receipts)
    async with sessionmaker() as s:
        assert await points.balance(s, 1001) == 0
        assert (await points.reservation(s, gid, 1001)).claimed_at


@pytest.mark.parametrize("ending", ["wrong", "timeout", "cancel", "expired", "unfinished"])
async def test_full_refund_once(bot, sessionmaker, new_giveaway, ending):
    gid = await new_giveaway(prize_mode="unique", draw_mode="count", target_participants=1)
    async with points.write() as s:
        await fund(s, 1001, points.GUARANTEE_PRICE)
        await points.load_stock(s, gid, ["bonus-A", "bonus-B"])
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
        assert await points.balance(s, 1001) == points.GUARANTEE_PRICE
        assert not await points.reservation(s, gid, 1001)
        assert await s.scalar(points.available(gid))


async def game_setup(n, units=200):
    async with points.write() as s:
        s.add_all([PointsGroup(chat_id=-1), PointsGroup(chat_id=-2)])
        for i in range(n):
            await fund(s, i + 1, units)


async def test_one_global_table_and_full_settlement(sessionmaker):
    await game_setup(9, 300)
    gid = await cards.open_table(-1, 8, "牛牛", 2, 1, "<玩家>")
    with pytest.raises(points.RuleError):
        await cards.open_table(-2, 88, "牛牛", 1, 9, "x")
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
        assert sum([await points.balance(s, i) for i in range(1, 10)]) == 9 * 300 - 16


async def test_twenty_point_table_rejects_over_limit_and_settles_at_existing_fee(sessionmaker):
    await game_setup(8, 200)
    for invalid in (0, 21, 2.5):
        with pytest.raises(points.RuleError):
            await cards.open_table(-1, 8, "牛牛", invalid, 1, "玩家")
    tid = await cards.open_table(-1, 8, "牛牛", 20, 1, "玩家")
    await asyncio.gather(*(cards.join_table(-1, tid, uid, str(uid)) for uid in range(2, 9)))
    async with sessionmaker() as session:
        balances = [await points.balance(session, uid) for uid in range(1, 9)]
        assert sorted(balances) == [0] * 7 + [1440]
        assert "抽水 16" in (await session.get(CardTable, tid)).result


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
    bot = SimpleNamespace(
        edit_message_text=AsyncMock(),
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=124)),
        delete_message=AsyncMock(),
    )
    await cards.tick(bot, restart=restart)
    await cards.tick(bot)
    if seats == 2 and not restart:
        bot.send_message.assert_awaited_once()
        bot.delete_message.assert_awaited_once_with(chat_id=-1, message_id=123)
    else:
        bot.edit_message_text.assert_awaited_once()
    async with sessionmaker() as s:
        total = sum([await points.balance(s, i) for i in (1, 2)])
        assert total == (398 if seats == 2 and not restart else 400)


async def test_dispatch_points_command_and_admin_report(sessionmaker, monkeypatch):
    from aiogram import Bot, Dispatcher
    from aiogram.types import Chat, Message, Update, User

    from bot.db.models import GroupSpeech
    from bot.db.repo import add_admin, ban_user
    from bot.handlers import build_router
    from bot.services.scheduler import GiveawayScheduler

    clock = 100.0
    monkeypatch.setattr("bot.handlers.wallet_queries.monotonic", lambda: clock)
    user = User(id=41, is_bot=False, first_name="甲")
    member = User(id=42, is_bot=False, first_name="乙")
    pre_only = User(id=43, is_bot=False, first_name="丙")
    banned_user = User(id=44, is_bot=False, first_name="丁")
    group = Chat(id=-1003511277189, type="supergroup")
    private = Chat(id=41, type="private")
    async with points.write() as s:
        await add_admin(s, user.id)
        await ban_user(s, banned_user.id)
    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = AsyncMock(
            return_value=Message(message_id=34, date=datetime.now(UTC), chat=group)
        )
        scheduler = GiveawayScheduler(bot)
        dp = Dispatcher(scheduler=scheduler)
        dp.include_router(build_router())

        async def feed(i, chat, actor=user, **data):
            msg = Message(chat=chat, date=datetime.now(UTC), from_user=actor, message_id=i, **data)
            await dp.feed_update(bot, Update(update_id=i, message=msg))

        # 尚未开启积分前的发言与「签到」不统计、不回复。
        await feed(100, group, actor=pre_only, text="开启前的发言")
        await feed(101, group, actor=pre_only, text="签到")
        bot.session.make_request.assert_not_awaited()
        async with sessionmaker() as s:
            assert list(await s.scalars(select(GroupSpeech))) == []

        await feed(1, group, text="/pointsgroup on")
        enable_notice = bot.session.make_request.await_args.args[1].text
        assert "签到" in enable_notice and "隐私模式" in enable_notice
        assert {job.kwargs["message_id"] for job in scheduler._scheduler.get_jobs()} >= {1, 34}

        await feed(2, group, text="/points")
        assert "0 分" in bot.session.make_request.await_args.args[1].text
        await feed(201, group, actor=pre_only, text="积分")
        assert bot.session.make_request.await_args.args[1].text.splitlines()[0] == "💰 当前可用积分：0 分"

        await feed(3, group, actor=member, text="🌻")
        await feed(30, group, actor=member, text="1️⃣ 2⃣")
        await feed(
            4,
            group,
            actor=member,
            photo=[{"file_id": "a", "file_unique_id": "b", "width": 2, "height": 2}],
            caption="配文",
        )
        await feed(
            5,
            group,
            actor=member,
            text="转发",
            forward_origin={"type": "hidden_user", "sender_user_name": "某人", "date": 10},
        )
        # 普通发言不自动加每日分，但记录 7 天活跃发言。
        await feed(6, group, actor=member, text="今天好")
        await feed(60, group, actor=banned_user, text="黑名单发言")
        await feed(61, group, actor=member, text="/checkin")
        async with sessionmaker() as s:
            assert await points.balance(s, member.id) == 0
            assert await points.balance(s, user.id) == 0
            assert list(await s.scalars(select(GroupSpeech.user_id))) == [member.id]

        # 只有发送纯文字「签到」才加 0.5 分并提示当前积分，15 秒后删除双方消息。
        await feed(62, group, actor=member, text="签到")
        checkin_msg = bot.session.make_request.await_args.args[1].text
        assert "本次 +0.5 分" in checkin_msg and "当前可用积分：0.5 分" in checkin_msg
        assert "避免机器人集体签到" in checkin_msg
        assert any(job.kwargs["message_id"] == 62 for job in scheduler._scheduler.get_jobs())
        await feed(63, group, actor=member, text="签到")
        repeat_checkin = bot.session.make_request.await_args.args[1].text
        assert "已经签到过了" in repeat_checkin and "可用积分" not in repeat_checkin

        # 给 7 天内开启积分后发言的人加自定义积分（排除未开启前发言和黑名单）。
        await feed(64, group, text="/points7d 2.5")
        award_notice = bot.session.make_request.await_args.args[1].text
        assert "1 位成员" in award_notice and "2.5 分" in award_notice
        await feed(202, group, actor=member, text="积分")
        assert bot.session.make_request.await_args.args[1].text.splitlines()[0] == "💰 当前可用积分：3 分"
        async with sessionmaker() as s:
            assert await points.balance(s, member.id) == 30
            assert await points.balance(s, pre_only.id) == 0
            assert await points.balance(s, banned_user.id) == 0
            assert await points.balance(s, user.id) == 0

        # 超过 7 天的旧发言不会再次获得 /points7d 奖励。
        async with points.write() as s:
            speech_row = await s.get(GroupSpeech, (group.id, member.id))
            speech_row.last_spoke_at = datetime.now(UTC) - timedelta(days=8)
        await feed(65, private, text=f"/points7d 1 {group.id}")
        assert "暂无可加分的发言记录" in bot.session.make_request.await_args.args[1].text

        await feed(66, group, text="签到")
        clock += 45
        await feed(7, group, text="/points")
        assert bot.session.make_request.await_args.args[1].text.splitlines()[0] == "💰 当前可用积分：0.5 分"
        async with points.write() as s:
            await fund(s, user.id, 590)
        await feed(8, private, text="/baodi")
        assert (
            bot.session.make_request.await_args.args[1].text
            == "🎁 当前积分够保底的玩家有 1 人，本场保底需准备 2 个账户。"
        )

        # 关闭群积分会清除该群活跃发言记录，重开后不追溯历史。
        await feed(67, group, text="/pointsgroup off")
        async with sessionmaker() as s:
            assert list(await s.scalars(select(GroupSpeech))) == []


async def test_pointsrelease_and_myprizes_with_independent_shop_pool(
    sessionmaker, due_giveaway
):
    from aiogram import Bot, Dispatcher
    from aiogram.types import Chat, Message, Update, User

    from bot.db.models import Giveaway, GiveawayStatus, PointsAccount, ShopAccount
    from bot.db.repo import add_admin
    from bot.handlers import build_router
    from bot.services.scheduler import GiveawayScheduler

    gid = await due_giveaway(prize_mode="unique")
    admin = User(id=51, is_bot=False, first_name="主")
    buyer = User(id=52, is_bot=False, first_name="买")
    async with points.write() as s:
        await add_admin(s, admin.id)
        await points.load_stock(s, gid, ["shared-dup", "idle-extra"])
        await points.load_stock(s, None, ["shared-dup"])
        await fund(s, buyer.id, 400)
        (await s.get(Giveaway, gid)).status = GiveawayStatus.finished

    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = AsyncMock(
            return_value=Message(
                message_id=99, date=datetime.now(UTC), chat=Chat(id=admin.id, type="private")
            )
        )
        dp = Dispatcher(scheduler=GiveawayScheduler(bot))
        dp.include_router(build_router())

        async def send(i, uid, text):
            msg = Message(
                message_id=i,
                date=datetime.now(UTC),
                chat=Chat(id=uid, type="private"),
                from_user=User(id=uid, is_bot=False, first_name="U"),
                text=text,
            )
            await dp.feed_update(bot, Update(update_id=i, message=msg))

        await send(1, admin.id, f"/pointsrelease {gid} 5")
        assert "已转入兑换库存 1 个账户" in bot.session.make_request.await_args.args[1].text
        async with sessionmaker() as s:
            assert {x.code for x in await s.scalars(select(ShopAccount))} == {"shared-dup", "idle-extra"}
            assert {x.code for x in await s.scalars(select(PointsAccount))} == {"shared-dup"}

        assert await points.redeem(buyer.id, 1) == "shared-dup"
        await send(2, buyer.id, "/myprizes")
        history_text = bot.session.make_request.await_args.args[1].text
        assert "积分兑换" in history_text and "shared-dup" in history_text


def test_card_rankings_and_ties():
    def hand(*tokens):
        return [cards.RANKS.index(x[0]) * 4 + cards.SUITS.index(x[1]) for x in tokens]

    high = cards.evaluate(hand("A♠", "4♥", "5♣", "T♦", "K♣"))
    seven_spades = cards.evaluate(hand("A♠", "4♥", "5♣", "T♠", "7♣"))
    seven_diamonds = cards.evaluate(hand("A♠", "4♥", "5♣", "T♦", "7♣"))
    low = cards.evaluate(hand("2♠", "2♦", "3♠", "3♥", "3♣"))
    assert [rank[1] for rank in (high, seven_spades, seven_diamonds, low)] == ["牛牛", "牛7", "牛7", "无牛"]
    assert high[0] > seven_spades[0] > seven_diamonds[0] > low[0]


async def test_failed_question_delivery_refunds_and_invalidates(bot, sessionmaker, new_giveaway):
    gid = await new_giveaway(prize_mode="unique")
    async with points.write() as s:
        await fund(s, 1001, points.GUARANTEE_PRICE)
        await points.load_stock(s, gid, ["一", "二"])
    bot.fail_for.add(1001)
    await handler("on_join")(cq(bot), GuaranteeCb(giveaway_id=gid))
    async with sessionmaker() as s:
        assert await points.balance(s, 1001) == points.GUARANTEE_PRICE
        assert not await points.reservation(s, gid, 1001)
        assert not (await s.get(PoetryAttempt, (gid, 1001))).nonce
