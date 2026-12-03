from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select

from bot.db.base import get_engine, init_db
from bot.db.models import GroupSpeech, PointsAccount, PointsEntry, PointsGroup, PrizeCode, ShopAccount
from bot.services import points


async def test_reloaded_speech_cache_uses_the_persisted_timestamp(sessionmaker):
    when = datetime.now(UTC)
    async with sessionmaker.begin() as session:
        session.add(PointsGroup(chat_id=-1))
        session.add(GroupSpeech(chat_id=-1, user_id=100, last_spoke_at=when))
    await points.record_speech(-1, 100, when + timedelta(minutes=29))
    await points.record_speech(-1, 100, when + timedelta(minutes=30))
    async with sessionmaker() as session:
        assert (await session.get(GroupSpeech, (-1, 100))).last_spoke_at == when + timedelta(minutes=30)


async def test_redemption_quota_counts_only_the_requested_beijing_day(sessionmaker):
    start = datetime(2026, 10, 3, 16, tzinfo=UTC)
    times = (start - timedelta(seconds=1), start, start + timedelta(hours=23), start + timedelta(days=1))
    async with sessionmaker.begin() as session:
        session.add_all([ShopAccount(code=str(i), user_id=100, claimed_at=timestamp) for i, timestamp in enumerate(times)])
    async with sessionmaker() as session:
        assert await points.daily_used(session, 100, start + timedelta(hours=1)) == 2


async def test_upgrade_keeps_outstanding_gate_and_indexes_wallet_history(sessionmaker):
    from bot.db.base import _apply_lightweight_migrations

    async with get_engine().begin() as conn:
        await conn.exec_driver_sql("DROP INDEX ix_points_entries_history")
        await conn.exec_driver_sql("DROP TABLE join_gate_restrictions")
        await conn.exec_driver_sql(
            "CREATE TABLE join_gate_restrictions (chat_id BIGINT, user_id BIGINT, until_timestamp BIGINT, "
            "expires_at DATETIME, prompt_message_id BIGINT, join_message_id BIGINT, PRIMARY KEY (chat_id, user_id))"
        )
        await conn.exec_driver_sql("INSERT INTO join_gate_restrictions VALUES (-1, 72, 12345, NULL, 11, 12)")
        for _ in range(2):
            await _apply_lightweight_migrations(conn)
        saved = (await conn.exec_driver_sql(
            "SELECT until_timestamp, prompt_message_id, join_message_id, retry_at FROM join_gate_restrictions"
        )).one()
        assert tuple(saved) == (12345, 11, 12, None)
        plan = await conn.exec_driver_sql(
            "EXPLAIN QUERY PLAN SELECT units, reason FROM points_entries WHERE user_id = 72 "
            "ORDER BY created_at DESC LIMIT 10"
        )
        assert any("ix_points_entries_history" in row[-1] for row in plan)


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
        assert await points.balance(s, 101) == 10
        assert await points.balance(s, 102) == 5


async def test_shop_and_guarantee_compete_for_one_balance(sessionmaker, new_giveaway):
    gid = await new_giveaway(prize_mode="unique")
    uid = 71
    async with points.write() as s:
        await points.change(s, uid, points.GUARANTEE_PRICE, "fund", "测试")
        await points.load_stock(s, None, ["shop"])
        await points.load_stock(s, gid, ["guarantee", "second"])

    async def guarantee():
        async with points.write() as s:
            await points.reserve(s, gid, uid)

    outcomes = await asyncio.gather(points.redeem(uid, 1), guarantee(), return_exceptions=True)
    assert sum(isinstance(result, points.RuleError) for result in outcomes) == 1
    async with sessionmaker() as s:
        guarantee_assigned = (
            await s.scalars(select(PointsAccount).where(PointsAccount.user_id == uid))
        ).all()
        shop_assigned = (
            await s.scalars(select(ShopAccount).where(ShopAccount.user_id == uid))
        ).all()
        assert len(guarantee_assigned) + len(shop_assigned) == 1
        debits = (await s.scalars(select(PointsEntry.units).where(PointsEntry.units < 0))).all()
        assert debits == [-points.GUARANTEE_PRICE if guarantee_assigned else -points.PRICE]
        assert await points.balance(s, uid) == points.GUARANTEE_PRICE + sum(debits)


async def test_concurrent_expiry_batches_refund_once(sessionmaker, new_giveaway, monkeypatch):
    monkeypatch.setattr(points, "EXPIRY_BATCH_SIZE", 2)
    gid = await new_giveaway(prize_mode="unique")
    async with points.write() as s:
        await points.load_stock(s, gid, [str(i) for i in range(10)])
        for uid in range(1, 6):
            await points.change(s, uid, points.GUARANTEE_PRICE, f"fund:{uid}", "测试")
            await points.reserve(s, gid, uid)
            item = await points.reservation(s, gid, uid)
            item.deadline = datetime.now(UTC) - timedelta(seconds=1)
    await asyncio.gather(points.expire_reservations(), points.expire_reservations())
    async with sessionmaker() as s:
        assert len((await s.scalars(points.available(gid))).all()) == 10
        assert [await points.balance(s, uid) for uid in range(1, 6)] == [points.GUARANTEE_PRICE] * 5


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
        await conn.execute(text("INSERT INTO shop_accounts (code) VALUES ('legacy-claimed')"))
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


async def test_migration_preserves_conflicting_claim_histories(sessionmaker):
    from bot.db.base import _apply_lightweight_migrations

    when = datetime.now(UTC)
    async with sessionmaker.begin() as s:
        s.add_all([PointsAccount(code="overlap", user_id=21, claimed_at=when, receipt="shop:21:1"),
                   ShopAccount(code="overlap", user_id=22, claimed_at=when, receipt="shop:22:1")])
    with pytest.raises(RuntimeError, match="冲突"):
        async with get_engine().begin() as conn:
            await _apply_lightweight_migrations(conn)
    async with sessionmaker() as s:
        assert (await s.scalar(select(ShopAccount))).user_id == 22
        assert (await s.scalar(select(PointsAccount))).user_id == 21


async def test_partially_recorded_accounts_stay_out_of_available_stock(sessionmaker, new_giveaway):
    gid = await new_giveaway(prize_mode="unique")
    async with points.write() as session:
        session.add_all([
            ShopAccount(code="old-shop", receipt="shop:81:9"),
            PointsAccount(code="old-bonus", giveaway_id=gid, receipt="reserve:legacy"),
        ])
        await points.load_stock(session, gid, ["fresh-a", "fresh-b"])
        await points.load_stock(session, None, ["fresh-shop"])
        await points.change(session, 81, 500, "opening:81", "测试")
    async with points.write() as session:
        await points.reserve(session, gid, 81)
        assert (await points.reservation(session, gid, 81)).code == "fresh-a"
    assert await points.redeem(81, 10) == "fresh-shop"
