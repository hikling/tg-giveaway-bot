from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select

from bot.db.models import PointsAccount, PointsEntry, PointsGroup, PrizeCode
from bot.services import points


async def test_only_committed_daily_credit_skips_later_database_access(sessionmaker, monkeypatch):
    when = datetime.now(UTC)
    async with points.write() as s:
        s.add_all([PointsGroup(chat_id=-1), PointsGroup(chat_id=-2)])
    real_write = points.write

    @asynccontextmanager
    async def interrupted_write():
        async with real_write() as s:
            yield s
            raise RuntimeError("interrupted before commit")

    with monkeypatch.context() as patch:
        patch.setattr(points, "write", interrupted_write)
        with pytest.raises(RuntimeError, match="before commit"):
            await points.credit_speech(-1, 10, when)

    await points.credit_speech(-1, 10, when)
    engine = sessionmaker.kw["bind"].sync_engine

    def unexpected_query(*args):
        pytest.fail("Repeat speech should not touch the database")

    event.listen(engine, "before_cursor_execute", unexpected_query)
    try:
        for _ in range(20):
            await points.credit_speech(-2, 10, when)
    finally:
        event.remove(engine, "before_cursor_execute", unexpected_query)
    async with sessionmaker() as s:
        assert await points.balance(s, 10) == 10


async def test_daily_cache_eviction_rechecks_durable_receipt(sessionmaker, monkeypatch):
    monkeypatch.setattr(points, "SPEECH_CACHE_SIZE", 1)
    async with points.write() as s:
        s.add(PointsGroup(chat_id=-5))
    today = datetime.now(UTC)
    for uid in (101, 102, 101):
        await points.credit_speech(-5, uid, today)
    await points.credit_speech(-5, 101, today + timedelta(days=1))
    async with sessionmaker() as s:
        assert await points.balance(s, 101) == 20
        assert await points.balance(s, 102) == 10


async def test_shop_and_guarantee_compete_for_one_balance(sessionmaker, new_giveaway):
    gid = await new_giveaway(prize_mode="unique")
    uid = 71
    async with points.write() as s:
        await points.change(s, uid, points.PRICE, "fund", "测试")
        await points.load_stock(s, None, ["shop"])
        await points.load_stock(s, gid, ["guarantee"])

    async def guarantee():
        async with points.write() as s:
            await points.reserve(s, gid, uid)

    outcomes = await asyncio.gather(points.redeem(uid, 1), guarantee(), return_exceptions=True)
    assert sum(isinstance(result, points.RuleError) for result in outcomes) == 1
    async with sessionmaker() as s:
        assert await points.balance(s, uid) == 0
        assigned = (await s.scalars(select(PointsAccount).where(PointsAccount.user_id == uid))).all()
        assert len(assigned) == 1
        debits = (await s.scalars(select(PointsEntry.units).where(PointsEntry.units < 0))).all()
        assert debits == [-points.PRICE]


async def test_concurrent_expiry_batches_refund_once(sessionmaker, new_giveaway, monkeypatch):
    monkeypatch.setattr(points, "EXPIRY_BATCH_SIZE", 2)
    gid = await new_giveaway(prize_mode="unique")
    async with points.write() as s:
        await points.load_stock(s, gid, [str(i) for i in range(5)])
        for uid in range(1, 6):
            await points.change(s, uid, points.PRICE, f"fund:{uid}", "测试")
            await points.reserve(s, gid, uid)
            item = await points.reservation(s, gid, uid)
            item.deadline = datetime.now(UTC) - timedelta(seconds=1)
    await asyncio.gather(points.expire_reservations(), points.expire_reservations())
    async with sessionmaker() as s:
        assert len((await s.scalars(points.available(gid))).all()) == 5
        assert [await points.balance(s, uid) for uid in range(1, 6)] == [points.PRICE] * 5


async def test_shop_excludes_live_regular_stock_but_accepts_recovered_codes(
    sessionmaker, new_giveaway
):
    gid = await new_giveaway(prize_mode="unique")
    async with points.write() as s:
        s.add_all([
            PrizeCode(giveaway_id=gid, tier_name="A", code="open"),
            PrizeCode(giveaway_id=gid, tier_name="A", code="used", claimed_count=1),
            PrizeCode(giveaway_id=gid, tier_name="A", code="released", withdrawn_at=datetime.now(UTC)),
        ])
        assert await points.load_stock(s, None, ["open", "used", "released"]) == 1
        assert (await s.scalar(points.available(None))).code == "released"
