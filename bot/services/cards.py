"""One durable table for all groups. Settlement and the final hands commit together."""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import UTC, datetime, timedelta
from html import escape
from itertools import combinations

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import or_, select

from bot.db.base import get_sessionmaker
from bot.db.models import CardTable, PointsGroup
from bot.db.repo import is_blacklisted
from bot.services.points import RuleError, change, fmt, write

log = logging.getLogger(__name__)
_publish_lock = asyncio.Lock()
RANKS = "23456789TJQKA"
SUITS = "♦♣♥♠"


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
        return
    if await is_blacklisted(s, uid):
        raise RuleError("当前无法参加。")
    await change(s, uid, -table.stake, f"seat:{table.id}:{uid}", "牌桌下注")
    table.players = [*table.players, [uid, name[:40]]]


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
            lines.append(f"{escape(name)}　{' '.join(map(card_label, hand))}　{label}")
        uid, name = players[max(range(len(players)), key=scores.__getitem__)]
        pot = table.stake * len(players)
        fee = pot // 10
        payout = pot - fee
        await change(s, uid, payout, f"win:{table.id}", "牌桌赢家到账")
        lines += [
            f"奖池 {fmt(pot)} 分 · 抽水 {fmt(fee)} 分",
            f"🏆 {escape(name)} 到账 {fmt(payout)} 分，净赢 {fmt(payout - table.stake)} 分",
        ]
        result = "\n".join(lines)
    table.active = None
    table.result = f"🃏 {table.kind} #{table.id}\n{result}"


async def join_table(chat, tid, uid, name):
    async with write() as s:
        table = await s.get(CardTable, tid)
        if (
            not table
            or table.chat_id != chat
            or not table.active
            or table.closes_at <= datetime.now(UTC)
        ):
            raise RuleError("本桌已停止报名。")
        await seat(s, table, uid, name)
        if len(table.players) == 8:
            await settle(s, table)


async def publish(bot, tid):
    async with _publish_lock:
        async with get_sessionmaker()() as s:
            table = await s.get(CardTable, tid)
        if not table or table.announced:
            return
        markup = None
        body = table.result
        if table.active:
            body = (
                f"🃏 {table.kind} #{tid}　每人 {fmt(table.stake)} 分\n"
                f"已入桌 {len(table.players)}/8 · 满员立即开牌，未满等 60 秒\n"
                "赢家获奖池 90%，抽水 10%。同点按 ♠♥♣♦ 定胜负。"
            )
            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🎮 参加本局", callback_data=f"cards:{tid}")]
                ]
            )
        mid = table.message_id
        if mid:
            try:
                await bot.edit_message_text(
                    body, chat_id=table.chat_id, message_id=mid, reply_markup=markup
                )
            except TelegramBadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    if "message to edit not found" not in str(exc).lower():
                        raise
                    mid = None
        if not mid:
            sent = await bot.send_message(table.chat_id, body, reply_markup=markup)
            mid = sent.message_id
        async with write() as s:
            fresh = await s.get(CardTable, tid)
            fresh.message_id = mid
            if table.result:
                fresh.announced = True


async def tick(bot, *, restart=False):
    async with get_sessionmaker()() as s:
        active = await s.scalar(select(CardTable).where(CardTable.active == 1))
    if active and (restart or active.closes_at <= datetime.now(UTC)):
        async with write() as s:
            table = await s.get(CardTable, active.id)
            await settle(s, table, cancel=restart or not table.message_id)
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
            await publish(bot, tid)
        except (TelegramAPIError, TimeoutError):
            async with write() as s:
                table = await s.get(CardTable, tid)
                table.retry_at = datetime.now(UTC) + timedelta(minutes=5)
            log.warning("牌桌 %s 结算公告发送失败", tid)
