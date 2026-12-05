import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from bot.callbacks.factories import GuaranteeCb, LegacyGuaranteeCb
from bot.db import base
from bot.db.models import (
    Giveaway,
    GiveawayStatus,
    PointsAccount,
    PrizeClaim,
    PrizeCode,
    ShopAccount,
)
from bot.db.repo import ban_user, delete_participations, log_winners
from bot.services import delivery, points, prize
from tests.test_poetry import cq, handler


async def test_upgrade_adds_partner_link_and_preserves_single_account_reservations(tmp_path):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE points_accounts (
                id INTEGER PRIMARY KEY, code TEXT UNIQUE, giveaway_id INTEGER, user_id BIGINT,
                deadline DATETIME, claimed_at DATETIME, notify_after DATETIME, receipt TEXT UNIQUE,
                UNIQUE (giveaway_id, user_id)
            );
            INSERT INTO points_accounts (id, code, giveaway_id, user_id, receipt)
            VALUES (1, 'old-stock', 5, 12, 'reserve:old');
        """)
    url = "sqlite+aiosqlite:///" + path.as_posix()
    for _ in range(2):
        await base.init_db(url)
        try:
            async with base.get_sessionmaker()() as session:
                item = await points.reservation(session, 5, 12)
                assert item.code == "old-stock" and points.guarantee_terms(item) == (200, 1)
        finally:
            await base.get_engine().dispose()
            base._engine = base._sessionmaker = None


async def record_old_delivery(session, gid, code, uid=91):
    # An old claim can exist even when the stock counter was not updated.
    stock = PrizeCode(giveaway_id=gid, tier_name="Steam card", code=code)
    session.add(stock)
    await session.flush()
    session.add(PrizeClaim(giveaway_id=gid, user_id=uid, tier_name="Steam card", code_id=stock.id))


async def test_closing_reservations_keeps_all_pages_in_the_draw_transaction(sessionmaker, new_giveaway, monkeypatch):
    gid = await new_giveaway()
    monkeypatch.setattr(points, "EXPIRY_BATCH_SIZE", 2)
    async with points.write() as s:
        s.add_all([PointsAccount(giveaway_id=gid, code=f"test-{uid}", user_id=uid,
                                 receipt=f"reserve:{uid}") for uid in range(1, 6)])
    valid = {1, 3, 5}
    with pytest.raises(RuntimeError, match="interrupted"):
        async with points.write() as s:
            await points.close_pool(s, gid, valid)
            raise RuntimeError("interrupted draw")
    async with points.write() as s:
        for uid in range(1, 6):
            assert (await points.reservation(s, gid, uid)).deadline is None
            assert await points.balance(s, uid) == 0
        await points.close_pool(s, gid, valid)
    async with sessionmaker() as s:
        for uid in valid:
            assert (await points.reservation(s, gid, uid)).deadline is not None
        for uid in (2, 4):
            assert await points.reservation(s, gid, uid) is None
            assert await points.balance(s, uid) == points.LEGACY_GUARANTEE_PRICE


async def test_old_button_requires_new_price_confirmation_and_two_available_codes(sessionmaker, new_giveaway, bot):
    gid = await new_giveaway(prize_mode="unique")
    async with points.write() as session:
        await points.change(session, 12, 300, "fund", "测试")
        await points.load_stock(session, gid, ["first"])
    await handler("on_join")(cq(bot, 12), LegacyGuaranteeCb(giveaway_id=gid))
    assert "30 积分" in bot.sent[-1][1]
    assert bot.sent[-1][2]["reply_markup"].inline_keyboard[-1][0].callback_data == GuaranteeCb(giveaway_id=gid).pack()
    await handler("on_join")(cq(bot, 12), GuaranteeCb(giveaway_id=gid))
    async with points.write() as session:
        assert await points.balance(session, 12) == 300
        assert await points.reservation(session, gid, 12) is None
        await points.load_stock(session, gid, ["second"])
    await handler("on_join")(cq(bot, 12), GuaranteeCb(giveaway_id=gid))
    async with sessionmaker() as session:
        assert await points.balance(session, 12) == 0
        assert await session.scalar(points.available(gid)) is None


@pytest.mark.parametrize("spare", [True, False])
async def test_paired_claim_replaces_conflicting_partner_or_refunds_whole_pair(sessionmaker, due_giveaway, bot, spare):
    from tests.test_prize_safety import _handler, _message

    gid = await due_giveaway(prize_mode="unique")
    async with points.write() as session:
        await points.change(session, 12, 300, "fund", "测试")
        await points.load_stock(session, gid, ["first", "second", *(["spare"] if spare else [])])
        await points.reserve(session, gid, 12)
        await points.close_pool(session, gid, {12})
        (await session.get(Giveaway, gid)).status = GiveawayStatus.finished
        await record_old_delivery(session, gid, "second")
    result = await delivery.decide(12, 11, accepted=True, gid=gid, tier_index=-1)
    assert ("first" in result.text) == spare
    assert ("spare" in result.text) == spare
    assert "second" not in result.text
    async with sessionmaker() as session:
        assert await points.balance(session, 12) == (0 if spare else 300)
    if spare:
        await _handler("on_myprizes")(_message(12), bot, None)
        assert "first" in bot.sent[-1][1] and "spare" in bot.sent[-1][1] and "second" not in bot.sent[-1][1]


async def test_used_regular_code_blocks_guarantee_but_not_independent_shop(
    sessionmaker, new_giveaway,
):
    gid = await new_giveaway(prize_mode="unique")
    async with points.write() as s:
        await record_old_delivery(s, gid, "old-shop", 91)
        await record_old_delivery(s, gid, "old-bonus", 92)
        s.add(ShopAccount(code="old-shop"))
        s.add(PointsAccount(giveaway_id=gid, code="old-bonus"))
        await points.change(s, 12, points.PRICE * 2, "fund", "测试")
    inventory = (await prize.stock(gid))["Steam card"]
    assert (inventory.total, inventory.claimed, inventory.remaining) == (2, 2, 0)
    with pytest.raises(points.RuleError, match="名额"):
        async with points.write() as s:
            await points.reserve(s, gid, 12)
    assert await points.redeem(12, 1) == "old-shop"
    async with sessionmaker() as s:
        assert await points.balance(s, 12) == points.PRICE


@pytest.mark.parametrize("spare", [True, False])
async def test_paid_legacy_reservation_replaced_or_refunded_once(
    sessionmaker, due_giveaway, spare,
):
    gid = await due_giveaway(prize_mode="unique", end_at=datetime.now(UTC) - timedelta(days=2))
    async with points.write() as s:
        await points.change(s, 12, points.PRICE, "fund", "测试")
        await points.load_stock(s, gid, ["old-bonus", "replacement"] if spare else ["old-bonus"])
        item = await s.scalar(points.available(gid).order_by(PointsAccount.id))
        item.user_id, item.receipt = 12, "reserve:legacy"
        await points.change(s, 12, -200, item.receipt, "旧版保底")
        item.deadline = datetime.now(UTC) + timedelta(hours=1)
        (await s.get(Giveaway, gid)).status = GiveawayStatus.finished
        await record_old_delivery(s, gid, item.code)
        await log_winners(s, gid, [(12, "Steam card")])
        s.add(PrizeCode(giveaway_id=gid, tier_name="Steam card", code="normal-win"))
    result = await delivery.decide(12, 42, accepted=True, gid=gid, tier_index=-1)
    assert "old-bonus" not in result.text and "normal-win" in result.text
    assert ("replacement" if spare else "已退回 20 积分") in result.text
    with pytest.raises(points.RuleError):
        await delivery.decide(12, 42, accepted=True, gid=gid, tier_index=-1)
    async with sessionmaker() as s:
        assert await points.balance(s, 12) == (0 if spare else points.PRICE)
        item = await points.reservation(s, gid, 12)
        if spare:
            assert item.code == "replacement" and item.claimed_at
        else:
            assert not item


async def test_cross_giveaway_regular_dedup_handles_old_and_new_rows(sessionmaker, due_giveaway):
    first = await due_giveaway(prize_mode="unique")
    second = await due_giveaway(prize_mode="unique")
    assert await prize.add_codes(first, "Steam card", ["same"]) == 1
    assert await prize.add_codes(second, "Steam card", ["same", "different"]) == 1
    async with points.write() as s:
        s.add(PrizeCode(giveaway_id=second, tier_name="Steam card", code="same"))
        for gid, uid in [(first, 1), (second, 2)]:
            (await s.get(Giveaway, gid)).status = GiveawayStatus.finished
            await log_winners(s, gid, [(uid, "Steam card")])
    outcomes = await asyncio.gather(
        prize.claim(first, 1, "Steam card"), prize.claim(second, 2, "Steam card"),
    )
    assert [result.code for result in outcomes] == ["same", "different"]


async def test_ban_refunds_unfinished_paid_registration_once(sessionmaker, new_giveaway, bot):
    gid = await new_giveaway(prize_mode="unique")
    async with points.write() as s:
        await points.change(s, 12, points.GUARANTEE_PRICE, "fund", "测试")
        await points.load_stock(s, gid, ["bonus-1", "bonus-2"])
    await handler("on_join")(cq(bot, 12), GuaranteeCb(giveaway_id=gid))
    async with points.write() as s:
        assert await points.balance(s, 12) == 0
        await ban_user(s, 12)
        for _ in range(2):
            assert await delete_participations(s, 12) == 0
        assert await points.balance(s, 12) == points.GUARANTEE_PRICE
        assert await points.reservation(s, gid, 12) is None


async def test_rejected_paid_registration_releases_writer_before_telegram_reply(
    sessionmaker, new_giveaway, bot,
):
    gid = await new_giveaway(prize_mode="unique")
    query = cq(bot, 12)

    async def reply(*args, **kwargs):
        async with points.write() as s:
            await points.change(s, 34, 10, "other-account", "测试")

    query.answer = AsyncMock(side_effect=reply)
    await asyncio.wait_for(handler("on_join")(query, GuaranteeCb(giveaway_id=gid)), timeout=3)
    query.answer.assert_awaited_once()
    async with sessionmaker() as s:
        assert await points.balance(s, 34) == 10
