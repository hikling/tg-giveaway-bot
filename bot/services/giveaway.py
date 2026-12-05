from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from aiogram import Bot
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db.base import get_sessionmaker
from bot.db.models import (
    Blacklist,
    Giveaway,
    GiveawayCreationRequest,
    GiveawayPost,
    GiveawayStatus,
    Participant,
    RerollRequest,
    WinnerLog,
)
from bot.db.prize_repo import add_codes as store_codes
from bot.db.prize_repo import claimed_user_ids, has_claim, stock_by_tier
from bot.db.repo import (
    GiveawayView,
    TierShortfall,
    claim_giveaway,
    count_participants,
    create_giveaway,
    current_winner_ids,
    get_giveaway,
    invalidate_undrawn_winners,
    log_winners,
    queue_final_posts,
    replace_tier_winners,
    set_giveaway_message,
)
from bot.services.notifier import publish_winners, queue_announcement, winner_delivery_lock
from bot.services.points import close_pool, load_stock
from bot.utils.antiabuse import draw_indices, make_commit
from bot.utils.prize_input import normalize_codes
from bot.utils.rng import sample_winners

log = logging.getLogger("bot.services.giveaway")


async def get_creation(creator_id: int, request_id: str) -> Giveaway | None:
    async with get_sessionmaker()() as session:
        record = await session.get(GiveawayCreationRequest, (creator_id, request_id))
        return await session.get(Giveaway, record.giveaway_id) if record else None


async def create(
    *,
    creator_id: int,
    title: str,
    description: str,
    prize_tiers: list[dict],
    required_channels: list[str],
    end_at: datetime,
    turnstile_required: bool,
    prize_mode: str = "unique",
    required_groups: list[str] | None = None,
    draw_mode: str = "time",
    target_participants: int | None = None,
    publishing: bool = False,
    destinations: list[tuple[int, str]] | None = None,
    initial_codes: list[tuple[str, list[str]]] | None = None,
    request_id: str | None = None,
    guarantee_codes: list[str] | None = None,
) -> Giveaway:
    if prize_mode != "unique":
        raise ValueError("新抽奖仅支持一人一码发奖。")
    # Commit before the giveaway exists in public: the hash ships in the post,
    # the seed is only revealed after the draw, so the draw can be replayed.
    if draw_mode not in {"time", "count", "either"}:
        raise ValueError("无效的开奖方式")
    if draw_mode != "time" and (
        target_participants is None or not 1 <= target_participants <= 1_000_000_000
    ):
        raise ValueError("满人开奖人数必须为正整数")
    seed, commit = make_commit()
    sm = get_sessionmaker()
    async with sm() as session:
        gw = await create_giveaway(
            session,
            creator_id=creator_id,
            title=title,
            description=description,
            prize_tiers=prize_tiers,
            required_channels=required_channels,
            required_groups=required_groups or [],
            draw_mode=draw_mode,
            target_participants=target_participants,
            publishing=publishing,
            end_at=end_at,
            turnstile_required=turnstile_required,
            prize_mode=prize_mode,
            draw_seed=seed,
            draw_commit=commit,
        )
        for chat_id, label in dict(destinations or []).items():
            session.add(GiveawayPost(giveaway_id=gw.id, chat_id=chat_id, label=label))
        for tier_name, codes in initial_codes or []:
            added = await store_codes(
                session,
                gw.id,
                tier_name,
                codes,
                max_claims=1,
            )
            if prize_mode == "unique" and added < len(normalize_codes(codes)):
                raise ValueError("同一场抽奖的多个奖项不能录入同一个独立码。")
        if guarantee_codes:
            codes = normalize_codes(guarantee_codes)
            if await load_stock(session, gw.id, codes) != len(codes):
                raise ValueError("保底账户与已有库存重复，请核对。")
        if request_id is not None:
            session.add(
                GiveawayCreationRequest(
                    creator_id=creator_id, request_id=request_id, giveaway_id=gw.id
                )
            )
        await session.commit()
        return gw


async def attach_message(giveaway_id: int, chat_id: int, message_id: int) -> None:
    sm = get_sessionmaker()
    async with sm() as session:
        await set_giveaway_message(session, giveaway_id, chat_id, message_id)
        await session.commit()


async def cancel(giveaway_id: int, *, bot: Bot | None = None) -> bool:
    from bot.services.publication import cancel_post_count_sync, refresh_canceled_posts

    sm = get_sessionmaker()
    async with sm() as session:
        gw = await claim_giveaway(
            session,
            giveaway_id,
            GiveawayStatus.running,
            new_status=GiveawayStatus.canceled,
        )
        if gw is None:
            return False
        gw.publishing = False
        await queue_final_posts(session, gw)
        await close_pool(session, giveaway_id, set())
        await session.commit()
    cancel_post_count_sync(giveaway_id)
    if bot is not None:
        await refresh_canceled_posts(bot, giveaway_id)
    return True


