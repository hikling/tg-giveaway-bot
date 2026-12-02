"""One durable table for all groups. Settlement and the final hands commit together."""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import UTC, datetime, timedelta
from html import escape
from itertools import combinations
from pathlib import Path
from weakref import WeakValueDictionary

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import or_, select

from bot.db.base import get_sessionmaker
from bot.db.models import CardTable, PointsGroup
from bot.db.repo import is_blacklisted
from bot.services.points import RuleError, change, fmt, write

log = logging.getLogger(__name__)
_publish_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
RANKS = "23456789TJQKA"
SUITS = "♦♣♥♠"
JOIN_LABEL = "🪑 参加本局"
GAME_NAMES = {"牛牛": "牛牛", "花花": "炸金花"}
_ASSETS = Path(__file__).resolve().parents[1] / "assets" / "cards"
_PHOTOS = {"牛牛": _ASSETS / "niuniu.jpg", "花花": _ASSETS / "zhajinhua.jpg"}
_photo_ids: dict[tuple[int, str], str] = {}


def _player_name(name: str) -> str:
    # One short line per player keeps even an eight-player result inside a photo caption.
    return escape(" ".join(name.split())[:28] or "玩家", quote=False)


def opening_caption(kind: str, tid: int, stake: int, host: str, seats: int) -> str:
    return (
        f"<b>{GAME_NAMES[kind]}开桌了</b> · 第 {tid} 桌\n"
        f"发起人　{_player_name(host)}\n\n"
        f"🪙 每人 <b>{stake} 积分</b>　　🪑 已入座 <b>{seats}/8</b>\n"
        "满 8 人立即开牌，60 秒时满 2 人自动开牌。\n"
        "仅 1 人则退分。赢家获奖池 90%，抽水 10%。"
    )


