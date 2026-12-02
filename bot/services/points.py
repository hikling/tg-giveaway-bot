"""积分以十分之一分为单位。独立写操作先取得 SQLite 写锁再读取余额和库存。"""

from __future__ import annotations

import re
import secrets
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from functools import lru_cache

from sqlalchemy import String, cast, func, insert, literal, or_, select, text, true
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from bot.db.base import get_sessionmaker
from bot.db.models import (
    Blacklist,
    CardTable,
    Giveaway,
    GiveawayStatus,
    GroupSpeech,
    PointsAccount,
    PointsAwardBatch,
    PointsEntry,
    PointsGroup,
    PointsWallet,
    ShopAccount,
)
from bot.db.prize_repo import code_delivered_as_regular_prize, new_unique_codes
from bot.db.repo import blacklist_ids, claim_giveaway, is_blacklisted
from bot.prize_policy import CLAIM_WINDOW
from bot.utils.prize_input import normalize_codes

PRICE = 200
DAILY_LIMIT = 5
BEIJING = timezone(timedelta(hours=8))
SPEECH_CACHE_SIZE = 32768
SPEECH_RECORD_COOLDOWN = timedelta(minutes=30)
ACTIVE_SPEECH_WINDOW = timedelta(days=7)
EXPIRY_BATCH_SIZE = 64
_AMOUNT_RE = re.compile(r"[0-9]{1,5}(?:\.[0-9])?")


class RuleError(ValueError):
    pass


def parse_units(value: str) -> int | None:
    if not _AMOUNT_RE.fullmatch(value):
        return None
    whole, _, fraction = value.partition(".")
    units = int(whole) * 10 + int(fraction or "0")
    return units if 1 <= units <= 100_000 else None


def fmt(units: int) -> str:
    whole, fraction = divmod(abs(units), 10)
    sign = "-" if units < 0 else ""
    return f"{sign}{whole}.{fraction}" if fraction else f"{sign}{whole}"


def day_start(now: datetime) -> datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)


@asynccontextmanager
async def write():
    async with get_sessionmaker()() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        yield session
        await session.commit()


async def balance(s, uid):
    return await s.scalar(select(PointsWallet.units).where(PointsWallet.user_id == uid)) or 0


async def change(s, uid, units, key, reason, *, created_at=None):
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
    s.add(PointsEntry(key=key, user_id=uid, units=units, reason=reason, created_at=created_at))
    await s.flush()
    return True


async def transfer(chat_id: int, message_id: int, sender_id: int, recipient_id: int, units: int) -> bool:
    if units <= 0 or sender_id == recipient_id:
        raise RuleError("请向其他用户转入正数积分。")
    key = f"transfer:{chat_id}:{message_id}"
    async with write() as s:
        if await s.get(PointsEntry, f"{key}:out") is not None:
            return False
        if await blacklist_ids(s, (sender_id, recipient_id)):
            raise RuleError("转账双方均须符合积分系统的使用条件。")
        now = datetime.now(UTC)
        start = day_start(now)
        received_today = await s.scalar(select(PointsEntry.key).where(
            PointsEntry.user_id == recipient_id,
            PointsEntry.reason == "积分转入",
            PointsEntry.created_at >= start,
            PointsEntry.created_at < start + timedelta(days=1),
        ).limit(1))
        if received_today is not None:
            raise RuleError("对方今天已收过一笔转账。每天最多收一次，北京时间零点刷新。")
        await change(s, sender_id, -units, f"{key}:out", "积分转出", created_at=now)
        await change(s, recipient_id, units, f"{key}:in", "积分转入", created_at=now)
    return True


def speech_key(uid, when):
    return f"speech:{uid}:{day_start(when).date()}"


@lru_cache(maxsize=1)
def _recorded_speech(sessionmaker) -> OrderedDict[tuple[int, int], datetime]:
    # A replacement database starts cold. Only committed speech timestamps enter this cache.
    return OrderedDict()