def _tier_count(prize_tiers: list[dict] | None, tier_name: str) -> int:
    for tier in prize_tiers or []:
        if str(tier.get("name")) == tier_name:
            return int(tier.get("count", 0) or 0)
    return 0


class RerollError(RuntimeError):
    """Why a reroll was refused.  The handler turns this into user text."""


async def _draw_pool(session: AsyncSession, giveaway_id: int) -> tuple[list[int], str]:
    """Keep only eligible IDs in memory; the published digest covers all verified IDs."""
    query = (
        select(Participant.user_id, Blacklist.user_id)
        .outerjoin(Blacklist, Blacklist.user_id == Participant.user_id)
        .where(Participant.giveaway_id == giveaway_id, Participant.verified.is_(True))
        .order_by(Participant.user_id)
        .execution_options(yield_per=512)
    )
    eligible = []
    digest = hashlib.sha256()
    rows = await session.stream(query)
    try:
        first_batch = True
        async for batch in rows.partitions(512):
            if not first_batch:
                digest.update(b",")
            first_batch = False
            digest.update(",".join(str(uid) for uid, _ in batch).encode("ascii"))
            eligible.extend(uid for uid, banned in batch if banned is None)
    finally:
        await rows.close()
    return eligible, digest.hexdigest()


def _pick_tier(
    eligible: list[int],
    tier_name: str,
    count: int,
    already: set[int],
    *,
    seed: str | None = None,
    salt_suffix: str = "",
) -> tuple[list[int], TierShortfall | None]:
    """Draw from ordered eligible IDs, excluding people who have already won."""
    pool = [uid for uid in eligible if uid not in already] if already else eligible
    if seed:
        # Deterministic by construction: the same seed, tier and pool always
        # produce the same winners, which is what makes the public commit
        # meaningful.  Falling back to SystemRandom is only for giveaways
        # created before commit-reveal existed.
        indices = draw_indices(f"{seed}|{tier_name}{salt_suffix}", len(pool), count)
        picked = [pool[i] for i in indices]
    else:
        picked = sample_winners(pool, count)
    if len(picked) < count:
        return picked, TierShortfall(tier=tier_name, requested=count, granted=len(picked))
    return picked, None


async def reroll_tier(
    giveaway_id: int, tier_name: str, bot: Bot, *, request_key: str | None = None,
) -> tuple[list[tuple[int, str]], TierShortfall | None]:
    """Re-draw one tier of a **finished** giveaway.

    The old implementation happily re-ran on a running giveaway, which
    published winners early and then let the timer draw again - and it drew
    from the full pool with no memory of previous winners, so one user could
    win every tier and the same tier could be "rerolled" into itself.  Now:

    * only a finished giveaway may be rerolled;
    * a tier whose prize has been claimed cannot be rerolled;
    * the previous draw is stamped ``replaced_at`` (audit trail kept);
    * current winners of other tiers are excluded;
    * blacklisted users are excluded.
    """
    async with winner_delivery_lock(giveaway_id):
        return await _reroll_tier(giveaway_id, tier_name, bot, request_key=request_key)


