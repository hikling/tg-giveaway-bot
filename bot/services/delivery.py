"""Resolve a private delivery choice and its stock/points changes in one transaction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape

from sqlalchemy.ext.asyncio import AsyncSession

from bot.db import prize_repo
from bot.db.models import DeliveryDecision, Giveaway, GiveawayStatus
from bot.db.repo import is_blacklisted
from bot.i18n import t
from bot.prize_policy import CLAIM_WINDOW, CLAIM_WINDOW_HOURS, SELF_SERVICE_MODES
from bot.services import points, prize


@dataclass(frozen=True)
class ClaimOffer:
    creator_id: int
    tiers: list[str]
    guarantee_price: int

    @property
    def has_guarantee(self) -> bool:
        return self.guarantee_price > 0


async def claim_offer(s: AsyncSession, gid: int, uid: int, tier_index: int | None) -> ClaimOffer:
    """Read eligibility without assigning an account or consuming a claim."""
    gw = await s.get(Giveaway, gid)
    if not gw:
        raise points.RuleError(t("prize.unknown"))
    now = datetime.now(UTC)
    if gw.status != GiveawayStatus.finished or gw.publishing or not gw.draw_time_reached(now):
        raise points.RuleError(t("prize.not_drawn"))
    if await is_blacklisted(s, uid):
        raise points.RuleError(t("join.banned"))
    if gw.prize_mode not in SELF_SERVICE_MODES:
        raise points.RuleError(t("prize.none_mode"))

    bonus = await points.reservation(s, gid, uid)
    if not points.earned_guarantee(gw, bonus):
        bonus = None
    tiers = gw.prize_tiers or []
    if tier_index == -1:  # Button on a guarantee notification.
        if not bonus or not bonus.deadline:
            raise points.RuleError(t("prize.not_winner"))
    elif tier_index is not None:
        selected = prize.tier_at(tiers, tier_index)
        if selected is None:
            raise points.RuleError(t("prize.unknown"))
        tiers = [selected]

    has_guarantee = bool(
        bonus and bonus.deadline and not bonus.claimed_at
        and bonus.deadline - CLAIM_WINDOW <= now < bonus.deadline
    )
    awards = await prize_repo.current_winner_claims(s, gid, uid)
    held = [tier["name"] for tier in tiers if tier.get("name") in awards]
    open_tiers = [
        name for name in held
        if not awards[name].claimed and awards[name].drawn_at <= now < awards[name].deadline
    ]
    if has_guarantee or open_tiers:
        return ClaimOffer(gw.creator_id, open_tiers, points.guarantee_terms(bonus)[0] if has_guarantee else 0)
    if any(awards[name].drawn_at > now for name in held) or (
        bonus and bonus.deadline and now < bonus.deadline - CLAIM_WINDOW
    ):
        raise points.RuleError(t("prize.not_drawn"))
    if any(awards[name].claimed for name in held) or (bonus and bonus.claimed_at):
        raise points.RuleError(t("prize.already"))
    if held or (bonus and bonus.deadline):
        raise points.RuleError(t("prize.expired", hours=CLAIM_WINDOW_HOURS))
    raise points.RuleError(t("prize.not_winner"))


@dataclass(frozen=True)
class Delivery:
    text: str
    missing_stock: tuple[int, str] | None = None
    # A prompt stays usable only when it did not deliver any part of the award.
    retry_after_restock: bool = False


async def _accept_claim(s: AsyncSession, gid: int, uid: int, tier_index: int | None) -> Delivery:
    offer = await claim_offer(s, gid, uid, tier_index)
    if offer.has_guarantee:
        bundle = await points.collect_bundle(s, gid, uid)
        if bundle:
            missing = (offer.creator_id, bundle.missing_regular_tier) if bundle.missing_regular_tier else None
            return Delivery(escape(bundle.text), missing_stock=missing)

    missing = None
    for tier in offer.tiers:
        result = await prize_repo.claim_code(s, giveaway_id=gid, user_id=uid, tier_name=tier)
        if result.status == prize_repo.CLAIM_OK:
            return Delivery(t("prize.claimed", code=result.code))
        if result.status == prize_repo.CLAIM_ALREADY:
            raise points.RuleError(t("prize.already"))
        if result.status == prize_repo.CLAIM_EMPTY:
            missing = (offer.creator_id, tier)
    if missing:
        return Delivery(t("prize.empty"), missing_stock=missing, retry_after_restock=True)
    raise points.RuleError(t("prize.expired", hours=CLAIM_WINDOW_HOURS))


async def decide(
    uid: int, message_id: int, *, accepted: bool, gid: int | None, tier_index: int | None
) -> Delivery:
    async with points.write() as s:
        previous = await s.get(DeliveryDecision, (uid, message_id))
        if previous is not None:
            key = "delivery.accepted" if previous.accepted else "delivery.declined"
            raise points.RuleError(t(key))

        if not accepted:
            if gid is not None:
                bonus = await points.reservation(s, gid, uid)
                if bonus and bonus.deadline and not bonus.claimed_at:
                    await points.refund(s, bonus)
            result = Delivery(t("delivery.shop"))
        elif gid is None:
            code = await points.redeem_account(s, uid, message_id)
            result = Delivery("🎁 已兑换咕咕嘎嘎号\n<code>" + escape(code) + "</code>")
        else:
            result = await _accept_claim(s, gid, uid, tier_index)

        if not result.retry_after_restock:
            s.add(DeliveryDecision(user_id=uid, message_id=message_id, accepted=accepted))
        return result
