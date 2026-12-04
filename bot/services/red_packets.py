"""Group red packets using the shared points wallet and ledger."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from itertools import pairwise
from typing import NamedTuple
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from pydantic import Field
from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from bot.db.base import get_sessionmaker
from bot.db.models import Blacklist, PointsRedPacket, PointsWallet, ScheduledGroupDeletion
from bot.db.repo import is_blacklisted
from bot.services import points
from bot.utils.esc import esc, telegram_text_length, user_mention
from bot.utils.ids import DatabaseId

SLOTS = 9
STOP = SLOTS
MAX_PASSPHRASE_SHARES = 30
LIFETIME = timedelta(minutes=10)
_refresh_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
log = logging.getLogger(__name__)


class RedPacketButton(CallbackData, prefix="red_packet"):
    packet_id: DatabaseId
    slot: int = Field(ge=0, le=STOP)


def _mine_limit(total_units: int) -> int:
    return total_units * 3 // 10


class ActivePassphrase(NamedTuple):
    packet_id: int
    phrase: str
    panel_id: int
    expires_at: datetime


@lru_cache(maxsize=1)
def _active_phrases(sessionmaker) -> dict[int, ActivePassphrase]:
    return {}


async def restore_passphrases() -> None:
    """Load published packets once, before accepting polling or webhook updates."""
    sm = get_sessionmaker()
    async with sm() as session:
        rows = await session.execute(select(
            PointsRedPacket.chat_id, PointsRedPacket.id, PointsRedPacket.passphrase,
            PointsRedPacket.message_id, PointsRedPacket.expires_at,
        ).where(PointsRedPacket.closed.is_(None), PointsRedPacket.passphrase.is_not(None),
                PointsRedPacket.message_id.is_not(None), PointsRedPacket.expires_at > datetime.now(UTC)))
        active = _active_phrases(sm)
        active.clear()
        active.update((chat_id, ActivePassphrase(*fields)) for chat_id, *fields in rows)


def match_passphrase(chat_id: int, message_id: int, text: str) -> int | None:
    active = _active_phrases(get_sessionmaker()).get(chat_id)
    if active and active.panel_id < message_id and active.phrase == text and active.expires_at > datetime.now(UTC):
        return active.packet_id
    return None


def _forget_passphrase(chat_id: int, packet_id: int) -> None:
    active = _active_phrases(get_sessionmaker())
    if chat_id in active and active[chat_id].packet_id == packet_id:
        del active[chat_id]


def _validate_passphrase(phrase: str, shares: int, units: int) -> None:
    if not phrase or len(phrase) > 64 or any(c.isspace() and c != " " for c in phrase):
        raise points.RuleError("口令须为一行 1～64 个字，中间可以有空格。")
    if (phrase in {"积分", "积分排行榜", "签到", "抢劫"} or phrase.startswith("/")
            or re.match(r"^@[A-Za-z0-9_]+\s+/", phrase)
            or re.match(r"^(?:红包|口令|转账|扣除|打赏)(?:\s|$)|^(?:斗牛|黑白)(?=\s|[0-9]|$)", phrase)):
        raise points.RuleError("这条口令是机器人的群指令，请换一句。")
    if not 2 <= shares <= MAX_PASSPHRASE_SHARES:
        raise points.RuleError(f"口令红包须发 2～{MAX_PASSPHRASE_SHARES} 份，至少留一份奖励。")
    minimum_units = max(shares, 4)
    if not minimum_units <= units <= 100_000:
        raise points.RuleError(f"发 {shares} 份口令红包，总额须为 {points.fmt(minimum_units)}～10000 积分。")


async def open_packet(chat_id: int, command_id: int, sender_id: int, sender_name: str, units: int,
                      blessing: str | None = None, *, passphrase: str | None = None, shares: int = SLOTS):
    blessing = " ".join((blessing or "").split()) or None
    if blessing and len(blessing) > 160:
        raise points.RuleError("红包祝福语最多 160 个字。")
    if passphrase is None and not SLOTS <= units <= 100_000:
        raise points.RuleError("红包总额须为 0.9 至 10000 积分。")
    async with points.write() as session:
        if await session.scalar(select(PointsRedPacket.id).where(
            PointsRedPacket.chat_id == chat_id, PointsRedPacket.command_id == command_id,
        )):
            return None
        if passphrase is not None:
            # A replay of a pre-upgrade command may have just one share.
            passphrase = passphrase.strip()
            _validate_passphrase(passphrase, shares, units)
        if await is_blacklisted(session, sender_id):
            raise points.RuleError("当前无法发红包。")
        now = datetime.now(UTC)
        pending = (await session.scalars(select(PointsRedPacket).where(
            PointsRedPacket.chat_id == chat_id, PointsRedPacket.closed.is_(None),
        ))).all()
        for other in pending:
            if other.expires_at > now:
                if other.passphrase is not None:
                    raise points.RuleError("本群已有口令红包，领完或到期后才能再发。")
                raise points.RuleError("本群已有红包，抢完、到期或由管理员终止后才能再发。")
        for previous in pending:
            await _close(session, previous, "expired")

        if passphrase is None:
            rewards, mines = SLOTS - 1, 1
        else:
            mines = (shares + 9) // 10
            rewards = shares - mines
        cuts = (0, *sorted(secrets.SystemRandom().sample(range(1, units), rewards - 1)), units)
        amounts = [right - left for left, right in pairwise(cuts)]
        # A zero marks a hidden mine. Store its position when opening the packet.
        for _ in range(mines):
            amounts.insert(secrets.randbelow(len(amounts) + 1), 0)
        packet = PointsRedPacket(
            chat_id=chat_id, command_id=command_id, sender_id=sender_id, sender_name=sender_name[:64],
            amounts=amounts, expires_at=now + LIFETIME, blessing=blessing, passphrase=passphrase,
            balance_based_mines=passphrase is not None,
        )
        session.add(packet)
        await session.flush()
        await points.change(session, sender_id, -units, f"red-packet:{packet.id}:open", "发红包")
        return packet


async def bind_message(packet_id: int, message_id: int, *, photo: bool = False) -> None:
    async with points.write() as session:
        packet = await session.get(PointsRedPacket, packet_id)
        if packet.message_id is not None:
            return
        packet.message_id = message_id
        packet.photo_panel = photo
        if packet.passphrase is not None:
            await _queue_input_deletion(session, packet.chat_id, packet.command_id)
        now = datetime.now(UTC)
        if packet.closed is not None:
            packet.refresh_after = now
        elif packet.expires_at <= now:
            await _close(session, packet, "expired")
        else:
            packet.expires_at = now + LIFETIME
    if packet.passphrase is not None and packet.closed is None:
        _active_phrases(get_sessionmaker())[packet.chat_id] = ActivePassphrase(
            packet.id, packet.passphrase, message_id, packet.expires_at,
        )


def unclaimed_units(packet: PointsRedPacket) -> int:
    claimed = {claim["slot"] for claim in packet.claims}
    return sum(amount for slot, amount in enumerate(packet.amounts) if slot not in claimed)


async def _close(session, packet: PointsRedPacket, reason: str) -> None:
    remaining = unclaimed_units(packet)
    if remaining:
        await points.change(session, packet.sender_id, remaining, f"red-packet:{packet.id}:refund", "红包退回")
    packet.closed = reason
    if packet.message_id is not None and packet.refresh_after is None:
        packet.refresh_after = datetime.now(UTC)
    packet.revision += 1


async def cancel_unpublished(packet_id: int) -> None:
    async with points.write() as session:
        packet = await session.get(PointsRedPacket, packet_id)
        if packet is not None and packet.message_id is None and packet.closed is None:
            await _close(session, packet, "failed")


def _active(packet: PointsRedPacket | None, chat_id: int, message_id: int) -> PointsRedPacket:
    if packet is None or packet.chat_id != chat_id or packet.message_id != message_id:
        raise points.RuleError("请在红包原消息上操作。")
    if packet.closed is not None or packet.expires_at <= datetime.now(UTC):
        raise points.RuleError("这个红包已结束。")
    if packet.passphrase is not None:
        raise points.RuleError("请在群内发送口令领取。")
    return packet


async def _claim_context(session, packet_id: int, user_id: int) -> tuple[PointsRedPacket | None, bool, int]:
    # All three lookups use primary keys and observe the same SQLite snapshot.
    blocked = select(Blacklist.user_id).where(Blacklist.user_id == user_id).exists()
    units = select(PointsWallet.units).where(PointsWallet.user_id == user_id).scalar_subquery()
    row = (await session.execute(
        select(PointsRedPacket, blocked, units).where(PointsRedPacket.id == packet_id)
    )).one_or_none()
    if row is None:
        return None, False, 0
    packet, blacklisted, balance = row
    return packet, blacklisted, balance or 0


async def _claimable_slot(
    session, packet_id: int, chat_id: int, message_id: int, slot: int, user_id: int,
) -> tuple[PointsRedPacket, int]:
    if not 0 <= slot < SLOTS:
        raise points.RuleError("无效的红包位置。")
    packet, blacklisted, available = await _claim_context(session, packet_id, user_id)
    packet = _active(packet, chat_id, message_id)
    if user_id == packet.sender_id or blacklisted:
        raise points.RuleError("你不能领取这个红包。")
    if any(claim["user_id"] == user_id for claim in packet.claims):
        raise points.RuleError("你已抢过这个红包。")
    if any(claim["slot"] == slot for claim in packet.claims):
        raise points.RuleError("这个红包格已被抢走。")
    if 0 in packet.amounts and available < 1:
        raise points.RuleError("抢含雷红包至少需要 0.1 积分。")
    return packet, available


async def check_click(packet_id: int, chat_id: int, message_id: int, slot: int, user_id: int) -> None:
    """Reject stale buttons before a network call. The write transaction checks again."""
    async with get_sessionmaker()() as session:
        if slot == STOP:
            _active(await session.get(PointsRedPacket, packet_id), chat_id, message_id)
        else:
            await _claimable_slot(session, packet_id, chat_id, message_id, slot, user_id)


async def grab(packet_id: int, chat_id: int, message_id: int, slot: int, user_id: int, name: str) -> int:
    async with points.write() as session:
        packet, available = await _claimable_slot(session, packet_id, chat_id, message_id, slot, user_id)
        return await _record_claim(session, packet, slot, user_id, name, available)


async def _record_claim(session, packet: PointsRedPacket, slot: int, user_id: int, name: str, available: int) -> int:
    amount = packet.amounts[slot]
    if amount == 0:
        limit = available // 4 if packet.passphrase is not None else available
        if not packet.balance_based_mines:
            # Button packets and earlier passphrase panels advertised a cap based on the pot.
            limit = min(limit, _mine_limit(sum(packet.amounts)))
        amount = -(1 + secrets.randbelow(limit)) if limit else 0
    if amount:
        reason = "红包踩雷回收" if amount < 0 else "抢红包"
        await points.change(session, user_id, amount, f"red-packet:{packet.id}:grab:{slot}", reason)
    packet.claims = [*packet.claims, {"slot": slot, "user_id": user_id, "name": name[:48], "units": amount}]
    if len(packet.claims) == len(packet.amounts):
        packet.closed = "full"
    packet.revision += 1
    if packet.refresh_after is None:
        packet.refresh_after = datetime.now(UTC)
    return amount


async def claim_by_phrase(packet_id: int, chat_id: int, message_id: int, phrase: str, user_id: int, name: str) -> bool:
    """True means this input belongs to a live packet and should be cleaned up."""
    async with points.write() as session:
        packet, blacklisted, available = await _claim_context(session, packet_id, user_id)
        if packet is None or packet.closed is not None or packet.expires_at <= datetime.now(UTC):
            _forget_passphrase(chat_id, packet_id)
            return False
        if (packet.chat_id != chat_id or packet.passphrase != phrase or packet.message_id is None
                or message_id <= packet.message_id):
            return False
        await _queue_input_deletion(session, chat_id, message_id)
        if (user_id == packet.sender_id or blacklisted or (0 in packet.amounts and available < 1)
                or any(c["user_id"] == user_id for c in packet.claims)):
            return True
        slot = len(packet.claims)
        await _record_claim(session, packet, slot, user_id, name, available)
    if packet.closed:
        _forget_passphrase(chat_id, packet_id)
    return True


async def _queue_input_deletion(session, chat_id: int, message_id: int) -> None:
    # Commit cleanup with the payout, including the very last claim before a restart.
    await session.execute(sqlite_insert(ScheduledGroupDeletion).values(
        chat_id=chat_id, message_id=message_id, delete_at=datetime.now(UTC),
    ).on_conflict_do_nothing())


async def stop_packet(packet_id: int, chat_id: int, message_id: int) -> None:
    async with points.write() as session:
        packet = _active(await session.get(PointsRedPacket, packet_id), chat_id, message_id)
        await _close(session, packet, "stopped")


def _claim_name(claim: dict, width: int) -> str:
    label = " ".join(claim["name"].split()) or "群友"
    if len(label) <= width:
        return esc(label)
    shortened = label[:width - 1] + "…"
    return user_mention(claim["user_id"], shortened) if claim.get("user_id") else esc(shortened)


def _render_passphrase(packet: PointsRedPacket, name_width: int) -> str:
    count = len(packet.amounts)
    total = sum(packet.amounts)
    mines = packet.amounts.count(0)
    sender = user_mention(packet.sender_id, " ".join(packet.sender_name.split()))
    lines = [
        f"🧧 {sender}的口令红包", "", "🔑 领取口令",
        f"<blockquote><b>{esc(packet.passphrase)}</b></blockquote>", "",
        f"总额：{points.fmt(total)} 积分 · 已领 {len(packet.claims)}/{count} 份",
    ]
    if mines:
        lines.append(f"💣 {count - mines} 份奖励 · {mines} 个雷包")
        if packet.closed is None:
            lines.append("踩雷随机扣分，上限为领取前可用积分的 25%，向下取整到 0.1 分。")
            if not packet.balance_based_mines:
                lines.append(f"本红包还受原上限约束，单次最多扣 {points.fmt(_mine_limit(total))} 分。")
    claims = packet.claims
    if packet.closed == "full":
        lines.extend(["", "🏆 红包已领完 · 领取排行"])
    elif packet.closed and claims:
        lines.extend(["", "领取排行"])
    elif claims:
        lines.extend(["", "领取记录"])
    if packet.closed:
        claims = sorted(claims, key=lambda claim: claim["units"], reverse=True)
    for position, claim in enumerate(claims, 1):
        name = _claim_name(claim, name_width)
        amount = claim["units"]
        if amount > 0:
            delta = f"+{points.fmt(amount)} 分"
        elif amount < 0:
            delta = f"💥 踩雷 {points.fmt(amount)} 分"
        else:
            delta = "💥 踩雷 扣 0 分"
        prefix = f"{position}." if packet.closed else "•"
        lines.append(f"{prefix} {name}　{delta}")
    if packet.closed and packet.closed != "full":
        label = "已过期" if packet.closed == "expired" else "已终止"
        lines.extend(["", f"{label}，剩余 {points.fmt(unclaimed_units(packet))} 积分已退回。"])
    elif packet.closed is None:
        rules = "每人限领一次 · 10 分钟有效"
        if mines:
            rules += " · 余额至少 0.1 分"
        lines.extend(["", "在本群发送上方完整口令即可领取。", rules])
    return "\n".join(lines)


def render(packet: PointsRedPacket, *, photo: bool = False) -> tuple[str, InlineKeyboardMarkup | None]:
    # Keep every payout and the full passphrase on the original Telegram panel.
    width = 48
    limit = 1024 if photo else 4096
    while True:
        text, markup = _render(packet, width)
        if telegram_text_length(text) <= limit or width == 1:
            return text, markup
        width //= 2


def _render(packet: PointsRedPacket, name_width: int) -> tuple[str, InlineKeyboardMarkup | None]:
    if packet.passphrase is not None:
        return _render_passphrase(packet, name_width), None
    remaining = SLOTS - len(packet.claims)
    total = sum(packet.amounts)
    has_mine = 0 in packet.amounts
    sender_name = " ".join(packet.sender_name.split())
    lines = [
        f"🧧 {user_mention(packet.sender_id, sender_name)} 发了红包",
        f"分值：{points.fmt(total)} 积分 · 格数：{SLOTS}",
    ]
    if packet.blessing:
        lines[0] = f"🧧 {user_mention(packet.sender_id, sender_name)} 送来祝福红包"
        lines.insert(1, f"💌 <b>{esc(packet.blessing)}</b>")
    if has_mine:
        lines.append(f"💣 8 个奖励格 · 1 个雷包（最高扣 {points.fmt(_mine_limit(total))} 分）")
        if packet.closed is None:
            lines.append("踩雷随机扣分，由系统回收。扣分不超过红包总额的 30% 和你的余额。")
    lines.append(f"余位：{remaining}/{SLOTS}")

    full = packet.closed == "full"
    results = [(claim, claim.get("units", packet.amounts[claim["slot"]])) for claim in packet.claims]
    if full:
        lines.extend(["", "🏆 红包已抢完 · 领取排行"])
        results.sort(key=lambda result: result[1], reverse=True)
    elif results:
        lines.extend(["", "领取记录"])
    for position, (claim, amount) in enumerate(results, 1):
        prefix = f"{position}." if full else "•"
        display_name = _claim_name(claim, name_width)
        delta = f"+{points.fmt(amount)} 分" if amount > 0 else f"{points.fmt(amount)} 分 💥 踩雷"
        lines.append(f"{prefix} {display_name} {delta}")
    if packet.closed:
        if not full:
            title = "红包已过期" if packet.closed == "expired" else "红包已终止"
            lines.extend(["", f"{title}，剩余 {points.fmt(unclaimed_units(packet))} 积分已退回。"])
        return "\n".join(lines), None
    rules = "每人限抢 1 份 · 10 分钟内有效"
    if has_mine:
        rules += " · 余额至少 0.1 分"
    lines.extend(["", rules])
    taken = {claim["slot"]: ("💥" if packet.amounts[claim["slot"]] == 0 else "✅") for claim in packet.claims}
    buttons = [
        InlineKeyboardButton(
            text=f"{taken.get(slot, '🧧')} {slot + 1}",
            callback_data=RedPacketButton(packet_id=packet.id, slot=slot).pack(),
        )
        for slot in range(SLOTS)
    ]
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[
        buttons[:3], buttons[3:6], buttons[6:],
        [InlineKeyboardButton(
            text="🛑 终止（管理员）", callback_data=RedPacketButton(packet_id=packet.id, slot=STOP).pack(),
        )],
    ])


async def refresh(bot: Bot, packet_id: int) -> None:
    async with _refresh_locks.setdefault(packet_id, asyncio.Lock()):
        async with get_sessionmaker()() as session:
            packet = await session.get(PointsRedPacket, packet_id)
        if packet is None or packet.message_id is None or packet.refresh_after is None:
            return
        if packet.refresh_after > datetime.now(UTC):
            return
        text, markup = render(packet, photo=packet.photo_panel)
        retry_after = None
        try:
            options = dict(chat_id=packet.chat_id, message_id=packet.message_id, reply_markup=markup, request_timeout=5)
            if packet.photo_panel:
                await bot.edit_message_caption(caption=text, **options)
            else:
                await bot.edit_message_text(text=text, **options)
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            if "message is not modified" not in str(exc).lower():
                disappeared = any(
                    error in str(exc).lower() for error in ("message to edit not found", "message can't be edited")
                )
                if not isinstance(exc, TelegramForbiddenError) and not disappeared:
                    log.warning("红包 %s 更新失败（%s）", packet_id, type(exc).__name__)
                    retry_after = datetime.now(UTC) + timedelta(seconds=30)
                else:
                    async with points.write() as session:
                        row = await session.get(PointsRedPacket, packet_id)
                        if row.closed is None:
                            await _close(session, row, "failed")
                        row.refresh_after = None
                    return
        except (TelegramAPIError, TimeoutError) as exc:
            log.info("红包 %s 更新延后（%s）", packet_id, type(exc).__name__)
            wait = max(10, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 30
            retry_after = datetime.now(UTC) + timedelta(seconds=wait)
        async with get_sessionmaker().begin() as session:
            stmt = update(PointsRedPacket).where(PointsRedPacket.id == packet_id)
            if retry_after is not None:
                # Flood control also covers claims that arrived during the edit.
                stmt = stmt.where(PointsRedPacket.refresh_after < retry_after)
            else:
                stmt = stmt.where(PointsRedPacket.revision == packet.revision)
            await session.execute(stmt.values(refresh_after=retry_after))


async def sweep(bot: Bot) -> None:
    now = datetime.now(UTC)
    due = (PointsRedPacket.closed.is_(None), PointsRedPacket.expires_at <= now)
    async with get_sessionmaker()() as session:
        expired = (await session.scalars(select(PointsRedPacket.id).where(*due).limit(64))).all()
    if expired:
        async with points.write() as session:
            rows = await session.scalars(select(PointsRedPacket).where(*due, PointsRedPacket.id.in_(expired)))
            for packet in rows:
                await _close(session, packet, "expired")
    async with get_sessionmaker()() as session:
        pending = (await session.scalars(select(PointsRedPacket.id).where(
            PointsRedPacket.message_id.is_not(None), PointsRedPacket.refresh_after <= datetime.now(UTC),
        ).order_by(PointsRedPacket.refresh_after, PointsRedPacket.id).limit(24))).all()
    for start in range(0, len(pending), 6):
        await asyncio.gather(*(refresh(bot, packet_id) for packet_id in pending[start:start + 6]))