def clear_speech_cache(chat: int | None = None) -> None:
    cache = _recorded_speech(get_sessionmaker())
    if chat is None:
        cache.clear()
        return
    for key in [entry for entry in cache if entry[0] == chat]:
        cache.pop(key, None)


def _as_utc(when: datetime) -> datetime:
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


async def _upsert_group_speech(s, chat: int, uid: int, when: datetime) -> None:
    row = await s.get(GroupSpeech, (chat, uid))
    if row is None:
        s.add(GroupSpeech(chat_id=chat, user_id=uid, last_spoke_at=when))
    elif row.last_spoke_at < when:
        row.last_spoke_at = when


def _remember_speech(cache: OrderedDict[tuple[int, int], datetime], key: tuple[int, int], when: datetime) -> None:
    cache[key] = when
    cache.move_to_end(key)
    if len(cache) > SPEECH_CACHE_SIZE:
        cache.popitem(last=False)


async def record_speech(chat: int, uid: int, when: datetime) -> None:
    """记录已开启积分群的成员发言时间，供 7 天活跃奖励统计，不直接加分。"""
    when = _as_utc(when)
    sm = get_sessionmaker()
    cache = _recorded_speech(sm)
    key = (chat, uid)
    cached_at = cache.get(key)
    if cached_at is not None and when >= cached_at and when - cached_at < SPEECH_RECORD_COOLDOWN:
        cache.move_to_end(key)
        return
    async with sm() as s:
        group = await s.get(PointsGroup, chat)
        if not group or await is_blacklisted(s, uid):
            return
        if group.enabled_at is not None and when < group.enabled_at:
            return
        row = await s.get(GroupSpeech, key)
        if row is not None and row.last_spoke_at >= when - SPEECH_RECORD_COOLDOWN:
            _remember_speech(cache, key, max(when, row.last_spoke_at))
            return
    async with write() as s:
        group = await s.get(PointsGroup, chat)
        if not group or await is_blacklisted(s, uid):
            return
        if group.enabled_at is not None and when < group.enabled_at:
            return
        await _upsert_group_speech(s, chat, uid, when)
    _remember_speech(cache, key, when)


async def check_in(chat: int, uid: int, when: datetime) -> tuple[bool, int] | None:
    """在已开启积分的群内响应「签到」：每天每人在所有群限领 1 次 +1 分。"""
    when = _as_utc(when)
    key = speech_key(uid, when)
    sm = get_sessionmaker()
    async with sm() as s:
        group = await s.get(PointsGroup, chat)
        if not group or await is_blacklisted(s, uid):
            return None
    async with write() as s:
        group = await s.get(PointsGroup, chat)
        if not group or await is_blacklisted(s, uid):
            return None
        if group.enabled_at is not None and when < group.enabled_at:
            return None
        await _upsert_group_speech(s, chat, uid, when)
        added = await change(s, uid, 10, key, "每日签到")
        total = await balance(s, uid)
    _remember_speech(_recorded_speech(sm), (chat, uid), when)
    return added, total


async def begin_award(s, chat_id: int, message_id: int) -> str | None:
    """Use the same write transaction for the command receipt and all credits."""
    if await s.get(PointsAwardBatch, (chat_id, message_id)) is not None:
        return None
    batch_key = f"active7d:{chat_id}:{message_id}"
    # Pre-upgrade awards have ledger entries but no batch receipt. This indexed
    # prefix lookup detects earlier processing without replaying its recipients.
    earlier = await s.scalar(select(PointsEntry.key).where(
        PointsEntry.key.op("GLOB")(f"{batch_key}:*"),
    ).limit(1))
    s.add(PointsAwardBatch(chat_id=chat_id, message_id=message_id))
    return None if earlier else batch_key


