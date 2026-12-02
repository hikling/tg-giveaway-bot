"""积分以十分之一分为单位。独立写操作先取得 SQLite 写锁再读取余额和库存。"""

from __future__ import annotations

import secrets
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from functools import lru_cache

from sqlalchemy import func, select, text

from bot.db.base import get_sessionmaker
from bot.db.models import (
    Blacklist,
    CardTable,
    Giveaway,
    GiveawayStatus,
    PointsAccount,
    PointsEntry,
    PointsGroup,
    PointsWallet,
)
from bot.db.prize_repo import code_delivered_as_regular_prize, new_unique_codes
from bot.db.repo import claim_giveaway, is_blacklisted
from bot.prize_policy import CLAIM_WINDOW
from bot.utils.prize_input import normalize_codes

PRICE = 200
DAILY_LIMIT = 3
BEIJING = timezone(timedelta(hours=8))
SPEECH_CACHE_SIZE = 32768
EXPIRY_BATCH_SIZE = 64


class RuleError(ValueError):
    pass


def fmt(units: int) -> str:
    whole, fraction = divmod(abs(units), 10)
    sign = "-" if units < 0 else ""
    return f"{sign}{whole}.{fraction}" if fraction else f"{sign}{whole}"


def day_start(now: datetime) -> datetime:
    return now.astimezone(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)


@asynccontextmanager
async def write():
    async with get_sessionmaker()() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        yield session
        await session.commit()


async def balance(s, uid):
    return await s.scalar(select(PointsWallet.units).where(PointsWallet.user_id == uid)) or 0


async def change(s, uid, units, key, reason):
    if await s.get(PointsEntry, key):
        return False
    wallet = await s.get(PointsWallet, uid)
    total = (wallet.units if wallet else 0) + units
    if total < 0:
        raise RuleError("可用积分不足。")
    if wallet is None:
        s.add(PointsWallet(user_id=uid, units=total))
    else:
        wallet.units = total
    s.add(PointsEntry(key=key, user_id=uid, units=units, reason=reason))
    await s.flush()
    return True


def speech_key(uid, when):
    return f"speech:{uid}:{day_start(when).date()}"


@lru_cache(maxsize=1)
def _credited_speech(sessionmaker) -> OrderedDict[str, None]:
    # A replacement database starts cold. Only committed credits enter this cache.
    return OrderedDict()


async def credit_speech(chat, uid, when):
    key = speech_key(uid, when)
    sm = get_sessionmaker()
    cache = _credited_speech(sm)
    if key in cache:
        cache.move_to_end(key)
        return
    async with sm() as s:
        enabled, credited, banned = (await s.execute(select(
            select(PointsGroup.chat_id).where(PointsGroup.chat_id == chat).exists(),
            select(PointsEntry.key).where(PointsEntry.key == key).exists(),
            select(Blacklist.user_id).where(Blacklist.user_id == uid).exists(),
        ))).one()
    if not credited:
        if not enabled or banned:
            return
        async with write() as s:
            if not await s.get(PointsGroup, chat) or await is_blacklisted(s, uid):
                return
            await change(s, uid, 10, key, "每日文字发言")
    cache[key] = None
    if len(cache) > SPEECH_CACHE_SIZE:
        cache.popitem(last=False)


async def eligible_count(s):
    return await s.scalar(
        select(func.count())
        .select_from(PointsWallet)
        .where(PointsWallet.units >= PRICE, PointsWallet.user_id.not_in(select(Blacklist.user_id)))
    )


async def wallet_text(s, uid, private):
    rows = [f"💰 当前可用积分：{fmt(await balance(s, uid))} 分"]
    table = await s.scalar(select(CardTable).where(CardTable.active == 1))
    if table and any(p[0] == uid for p in table.players):
        rows.append(f"🎮 本局已锁定 {fmt(table.stake)} 分")
    if private:
        credited = await s.get(PointsEntry, speech_key(uid, datetime.now(UTC)))
        rows.append("今日发言积分：" + ("已领取" if credited else "未领取"))
        entries = await s.scalars(
            select(PointsEntry)
            .where(PointsEntry.user_id == uid)
            .order_by(PointsEntry.created_at.desc())
            .limit(10)
        )
        rows.extend(f"{e.reason}　{fmt(e.units)} 分" for e in entries)
    return "\n".join(rows)


async def load_stock(s, gid, codes):
    if gid is not None:
        gw = await s.get(Giveaway, gid)
        if not gw or gw.status != GiveawayStatus.running or gw.prize_mode != "unique":
            raise RuleError("请选择进行中的一人一码抽奖。")
    codes = normalize_codes(codes)
    if not codes or any(len(code) > 2000 for code in codes):
        raise RuleError("请每行填写一个账户，每条最多 2000 字。")
    new_codes = await new_unique_codes(s, gid, codes)
    for code in new_codes:
        s.add(PointsAccount(code=code, giveaway_id=gid))
    return len(new_codes)


def available(gid):
    return select(PointsAccount).where(
        PointsAccount.giveaway_id == gid, PointsAccount.user_id.is_(None),
        PointsAccount.claimed_at.is_(None), ~code_delivered_as_regular_prize(PointsAccount.code),
    )


async def daily_used(s, uid, now):
    return await s.scalar(
        select(func.count())
        .select_from(PointsAccount)
        .where(
            PointsAccount.giveaway_id.is_(None),
            PointsAccount.user_id == uid,
            PointsAccount.claimed_at >= day_start(now),
        )
    )


