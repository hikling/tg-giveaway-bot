from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select

from bot.db.base import get_engine, init_db
from bot.db.models import PointsAccount, PointsEntry, PointsGroup, PrizeCode, ShopAccount
from bot.services import points


async def test_only_committed_speech_record_skips_later_database_access(sessionmaker, monkeypatch):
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
            await points.record_speech(-1, 10, when)

    await points.record_speech(-1, 10, when)
    engine = sessionmaker.kw["bind"].sync_engine

    def unexpected_query(*args):
        pytest.fail("Repeat speech within cooldown should not touch the database")

    event.listen(engine, "before_cursor_execute", unexpected_query)
    try:
        for _ in range(20):
            await points.record_speech(-1, 10, when + timedelta(minutes=1))
    finally:
        event.remove(engine, "before_cursor_execute", unexpected_query)
    async with sessionmaker() as s:
        assert await points.balance(s, 10) == 0


async def test_daily_cache_eviction_rechecks_durable_receipt(sessionmaker, monkeypatch):
    monkeypatch.setattr(points, "SPEECH_CACHE_SIZE", 1)
    async with points.write() as s:
        s.add(PointsGroup(chat_id=-5))
    today = datetime.now(UTC)
    for uid in (101, 102, 101):
        await points.check_in(-5, uid, today)
    await points.check_in(-5, 101, today + timedelta(days=1))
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
        guarantee_assigned = (
            await s.scalars(select(PointsAccount).where(PointsAccount.user_id == uid))
        ).all()
        shop_assigned = (
            await s.scalars(select(ShopAccount).where(ShopAccount.user_id == uid))
        ).all()
        assert len(guarantee_assigned) + len(shop_assigned) == 1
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


async def test_shop_and_giveaway_pools_are_independent_and_dedup_internally(
    sessionmaker, new_giveaway
):
    from bot.services import prize

    gid = await new_giveaway(prize_mode="unique")
    async with points.write() as s:
        s.add_all([
            PrizeCode(giveaway_id=gid, tier_name="Steam card", code="open"),
            PrizeCode(giveaway_id=gid, tier_name="Steam card", code="used", claimed_count=1),
            PrizeCode(
                giveaway_id=gid,
                tier_name="Steam card",
                code="released",
                withdrawn_at=datetime.now(UTC),
            ),
        ])
        await points.load_stock(s, gid, ["baodi-only"])
        # 平时积分兑换池与抽奖奖池（普通奖项与保底池）完全独立，互不查重，但兑换池自身会去重。
        assert await points.load_stock(
            s, None, ["open", "used", "released", "baodi-only", "open"]
        ) == 4
        assert len((await s.scalars(points.available_shop())).all()) == 4

    # 抽奖普通奖项录入与保底录入也不受兑换池已有同码的影响，仅内部防重。
    assert await prize.add_codes(gid, "Steam card", ["open", "baodi-only", "shop-copy"]) == 1
    async with points.write() as s:
        assert await points.load_stock(s, None, ["shop-copy"]) == 1
        assert await points.load_stock(s, gid, ["shop-copy", "extra-baodi"]) == 1


async def test_init_db_migrates_legacy_shop_rows_from_points_accounts(sessionmaker):
    from sqlalchemy import text

    async with get_engine().begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO points_accounts (code, giveaway_id, user_id, claimed_at, receipt) "
                "VALUES ('legacy-idle', NULL, NULL, NULL, NULL), "
                "('legacy-claimed', NULL, 707, '2026-12-01 01:00:00', 'shop:707:5')"
            )
        )
    await init_db(get_engine().url.render_as_string())
    async with sessionmaker() as s:
        assert await s.scalar(select(PointsAccount).where(PointsAccount.giveaway_id.is_(None))) is None
        migrated = {row.code: row for row in await s.scalars(select(ShopAccount))}
        assert set(migrated) == {"legacy-idle", "legacy-claimed"}
        assert migrated["legacy-claimed"].user_id == 707
        assert migrated["legacy-claimed"].receipt == "shop:707:5"
