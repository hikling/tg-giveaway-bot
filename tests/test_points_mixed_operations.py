import asyncio
from datetime import UTC, datetime

from sqlalchemy import func, select

from bot.db.models import PointsAccount, PointsEntry, PointsGroup, PointsWallet, ShopAccount
from bot.services import cards, points


async def test_one_balance_cannot_fund_a_seat_and_a_redemption_and_a_guarantee(
    sessionmaker, new_giveaway,
):
    gid = await new_giveaway(prize_mode="unique")
    uid, chat = 12, -21
    async with points.write() as session:
        session.add(PointsGroup(chat_id=chat))
        await points.change(session, uid, 200, "opening-balance", "起始余额")
        await points.load_stock(session, gid, ["reserved-item"])
        await points.load_stock(session, None, ["shop-item"])

    async def reserve():
        async with points.write() as session:
            await points.reserve(session, gid, uid)

    results = await asyncio.gather(
        reserve(), points.redeem(uid, 23), cards.open_table(chat, 24, "牛牛", 2, uid, "测试"),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, points.RuleError) for outcome in results) == 2
    assert sum(isinstance(outcome, BaseException) for outcome in results) == 2
    async with sessionmaker() as session:
        debits = list(await session.scalars(select(PointsEntry.units).where(PointsEntry.units < 0)))
        assert debits in ([-200], [-20])
        assert await points.balance(session, uid) == 200 + sum(debits)
        assigned = await session.scalar(
            select(func.count()).select_from(PointsAccount).where(PointsAccount.user_id == uid)
        ) + await session.scalar(
            select(func.count()).select_from(ShopAccount).where(ShopAccount.user_id == uid)
        )
        assert assigned == int(debits == [-200])


async def test_one_balance_cannot_fund_both_a_transfer_and_a_redemption(sessionmaker):
    sender, recipient = 12, 13
    async with points.write() as session:
        await points.change(session, sender, points.PRICE, "opening-balance", "起始余额")
        await points.load_shop_stock(session, ["shop-item"])

    transfer, redemption = await asyncio.gather(
        points.transfer(-21, 20, sender, recipient, points.PRICE),
        points.redeem(sender, 23),
        return_exceptions=True,
    )
    assert sum(isinstance(result, points.RuleError) for result in (transfer, redemption)) == 1
    async with sessionmaker() as session:
        account = await session.scalar(select(ShopAccount))
        assert await points.balance(session, sender) == 0
        if transfer is True:
            assert account.user_id is None and await points.balance(session, recipient) == points.PRICE
        else:
            assert redemption == "shop-item"
            assert account.user_id == sender and await points.balance(session, recipient) == 0


async def test_concurrent_daily_speech_repeats_across_groups_reconcile(sessionmaker):
    users = 80
    now = datetime.now(UTC)
    async with points.write() as session:
        session.add_all([PointsGroup(chat_id=chat, enabled_at=now) for chat in (-1, -2)])
    limit = asyncio.Semaphore(24)

    async def speak(uid, group):
        async with limit:
            await points.check_in(group, uid, now)

    await asyncio.gather(*(speak(uid, group) for uid in range(1, users + 1) for group in (-1, -2, -1)))
    async with sessionmaker() as session:
        wallets = list(await session.scalars(select(PointsWallet.units)))
        assert sorted(wallets) == [10] * users
        assert await session.scalar(select(func.count()).select_from(PointsEntry)) == users
        assert await session.scalar(select(func.sum(PointsEntry.units))) == sum(wallets)