async def _reroll_tier(
    giveaway_id: int, tier_name: str, bot: Bot, *, request_key: str | None,
) -> tuple[list[tuple[int, str]], TierShortfall | None]:
    sm = get_sessionmaker()
    async with sm() as session:
        gw = await claim_giveaway(session, giveaway_id, GiveawayStatus.finished)
        if gw is None:
            existing = await get_giveaway(session, giveaway_id)
            if existing is None:
                return [], None
            raise RerollError(existing.status.value)
        if gw.publishing or not gw.draw_time_reached(datetime.now(UTC)):
            raise RerollError("running")
        if request_key is not None and await session.get(RerollRequest, request_key):
            raise RerollError("already_processed")

        count = _tier_count(gw.prize_tiers, tier_name)
        if count <= 0:
            raise RerollError("no_such_tier")
        if await has_claim(session, giveaway_id=giveaway_id, tier_name=tier_name):
            raise RerollError("claimed")

        eligible, digest = await _draw_pool(session, giveaway_id)
        if request_key is not None:
            session.add(RerollRequest(request_key=request_key, giveaway_id=giveaway_id))

        # Everyone already holding a live win, *including* the tier being
        # rerolled (its rows are about to be superseded).
        winners_elsewhere = await current_winner_ids(session, giveaway_id)
        winners_elsewhere.update(await claimed_user_ids(session, giveaway_id))
        # Preserve the historical salt derived from the previous winner count.
        # The announcement publishes its identifier for deterministic replay.
        prior_count = await session.scalar(select(func.count(WinnerLog.id)).where(
            WinnerLog.giveaway_id == giveaway_id, WinnerLog.tier_name == tier_name,
        ))
        replay_id = prior_count + 1
        picked, shortfall = _pick_tier(
            eligible,
            tier_name,
            count,
            winners_elsewhere,
            seed=gw.draw_seed,
            salt_suffix=f"|r{replay_id}",
        )

        if not picked:
            await session.commit()
            return [], shortfall
        if gw.prize_mode == "unique":
            stock = (await stock_by_tier(session, giveaway_id)).get(tier_name)
            if stock is None or stock.remaining < len(picked):
                raise RerollError("insufficient_stock")
        await replace_tier_winners(session, giveaway_id, tier_name)
        picks = [(uid, tier_name) for uid in picked]
        await log_winners(session, giveaway_id, picks)
        view = GiveawayView.of(gw)
        await queue_announcement(
            session, view, len(picks), reason="reroll",
            shortfalls=[shortfall] if shortfall is not None else [],
            reveal_round=replay_id, pool_digest=digest,
        )
        await session.commit()

    await publish_winners(bot, view, picks)
    return picks, shortfall


@dataclass(frozen=True)
class DrawResult:
    giveaway: GiveawayView
    winners: list[tuple[int, str]]


async def _draw_locked(session: AsyncSession, gw: Giveaway) -> DrawResult:
    """调用方已取得抽奖写锁；开奖状态、名单和最后一次报名一起提交。"""
    await invalidate_undrawn_winners(session, gw.id)
    gw.status = GiveawayStatus.finished
    await queue_final_posts(session, gw)
    eligible, digest = await _draw_pool(session, gw.id)
    picks: list[tuple[int, str]] = []
    already_awarded = await claimed_user_ids(session, gw.id)
    shortfalls: list[TierShortfall] = []
    for tier in gw.prize_tiers or []:
        name = str(tier.get("name", "")) or "?"
        count = int(tier.get("count", 0) or 0)
        if count <= 0:
            continue
        picked, shortfall = _pick_tier(
            eligible, name, count, already_awarded, seed=gw.draw_seed
        )
        picks.extend((uid, name) for uid in picked)
        already_awarded.update(picked)
        if shortfall is not None:
            shortfalls.append(shortfall)
    await close_pool(session, gw.id, set(eligible))
    await log_winners(session, gw.id, picks)
    view = GiveawayView.of(gw)
    await queue_announcement(session, view, len(picks), shortfalls=shortfalls, pool_digest=digest)
    return DrawResult(view, picks)


async def draw_if_full(session: AsyncSession, gid: int) -> DrawResult | None:
    """只在持有抽奖写锁的事务内调用，避免满额后又接纳额外用户。"""
    gw = await get_giveaway(session, gid)
    if (
        gw is None
        or gw.status != GiveawayStatus.running
        or gw.publishing
        or gw.draw_mode not in {"count", "either"}
        or not gw.target_participants
    ):
        return None
    count = await count_participants(session, gid, exclude_blacklisted=True)
    if count < gw.target_participants:
        return None
    return await _draw_locked(session, gw)


async def publish_draw(bot: Bot, result: DrawResult) -> None:
    """Publish a committed result while holding its winner delivery lock."""
    await publish_winners(bot, result.giveaway, result.winners)


async def finalize_and_publish(giveaway_id: int, bot: Bot) -> None:
    async with winner_delivery_lock(giveaway_id):
        async with get_sessionmaker()() as session:
            gw = await claim_giveaway(session, giveaway_id, GiveawayStatus.running)
            # Recheck the stored deadline after obtaining the write lock.
            if (
                gw is None
                or gw.publishing
                or (gw.draw_mode or "time") not in {"time", "either"}
                or gw.end_at > datetime.now(UTC)
            ):
                return
            result = await _draw_locked(session, gw)
            await session.commit()
        await publish_draw(bot, result)


async def restore_count_draw(giveaway_id: int, bot: Bot) -> None:
    async with winner_delivery_lock(giveaway_id):
        async with get_sessionmaker()() as session:
            gw = await claim_giveaway(session, giveaway_id, GiveawayStatus.running)
            if gw is None:
                return
            result = await draw_if_full(session, giveaway_id)
            await session.commit()
        if result:
            await publish_draw(bot, result)
