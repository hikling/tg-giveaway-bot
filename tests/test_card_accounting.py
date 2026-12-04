import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import CommandObject
from sqlalchemy import func, select

from bot.db.base import _apply_lightweight_migrations, get_engine
from bot.db.models import CardTable, PointsEntry
from bot.handlers.points import build_points_router
from bot.services import cards, points
from tests.test_card_posts import photo_bot
from tests.test_points import game_setup


async def test_upgrade_indexes_pending_notices_without_scanning_announced_history(sessionmaker):
    async with get_engine().begin() as conn:
        await conn.exec_driver_sql("DROP INDEX ix_card_tables_pending_notice")
        await _apply_lightweight_migrations(conn)
        plan = await conn.exec_driver_sql(
            "EXPLAIN QUERY PLAN SELECT id FROM card_tables WHERE announced IS 0 AND active IS NULL "
            "AND (retry_at IS NULL OR retry_at <= CURRENT_TIMESTAMP) ORDER BY id LIMIT 20"
        )
        assert any("ix_card_tables_pending_notice" in row[-1] for row in plan)


@pytest.mark.parametrize("failure", [TimeoutError(), TelegramForbiddenError("sendPhoto", "forbidden")])
async def test_failed_opener_releases_seat_and_global_slot(sessionmaker, failure):
    await game_setup(2)
    table_id = await cards.open_table(-1, 1, "牛牛", 2, 1, "甲")
    bot = photo_bot(400)
    bot.send_photo.side_effect = failure
    with pytest.raises(type(failure)):
        await cards.publish(bot, table_id)
    # Even if a timed-out Telegram request was delivered, that button is inert.
    with pytest.raises(points.RuleError):
        await cards.join_table(-1, table_id, 2, "乙", message_id=100)
    await cards.announce_pending(bot)
    await cards.announce_pending(bot)
    async with sessionmaker() as s:
        assert await points.balance(s, 1) == await points.balance(s, 2) == 200
        assert (await s.get(CardTable, table_id)).announced
    assert await cards.open_table(-2, 1, "牛牛", 2, 1, "甲") != table_id
    bot.send_message.assert_awaited_once()


async def test_close_group_during_join_refunds_each_seat_once(sessionmaker):
    await game_setup(4)
    tid = await cards.open_table(-1, 1, "牛牛", 1, 1, "甲")
    await cards.publish(photo_bot(500), tid)
    assert await cards.join_table(-1, tid, 2, "乙", message_id=100)
    assert not await cards.join_table(-1, tid, 2, "乙", message_id=100)
    with pytest.raises(points.RuleError):
        await cards.join_table(-1, tid, 3, "丙", message_id=999)

    group_config = next(
        h.callback for h in build_points_router().message.handlers
        if h.callback.__name__ == "group_config"
    )
    msg = SimpleNamespace(chat=SimpleNamespace(type="group", id=-1), answer=AsyncMock())

    async def join_or_closed():
        with suppress(points.RuleError):
            await cards.join_table(-1, tid, 3, "丙", message_id=100)

    await asyncio.gather(
        join_or_closed(), group_config(msg, CommandObject(command="pointsgroup", args="off"))
    )
    await group_config(msg, CommandObject(command="pointsgroup", args="off"))
    await cards.settle_due(restart=True)
    with pytest.raises(points.RuleError):
        await cards.join_table(-1, tid, 4, "丁", message_id=100)
    async with sessionmaker() as s:
        table = await s.get(CardTable, tid)
        assert not table.active and "散桌" in table.result
        assert all([await points.balance(s, uid) == 200 for uid in range(1, 5)])
        assert await s.scalar(
            select(func.count(PointsEntry.key)).where(PointsEntry.reason == "散桌退款")
        ) == len(table.players)


async def test_slow_announcement_does_not_hold_next_tables_stakes(sessionmaker):
    await game_setup(2)
    tid = await cards.open_table(-1, 1, "牛牛", 1, 1, "甲")
    await cards.settle_due(restart=True)
    entered, released = asyncio.Event(), asyncio.Event()

    async def slow_send(*args, message_thread_id=None):
        entered.set()
        await released.wait()
        return SimpleNamespace(message_id=99)

    bot = SimpleNamespace(send_message=slow_send)
    notice = asyncio.create_task(cards.announce_pending(bot))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        next_id = await cards.open_table(-2, 2, "牛牛", 2, 2, "乙")
        async with points.write() as s:
            next_table = await s.get(CardTable, next_id)
            next_table.closes_at = datetime.now(UTC) - timedelta(seconds=1)
        await asyncio.wait_for(cards.settle_due(), timeout=5)
        async with sessionmaker() as s:
            assert not (await s.get(CardTable, next_id)).active
            assert await points.balance(s, 2) == 200
    finally:
        released.set()
        await notice
    async with sessionmaker() as s:
        assert (await s.get(CardTable, tid)).announced


async def test_last_points_cannot_fund_both_a_seat_and_a_redemption(sessionmaker):
    await game_setup(2)
    tid = await cards.open_table(-1, 10, "牛牛", 2, 1, "甲")
    await cards.publish(photo_bot(600), tid)
    async with points.write() as s:
        await points.load_stock(s, None, ["测试奖品"])
    joined, redeemed = await asyncio.gather(
        cards.join_table(-1, tid, 2, "乙", message_id=100),
        points.redeem(2, "private-message-9"),
        return_exceptions=True,
    )
    async with sessionmaker() as s:
        seated = any(uid == 2 for uid, _ in (await s.get(CardTable, tid)).players)
        stock_available = bool(await s.scalar(points.available(None)))
        if joined is True:
            assert isinstance(redeemed, points.RuleError)
            assert seated and stock_available and await points.balance(s, 2) == 180
        else:
            assert isinstance(joined, points.RuleError) and redeemed == "测试奖品"
            assert not seated and not stock_available and await points.balance(s, 2) == 0


async def test_legacy_game_closes_and_refunds_each_seat_once(sessionmaker):
    await game_setup(3)
    with pytest.raises(points.RuleError, match="仅支持斗牛"):
        await cards.open_table(-1, 1, "花花", 2, 1, "甲")

    tid = await cards.open_table(-1, 1, "牛牛", 2, 1, "甲")
    bot = photo_bot(700)
    await cards.publish(bot, tid)
    await cards.join_table(-1, tid, 2, "乙", message_id=100)
    async with sessionmaker.begin() as session:
        table = await session.get(CardTable, tid)
        table.kind = "花花"
    with pytest.raises(points.RuleError, match="已停止报名"):
        await cards.join_table(-1, tid, 3, "丙", message_id=100)

    await asyncio.gather(cards.settle_due(), cards.settle_due(restart=True))
    await cards.announce_pending(bot)
    await cards.announce_pending(bot)
    bot.edit_message_caption.assert_awaited_once()
    assert bot.edit_message_caption.await_args.kwargs["reply_markup"] is None
    async with sessionmaker() as session:
        table = await session.get(CardTable, tid)
        assert not table.active and "旧牌桌已关闭" in table.result
        assert all([await points.balance(session, uid) == 200 for uid in (1, 2, 3)])
        assert await session.scalar(
            select(func.count(PointsEntry.key)).where(PointsEntry.reason == "散桌退款")
        ) == 2
    assert await cards.open_table(-2, 1, "牛牛", 1, 3, "丙") != tid