async def redeem(uid, receipt):
    async with write() as s:
        return await redeem_account(s, uid, receipt)


async def redeem_account(s, uid, receipt):
    if await is_blacklisted(s, uid):
        raise RuleError("当前无法兑换。")
    key = f"shop:{uid}:{receipt}"
    prior = await s.scalar(select(PointsAccount).where(PointsAccount.receipt == key))
    if prior:
        return prior.code
    now = datetime.now(UTC)
    if await daily_used(s, uid, now) >= DAILY_LIMIT:
        raise RuleError("今天的兑换名额已用完，北京时间零点刷新。")
    item = await s.scalar(available(None).order_by(PointsAccount.id).limit(1))
    if not item:
        raise RuleError("兑换库存已用完。")
    await change(s, uid, -PRICE, key, "兑换咕咕嘎嘎号")
    item.user_id, item.claimed_at, item.receipt = uid, now, key
    return item.code


async def reservation(s, gid, uid):
    return await s.scalar(
        select(PointsAccount).where(PointsAccount.giveaway_id == gid, PointsAccount.user_id == uid)
    )


async def reserve(s, gid, uid):
    if await reservation(s, gid, uid):
        return
    gw = await s.get(Giveaway, gid)
    if gw.prize_mode != "unique":
        raise RuleError("本场未开放账户保底。")
    item = await s.scalar(available(gid).order_by(PointsAccount.id).limit(1))
    if not item:
        raise RuleError("本场保底名额已满，可以选择普通报名。")
    key = "reserve:" + secrets.token_hex(16)
    await change(s, uid, -PRICE, key, f"抽奖 #{gid} 保底")
    item.user_id, item.receipt = uid, key


async def refund(s, item):
    await change(s, item.user_id, PRICE, "refund:" + item.receipt, f"抽奖 #{item.giveaway_id} 保底退款")
    item.user_id = item.receipt = item.deadline = item.notify_after = None


async def refund_failed(s, gid, uid):
    item = await reservation(s, gid, uid)
    if item and not item.claimed_at and not item.deadline:
        await refund(s, item)
        return True
    return False


async def close_pool(s, gid, valid):
    deadline = datetime.now(UTC) + CLAIM_WINDOW
    items = await s.scalars(select(PointsAccount).where(
        PointsAccount.giveaway_id == gid, PointsAccount.user_id.is_not(None)
    ))
    for item in items:
        if item.user_id in valid:
            item.deadline = deadline
            item.notify_after = datetime.now(UTC)
        else:
            await refund(s, item)


async def expire_reservations():
    due = select(PointsAccount).where(
        PointsAccount.claimed_at.is_(None), PointsAccount.deadline <= datetime.now(UTC)
    ).order_by(PointsAccount.deadline, PointsAccount.id)
    async with get_sessionmaker()() as s:
        if not await s.scalar(due.with_only_columns(PointsAccount.id).limit(1)):
            return
    while True:
        async with write() as s:
            items = list(await s.scalars(due.limit(EXPIRY_BATCH_SIZE)))
            for item in items:
                await refund(s, item)
        if len(items) < EXPIRY_BATCH_SIZE:
            return


async def _collect_guarantee(s, gid, uid):
    """Call under the finished giveaway lock; never disclose an unearned reservation."""
    item = await reservation(s, gid, uid)
    if not item or not item.deadline:
        return None
    if not item.claimed_at:
        now = datetime.now(UTC)
        if now >= item.deadline:
            await refund(s, item)
            return None
        if await s.scalar(select(code_delivered_as_regular_prize(item.code))):
            replacement = await s.scalar(available(gid).order_by(PointsAccount.id).limit(1))
            if replacement is None:
                await refund(s, item)
                return ["保底账户库存异常，已退回 20 积分。"]
            receipt, deadline = item.receipt, item.deadline
            item.user_id = item.receipt = item.deadline = item.notify_after = None
            await s.flush()
            replacement.user_id, replacement.receipt, replacement.deadline = uid, receipt, deadline
            item = replacement
        item.claimed_at = now
        item.notify_after = None
    return ["🎁 保底账户", item.code]


async def claim_bundle(gid, uid):
    async with write() as s:
        return await collect_bundle(s, gid, uid)


async def collect_bundle(s, gid, uid):
    """Return the private receipt for a guarantee and any current regular win."""
    from bot.db import prize_repo

    gw = await claim_giveaway(s, gid, GiveawayStatus.finished)
    if not gw or gw.publishing or await is_blacklisted(s, uid):
        return None
    lines = await _collect_guarantee(s, gid, uid)
    if not lines:
        return None
    awards = await prize_repo.current_winner_claims(s, gid, uid)
    tier = next(iter(awards), None)
    if tier is not None:
        outcome = await prize_repo.claim_code(s, giveaway_id=gid, user_id=uid, tier_name=tier)
        if outcome.code:
            lines.extend(["🏆 普通中奖账户", outcome.code])
        elif outcome.status == prize_repo.CLAIM_ALREADY:
            history = await prize_repo.my_prizes(s, uid)
            lines.append("🏆 普通中奖账户")
            lines.extend(row.code for row in history if row.giveaway_id == gid)
        elif outcome.status == prize_repo.CLAIM_EMPTY:
            lines.append("普通奖品待主办方补货，请稍后再次领取。")
        elif outcome.status == prize_repo.CLAIM_EXPIRED:
            lines.append("普通奖品领取期限已过。")
    return "\n".join(lines)
