from __future__ import annotations

from collections import OrderedDict
from unittest.mock import AsyncMock

import pytest

from bot.callbacks.factories import ClaimCb
from bot.db.models import GiveawayStatus
from bot.db.prize_repo import CLAIM_ALREADY, CLAIM_EMPTY, CLAIM_OK, SHARED_CAP
from bot.db.repo import GiveawayView, get_giveaway, log_winners
from bot.handlers import prize as prize_handlers
from bot.services import prize as prize_service
from bot.services.notifier import _claim_keyboard

ADMIN_ID = 424242
TIER = "Steam card"


@pytest.fixture
def winning_giveaway(sessionmaker, new_giveaway):
    async def create(mode, *winner_ids):
        gid = await new_giveaway(
            prize_mode=mode, prize_tiers=[{"name": TIER, "count": len(winner_ids)}]
        )
        async with sessionmaker() as session:
            gw = await get_giveaway(session, gid)
            gw.status = GiveawayStatus.finished
            await log_winners(session, gid, [(user_id, TIER) for user_id in winner_ids])
            await session.commit()
        return gid

    return create


@pytest.mark.asyncio
async def test_unique_codes_are_handed_out_exactly_once(winning_giveaway) -> None:
    gid = await winning_giveaway("unique", 1001, 1002, 1003)
    assert await prize_service.add_codes(gid, TIER, ["AAA-1", "BBB-2"]) == 2

    first = await prize_service.claim(gid, 1001, TIER)
    second = await prize_service.claim(gid, 1002, TIER)
    third = await prize_service.claim(gid, 1003, TIER)

    assert first.status == CLAIM_OK
    assert second.status == CLAIM_OK
    assert {first.code, second.code} == {"AAA-1", "BBB-2"}
    assert third.status == CLAIM_EMPTY

    stock = await prize_service.stock(gid)
    assert stock[TIER].total == 2
    assert stock[TIER].claimed == 2
    assert stock[TIER].remaining == 0


@pytest.mark.asyncio
async def test_second_claim_by_the_same_winner_is_idempotent(winning_giveaway) -> None:
    gid = await winning_giveaway("unique", 1001)
    await prize_service.add_codes(gid, TIER, ["ONLY-ONE"])

    first = await prize_service.claim(gid, 1001, TIER)
    again = await prize_service.claim(gid, 1001, TIER)

    assert first.status == CLAIM_OK
    assert again.status == CLAIM_ALREADY
    prizes = await prize_service.claimed_by(1001)
    assert [p.code for p in prizes] == ["ONLY-ONE"]

    # The counter must not move on a rejected claim.
    stock = await prize_service.stock(gid)
    assert stock[TIER].claimed == 1


@pytest.mark.asyncio
async def test_shared_text_is_readable_by_every_winner(winning_giveaway) -> None:
    gid = await winning_giveaway("shared", 1001, 2002)
    await prize_service.add_codes(
        gid, TIER, ["USE-THIS-CODE"], max_claims=prize_service.max_claims_for("shared")
    )

    first = await prize_service.claim(gid, 1001, TIER)
    second = await prize_service.claim(gid, 2002, TIER)

    assert first.code == second.code == "USE-THIS-CODE"
    stock = await prize_service.stock(gid)
    assert stock[TIER].total == SHARED_CAP
    assert stock[TIER].claimed == 2


@pytest.mark.asyncio
async def test_add_codes_skips_blanks_and_duplicates_in_one_batch(sessionmaker, new_giveaway) -> None:
    gid = await new_giveaway(prize_mode="unique")
    added = await prize_service.add_codes(gid, TIER, ["  A  ", "A", "", "   ", "B"])
    assert added == 2


@pytest.mark.asyncio
async def test_only_current_winners_hold_a_tier(winning_giveaway) -> None:
    gid = await winning_giveaway("unique", 1001)
    tiers = [{"name": TIER, "count": 1}]
    assert await prize_service.won_tiers(gid, 1001, tiers) == [TIER]
    assert await prize_service.won_tiers(gid, 9999, tiers) == []


def _view(gid: int, mode: str) -> GiveawayView:
    return GiveawayView(
        id=gid,
        creator_id=ADMIN_ID,
        title="R&D key",
        status=GiveawayStatus.finished,
        chat_id=None,
        message_id=None,
        turnstile_required=False,
        prize_mode=mode,
        prize_tiers=({"name": TIER, "count": 1},),
    )


def test_claim_keyboard_only_exists_for_self_service_giveaways() -> None:
    assert _claim_keyboard(_view(7, "none"), TIER, "en") is None

    keyboard = _claim_keyboard(_view(7, "unique"), TIER, "en")
    assert keyboard is not None
    packed = keyboard.inline_keyboard[0][0].callback_data
    parsed = ClaimCb.unpack(packed)
    assert parsed.giveaway_id == 7
    assert parsed.tier_index == 0

    # A tier that no longer exists yields no button instead of a broken one.
    assert _claim_keyboard(_view(7, "unique"), "gone", "en") is None


@pytest.mark.asyncio
async def test_accepted_claim_sends_the_code_and_warns_the_host_once(
    bot, winning_giveaway, press_delivery
) -> None:
    prize_handlers._warned.clear()
    gid = await winning_giveaway("unique", 1001, 1002, 1003)
    await prize_service.add_codes(gid, TIER, ["CODE-9"])

    for uid in (1001, 1002, 1003):
        await prize_handlers._send_claim_offer(bot, gid, uid, 0)
        prompt = bot.sent.pop()
        assert "CODE-9" not in prompt[1]
        await press_delivery(prompt)

    assert "CODE-9" in next(body for uid, body, _ in bot.sent if uid == 1001)
    for uid in (1002, 1003):
        assert any(chat == uid and "暂时发完" in body for chat, body, _ in bot.sent)
    assert sum(chat == ADMIN_ID for chat, _, _ in bot.sent) == 1


async def test_stock_alert_cache_expires_and_stays_bounded(bot, monkeypatch):
    warned = OrderedDict()
    now = 10.0
    monkeypatch.setattr(prize_handlers, "_warned", warned)
    monkeypatch.setattr(prize_handlers, "monotonic", lambda: now)
    monkeypatch.setattr(prize_handlers, "_MAX_STOCK_ALERTS", 2)
    for gid in (1, 2, 3, 3):
        await prize_handlers._warn_creator(bot, gid, ADMIN_ID, TIER)
    assert list(warned) == [(2, TIER), (3, TIER)]
    assert len(bot.sent) == 3

    now += prize_handlers.CLAIM_WINDOW.total_seconds()
    await prize_handlers._warn_creator(bot, 3, ADMIN_ID, TIER)
    assert list(warned) == [(3, TIER)]
    assert len(bot.sent) == 4

    monkeypatch.setattr(bot, "send_message", AsyncMock(side_effect=TimeoutError))
    await prize_handlers._warn_creator(bot, 4, ADMIN_ID, TIER)
    assert (4, TIER) not in warned