async def award_recent_speakers(
    s, chat_ids: list[int] | None, units: int, batch_key: str, *, now: datetime | None = None
) -> int:
    """给近 7 天活跃的非黑名单成员加分。未指定群时使用全部积分群。"""
    if chat_ids == [] or units <= 0:
        return 0
    awarded_at = now or datetime.now(UTC)
    cutoff = awarded_at - ACTIVE_SPEECH_WINDOW
    entry_key = literal(f"{batch_key}:") + cast(GroupSpeech.user_id, String)
    query = select(GroupSpeech.user_id, entry_key.label("entry_key")).join(
        PointsGroup, PointsGroup.chat_id == GroupSpeech.chat_id,
    ).where(
        GroupSpeech.last_spoke_at >= cutoff,
        or_(
            PointsGroup.enabled_at.is_(None),
            GroupSpeech.last_spoke_at >= PointsGroup.enabled_at,
        ),
        GroupSpeech.user_id.not_in(select(Blacklist.user_id)),
        ~select(PointsEntry.key).where(PointsEntry.key == entry_key).exists(),
    )
    if chat_ids is not None:
        query = query.where(GroupSpeech.chat_id.in_(chat_ids))
    eligible = query.distinct().subquery()
    # SQLite's UPSERT parser needs a WHERE clause after INSERT ... SELECT.
    wallets = sqlite_insert(PointsWallet).from_select(
        ["user_id", "units"], select(eligible.c.user_id, literal(units)).where(true()),
    )
    await s.execute(wallets.on_conflict_do_update(
        index_elements=[PointsWallet.user_id],
        set_={"units": PointsWallet.units + wallets.excluded.units},
    ))
    # Keep the ledger insert last so both statements use the same eligible users.
    result = await s.execute(insert(PointsEntry).from_select(
        ["key", "user_id", "units", "reason", "created_at"],
        select(
            eligible.c.entry_key, eligible.c.user_id, literal(units), literal("7天活跃奖励"),
            literal(awarded_at, type_=PointsEntry.created_at.type),
        ),
    ))
    return result.rowcount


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
        rows.append("今日签到：" + ("已签到" if credited else "未签到"))
        entries = await s.scalars(
            select(PointsEntry)
            .where(PointsEntry.user_id == uid)
            .order_by(PointsEntry.created_at.desc())
            .limit(10)
        )
        rows.extend(f"{e.reason}　{fmt(e.units)} 分" for e in entries)
    return "\n".join(rows)


async def load_shop_stock(s, codes):
    """向独立的平时积分兑换奖池录入库存，仅在兑换池内部去重。"""
    codes = normalize_codes(codes)
    if not codes or any(len(code) > 2000 for code in codes):
        raise RuleError("请每行填写一个账户，每条最多 2000 字。")
    existing = set()
    for start in range(0, len(codes), 500):
        batch = codes[start:start + 500]
        existing.update(
            await s.scalars(select(ShopAccount.code).where(ShopAccount.code.in_(batch)))
        )
    new_codes = [code for code in codes if code not in existing]
    for code in new_codes:
        s.add(ShopAccount(code=code))
    return len(new_codes)


async def load_stock(s, gid, codes):
    if gid is None:
        return await load_shop_stock(s, codes)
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


def available_shop():
    return select(ShopAccount).where(
        ShopAccount.user_id.is_(None),
        ShopAccount.claimed_at.is_(None),
    )


def available(gid):
    if gid is None:
        return available_shop()
    return select(PointsAccount).where(
        PointsAccount.giveaway_id == gid,
        PointsAccount.user_id.is_(None),
        PointsAccount.claimed_at.is_(None),
        ~code_delivered_as_regular_prize(PointsAccount.code),
    )


async def daily_used(s, uid, now):
    return await s.scalar(
        select(func.count())
        .select_from(ShopAccount)
        .where(
            ShopAccount.user_id == uid,
            ShopAccount.claimed_at >= day_start(now),
        )
    )


async def redeem(uid, receipt):
    async with write() as s:
        return await redeem_account(s, uid, receipt)