def card_label(c):
    return SUITS[c % 4] + RANKS[c // 4].replace("T", "10")


def evaluate(kind, cards):
    ranks = sorted((c // 4 + 2 for c in cards), reverse=True)
    if kind == "牛牛":
        values = [1 if r == 14 else min(10, r) for r in ranks]
        bull = 0
        if any(sum(triple) % 10 == 0 for triple in combinations(values, 3)):
            bull = sum(values) % 10 or 10
        # A is low for Niu Niu; suits break equal highest cards.
        high = max(((c // 4 + 1) % 13, c % 4) for c in cards)
        return (bull, *high), ("牛牛" if bull == 10 else f"牛{bull}" if bull else "无牛")
    flush = len({c % 4 for c in cards}) == 1
    top = 3 if ranks == [14, 3, 2] else ranks[0]
    straight = ranks == [14, 3, 2] or ranks == [top, top - 1, top - 2]
    if ranks[0] == ranks[2]:
        category, value = 5, ranks
    elif straight and flush:
        category, value = 4, [top]
    elif flush:
        category, value = 3, ranks
    elif straight:
        category, value = 2, [top]
    elif len(set(ranks)) == 2:
        category, value = 1, [ranks[1], next(r for r in ranks if r != ranks[1])]
    else:
        category, value = 0, ranks
    suit_order = tuple(c % 4 for c in sorted(cards, reverse=True))
    return (category, *value, *suit_order), ("单张", "对子", "顺子", "同花", "同花顺", "豹子")[
        category
    ]


async def seat(s, table, uid, name):
    if any(p[0] == uid for p in table.players):
        return False
    if await is_blacklisted(s, uid):
        raise RuleError("当前无法参加。")
    await change(s, uid, -table.stake, f"seat:{table.id}:{uid}", "牌桌下注")
    table.players = [*table.players, [uid, name[:40]]]
    return True


async def open_table(chat, msg, kind, stake, uid, name):
    if kind not in {"牛牛", "花花"} or stake not in (1, 2):
        raise RuleError("每局可押 1 或 2 分。")
    async with write() as s:
        if not await s.get(PointsGroup, chat):
            raise RuleError("本群尚未开启积分。")
        if await s.scalar(
            select(CardTable.id).where(CardTable.chat_id == chat, CardTable.command_id == msg)
        ):
            raise RuleError("本条开桌指令已处理。")
        if await s.scalar(select(CardTable.id).where(CardTable.active == 1)):
            raise RuleError("已有一桌游戏，请等本局结束。")
        table = CardTable(
            chat_id=chat,
            command_id=msg,
            kind=kind,
            stake=stake * 10,
            players=[],
            active=1,
            closes_at=datetime.now(UTC) + timedelta(minutes=1),
        )
        s.add(table)
        await s.flush()
        await seat(s, table, uid, name)
        return table.id


async def settle(s, table, *, cancel=False):
    if not table.active:
        return
    players = table.players
    if cancel or len(players) < 2:
        for uid, _ in players:
            await change(s, uid, table.stake, f"void:{table.id}:{uid}", "散桌退款")
        result = "本局已散桌，下注积分已全部退回。"
    else:
        size = 5 if table.kind == "牛牛" else 3
        deck = secrets.SystemRandom().sample(range(52), size * len(players))
        lines = []
        scores = []
        for i, (_, name) in enumerate(players):
            hand = deck[i * size : (i + 1) * size]
            score, label = evaluate(table.kind, hand)
            scores.append(score)
            lines.append(f"{_player_name(name)}　{' '.join(map(card_label, hand))}　{label}")
        uid, name = players[max(range(len(players)), key=scores.__getitem__)]
        pot = table.stake * len(players)
        fee = pot // 10
        payout = pot - fee
        await change(s, uid, payout, f"win:{table.id}", "牌桌赢家到账")
        lines += [
            f"奖池 {fmt(pot)} 分 · 抽水 {fmt(fee)} 分",
            f"🏆 {_player_name(name)} 到账 {fmt(payout)} 分，净赢 {fmt(payout - table.stake)} 分",
        ]
        result = "\n".join(lines)
    table.active = None
    table.result = f"🃏 <b>{GAME_NAMES[table.kind]}结算</b> · 第 {table.id} 桌\n{result}"


async def close_group_table(s, chat):
    table = await s.scalar(select(CardTable).where(CardTable.active == 1, CardTable.chat_id == chat))
    if table:
        await settle(s, table, cancel=True)


async def join_table(chat, tid, uid, name, *, message_id=None):
    async with write() as s:
        table = await s.get(CardTable, tid)
        if (
            not table
            or table.chat_id != chat
            or not table.active
            or table.closes_at <= datetime.now(UTC)
        ):
            raise RuleError("本桌已停止报名。")
        if message_id is not None and table.message_id != message_id:
            raise RuleError("请稍后在本桌最新的开桌消息中参加。")
        if not await seat(s, table, uid, name):
            return False
        if len(table.players) == 8:
            await settle(s, table)
        return True


async def _send_opening(bot, table: CardTable, caption: str, markup: InlineKeyboardMarkup):
    key = (bot.id, table.kind)
    cached = _photo_ids.get(key)
    try:
        try:
            sent = await bot.send_photo(
                table.chat_id,
                cached or FSInputFile(_PHOTOS[table.kind]),
                caption=caption,
                reply_markup=markup,
            )
        except TelegramBadRequest as exc:
            if not cached or "file identifier" not in str(exc).lower():
                raise
            _photo_ids.pop(key, None)
            sent = await bot.send_photo(
                table.chat_id,
                FSInputFile(_PHOTOS[table.kind]),
                caption=caption,
                reply_markup=markup,
            )
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        error = str(exc).lower()
        if (
            "chat_send_photos_forbidden" not in error
            and "not enough rights to send photos" not in error
        ):
            raise
        return await bot.send_message(table.chat_id, caption, reply_markup=markup), False
    if sent.photo:
        _photo_ids[key] = sent.photo[-1].file_id
    return sent, True


async def publish(bot, tid, scheduler=None):
    async with _publish_locks.setdefault(tid, asyncio.Lock()):
        async with get_sessionmaker()() as s:
            table = await s.get(CardTable, tid)
        if not table or table.announced:
            return
        markup = None
        body = table.result
        if table.active:
            body = opening_caption(
                table.kind, tid, table.stake // 10, table.players[0][1], len(table.players)
            )
            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=JOIN_LABEL, callback_data=f"cards:{tid}")]
                ]
            )
        mid = table.message_id
        photo = table.photo_post
        if mid:
            try:
                if photo:
                    await bot.edit_message_caption(
                        chat_id=table.chat_id, message_id=mid, caption=body, reply_markup=markup
                    )
                else:
                    await bot.edit_message_text(
                        body, chat_id=table.chat_id, message_id=mid, reply_markup=markup
                    )
            except TelegramBadRequest as exc:
                error = str(exc).lower()
                if "message to edit not found" in error:
                    mid = None
                elif "message is not modified" not in error:
                    raise
        if not mid:
            if table.active:
                try:
                    sent, photo = await _send_opening(bot, table, body, markup)
                except (TelegramAPIError, TimeoutError, OSError):
                    # A timed-out upload may still appear in Telegram. Close its
                    # table atomically so a late button can never debit anyone.
                    async with write() as s:
                        fresh = await s.get(CardTable, tid)
                        if fresh.active and not fresh.message_id:
                            await settle(s, fresh, cancel=True)
                    raise
            else:
                sent, photo = await bot.send_message(table.chat_id, body), False
            mid = sent.message_id
        async with write() as s:
            fresh = await s.get(CardTable, tid)
            if fresh.active and not fresh.message_id:
                fresh.closes_at = datetime.now(UTC) + timedelta(minutes=1)
            fresh.message_id = mid
            fresh.photo_post = photo
            if table.result:
                fresh.announced = True
        if table.result and scheduler is not None:
            scheduler.schedule_group_message_deletion(table.chat_id, mid)


async def settle_due(*, restart=False):
    async with get_sessionmaker()() as s:
        active = await s.scalar(select(CardTable).where(CardTable.active == 1))
    if active and (restart or active.closes_at <= datetime.now(UTC)):
        async with write() as s:
            table = await s.get(CardTable, active.id)
            if restart or table.closes_at <= datetime.now(UTC):
                await settle(s, table, cancel=restart or not table.message_id)


async def announce_pending(bot, scheduler=None):
    async with get_sessionmaker()() as s:
        pending = list(
            await s.scalars(
                select(CardTable.id)
                .where(
                    CardTable.announced.is_(False),
                    CardTable.active.is_(None),
                    or_(CardTable.retry_at.is_(None), CardTable.retry_at <= datetime.now(UTC)),
                )
                .order_by(CardTable.id)
                .limit(20)
            )
        )
    for tid in pending:
        try:
            await publish(bot, tid, scheduler=scheduler)
        except (TelegramAPIError, TimeoutError):
            async with write() as s:
                table = await s.get(CardTable, tid)
                table.retry_at = datetime.now(UTC) + timedelta(minutes=5)
            log.warning("牌桌 %s 结算公告发送失败", tid)


async def tick(bot, *, restart=False, scheduler=None):
    await settle_due(restart=restart)
    await announce_pending(bot, scheduler=scheduler)