async def redeem_account(s, uid, receipt):
    if await is_blacklisted(s, uid):
        raise RuleError("当前无法兑换。")
    key = f"shop:{uid}:{receipt}"
    prior = await s.scalar(select(ShopAccount).where(ShopAccount.receipt == key))
    if prior:
        if prior.user_id == uid and prior.claimed_at is not None:
            return prior.code
        raise RuleError("本次兑换记录不完整，请联系管理员核对。")
    now = datetime.now(UTC)
    if await daily_used(s, uid, now) >= DAILY_LIMIT:
        raise RuleError("今天的兑换名额已用完，北京时间零点刷新。")
    item = await s.scalar(available_shop().order_by(ShopAccount.id).limit(1))
    if not item:
        raise RuleError("兑换库存已用完。")
    if not await change(s, uid, -PRICE, key, "兑换咕咕嘎嘎号"):
        raise RuleError("本次兑换记录不完整，请联系管理员核对。")
    item.user_id, item.claimed_at, item.receipt = uid, now, key
    return item.code


async def release_guarantee_to_shop(s, gid: int, count: int) -> int:
    """将已结束抽奖的空闲保底账户转入独立的积分兑换奖池。"""
    rows = list(
        await s.scalars(
            available(gid)
            .where(~select(ShopAccount.id).where(ShopAccount.code == PointsAccount.code).exists())
            .order_by(PointsAccount.id)
            .limit(count)
        )
    )
    for row in rows:
        s.add(ShopAccount(code=row.code))
        await s.delete(row)
    return len(rows)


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
        PointsAccount.giveaway_id == gid,
        PointsAccount.user_id.is_not(None),
        PointsAccount.claimed_at.is_(None),
    ))
    for item in items:
        if item.user_id in valid:
            item.deadline = deadline
            item.notify_after = datetime.now(UTC)
        else:
            await refund(s, item)


async def expire_reservations():
    due = select(PointsAccount).where(
        PointsAccount.giveaway_id.is_not(None),
        PointsAccount.claimed_at.is_(None),
        PointsAccount.deadline <= datetime.now(UTC),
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
    if item.claimed_at and not item.deadline - CLAIM_WINDOW <= item.claimed_at < item.deadline:
        return None
    if not item.claimed_at:
        now = datetime.now(UTC)
        if now < item.deadline - CLAIM_WINDOW:
            return None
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
        bundle = await collect_bundle(s, gid, uid)
        return bundle.text if bundle is not None else None


@dataclass(frozen=True)
class ClaimedBundle:
    text: str
    missing_regular_tier: str | None = None


async def collect_bundle(s, gid, uid) -> ClaimedBundle | None:
    """Return the private receipt for a guarantee and any current regular win."""
    from bot.db import prize_repo

    gw = await claim_giveaway(s, gid, GiveawayStatus.finished)
    if not gw or gw.publishing or gw.prize_mode != "unique" or await is_blacklisted(s, uid):
        return None
    lines = await _collect_guarantee(s, gid, uid)
    if not lines:
        return None
    awards = await prize_repo.current_winner_claims(s, gid, uid)
    tier = next(iter(awards), None)
    missing_regular_tier = None
    if tier is not None:
        outcome = await prize_repo.claim_code(s, giveaway_id=gid, user_id=uid, tier_name=tier)
        if outcome.code:
            lines.extend(["🏆 普通中奖账户", outcome.code])
        elif outcome.status == prize_repo.CLAIM_ALREADY:
            history = await prize_repo.my_prizes(s, uid)
            lines.append("🏆 普通中奖账户")
            lines.extend(row.code for row in history if row.giveaway_id == gid)
        elif outcome.status == prize_repo.CLAIM_EMPTY:
            lines.append(f"普通奖品待主办方补货，请稍后重新发送 /claim {gid} 领取。")
            missing_regular_tier = tier
        elif outcome.status == prize_repo.CLAIM_EXPIRED:
            lines.append("普通奖品领取期限已过。")
    return ClaimedBundle("\n".join(lines), missing_regular_tier)
