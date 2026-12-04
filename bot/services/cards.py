"""One durable table for all groups. Settlement and the final hands commit together."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from html import escape
from itertools import combinations
from pathlib import Path
from weakref import WeakValueDictionary

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import or_, select

from bot.db.base import get_sessionmaker
from bot.db.models import CardTable, PointsGroup
from bot.db.repo import is_blacklisted
from bot.services import blackwhite
from bot.services.points import RuleError, balance, change, fmt, write
from bot.utils.esc import user_mention

log = logging.getLogger(__name__)
_publish_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
RANKS = "23456789TJQKA"
SUITS = "♦♣♥♠"
JOIN_LABEL = "🪑 参加本局"
BULL_KIND = "牛牛"
_ASSETS = Path(__file__).resolve().parents[1] / "assets" / "cards"
_PHOTOS = {BULL_KIND: _ASSETS / "niuniu.jpg", blackwhite.KIND: _ASSETS / "blackwhite.jpg"}
_photo_ids: dict[tuple[int, str], str] = {}


def _clean_name(name: str) -> str:
    return " ".join(name.split())[:28] or "玩家"


def _player_name(name: str) -> str:
    # One short line per player keeps even an eight-player result inside a photo caption.
    return escape(_clean_name(name), quote=False)


def opening_caption(
    tid: int,
    stake: int,
    host: str,
    seats: int,
    players: Sequence[Sequence[object]] | None = None,
) -> str:
    lines = [
        f"🃏 <b>欢乐斗牛 · 第 {tid} 桌</b>",
        "━━━━━━━━━━━━━━",
        f"👑 发起人：{_player_name(host)}",
        f"🪙 底注：<code>{stake}</code> 分　｜　🪑 座位：<b>{seats}/8</b>",
    ]
    if players:
        seat_lines = "\n".join(
            f"{idx}. {_player_name(str(name))}" for idx, (_, name) in enumerate(players, 1)
        )
        lines.append(f"<blockquote>👥 已入座玩家\n{seat_lines}</blockquote>")
    lines.extend([
        "⏱ 满 8 人立即开牌 · 60 秒时满 2 人自动开牌",
        "💡 仅 1 人则散桌退分 · 赢家独得奖池 90%（抽水 10%）",
    ])
    return "\n".join(lines)


def card_label(c):
    return SUITS[c % 4] + RANKS[c // 4].replace("T", "10")


def evaluate(cards):
    ranks = [c // 4 + 2 for c in cards]
    values = [1 if rank == 14 else min(10, rank) for rank in ranks]
    bull = 0
    if any(sum(triple) % 10 == 0 for triple in combinations(values, 3)):
        bull = sum(values) % 10 or 10
    # A is low for Niu Niu. Suits break equal highest cards.
    high = max(((c // 4 + 1) % 13, c % 4) for c in cards)
    return (bull, *high), ("牛牛" if bull == 10 else f"牛{bull}" if bull else "无牛")


async def seat(s, table, uid, name):
    if any(p[0] == uid for p in table.players):
        return False
    if await is_blacklisted(s, uid):
        raise RuleError("当前无法参加。")
    await change(s, uid, -table.stake, f"seat:{table.id}:{uid}", "牌桌下注")
    table.players = [*table.players, [uid, name[:40]]]
    return True


async def open_table(chat, msg, kind, stake, uid, name, *, message_thread_id: int | None = None):
    if kind not in _PHOTOS:
        raise RuleError("目前仅支持斗牛和黑白。")
    if type(stake) is not int or not 1 <= stake <= 20:
        raise RuleError("每局可押 1～20 整数积分。")
    async with write() as s:
        if not await s.get(PointsGroup, chat):
            raise RuleError("本群尚未开启积分。")
        if await s.scalar(
            select(CardTable.id).where(CardTable.chat_id == chat, CardTable.command_id == msg)
        ):
            raise RuleError("本条开桌指令已处理。")
        if await s.scalar(select(CardTable.id).where(CardTable.active == 1)):
            raise RuleError("已有一桌游戏，请等本局结束。")
        if kind == blackwhite.KIND:
            if await is_blacklisted(s, uid):
                raise RuleError("当前无法开桌。")
            if await balance(s, uid) < stake * 10:
                raise RuleError("可用积分不足。")
        table = CardTable(
            chat_id=chat,
            message_thread_id=message_thread_id,
            command_id=msg,
            host_id=uid,
            host_name=_clean_name(name),
            kind=kind,
            stake=stake * 10,
            players=[],
            active=1,
            closes_at=datetime.now(UTC) + timedelta(minutes=1),
        )
        s.add(table)
        await s.flush()
        if kind == BULL_KIND:
            await seat(s, table, uid, name)
        return table.id


async def settle(s, table, *, cancel=False):
    if not table.active:
        return
    if table.kind == blackwhite.KIND:
        await blackwhite.settle(s, table, cancel=cancel)
        return
    players = table.players
    retired = table.kind != BULL_KIND
    if retired or cancel or len(players) < 2:
        for uid, _ in players:
            await change(s, uid, table.stake, f"void:{table.id}:{uid}", "散桌退款")
        table.active = None
        title = "旧牌桌已关闭" if retired else "斗牛已散桌"
        table.result = (
            f"🃏 <b>{title} · 第 {table.id} 桌</b>\n"
            "━━━━━━━━━━━━━━\n"
            "本局人数不足或已取消，下注积分已全部退回。"
        )
        return

    size = 5
    deck = secrets.SystemRandom().sample(range(52), size * len(players))
    hands = []
    for i, (uid, name) in enumerate(players):
        hand = deck[i * size : (i + 1) * size]
        score, label = evaluate(hand)
        hands.append((score, i, uid, name, hand, label))
    ranked = sorted(hands, key=lambda item: (item[0], -item[1]), reverse=True)
    _, _, winner_uid, winner_name, _, winner_label = ranked[0]
    medals = {0: "🥇", 1: "🥈", 2: "🥉"}
    lines = []
    for rank_idx, (_, _, _, name, hand, label) in enumerate(ranked):
        badge = medals.get(rank_idx, "•")
        cards_str = " ".join(map(card_label, hand))
        if rank_idx == 0:
            lines.append(f"{badge} <b>{_player_name(name)}</b>｜<code>{cards_str}</code>｜<b>{label}</b>")
        else:
            lines.append(f"{badge} {_player_name(name)}｜<code>{cards_str}</code>｜{label}")

    pot = table.stake * len(players)
    fee = pot // 10
    payout = pot - fee
    await change(s, winner_uid, payout, f"win:{table.id}", "牌桌赢家到账")
    winner_tag = user_mention(winner_uid, _clean_name(winner_name))
    table.active = None
    table.result = "\n".join(
        [
            f"🃏 <b>斗牛开牌结果 · 第 {table.id} 桌</b>（共 {len(players)} 人）",
            "━━━━━━━━━━━━━━",
            f"<blockquote>{chr(10).join(lines)}</blockquote>",
            f"💰 <b>奖池</b>：{fmt(pot)} 分 · 抽水 {fmt(fee)} 分",
            f"🏆 <b>赢家</b>：{winner_tag}（<b>{winner_label}</b>）",
            f"💵 <b>结算</b>：到账 {fmt(payout)} 分 · 净赢 {fmt(payout - table.stake)} 分",
        ]
    )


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
            or table.kind != BULL_KIND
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
    photo_path = _PHOTOS[table.kind]
    try:
        try:
            sent = await bot.send_photo(
                table.chat_id,
                cached or FSInputFile(photo_path),
                caption=caption,
                message_thread_id=table.message_thread_id,
                show_caption_above_media=False,
                reply_markup=markup,
            )
        except TelegramBadRequest as exc:
            if not cached or "file identifier" not in str(exc).lower():
                raise
            _photo_ids.pop(key, None)
            sent = await bot.send_photo(
                table.chat_id,
                FSInputFile(photo_path),
                caption=caption,
                message_thread_id=table.message_thread_id,
                show_caption_above_media=False,
                reply_markup=markup,
            )
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        error = str(exc).lower()
        if table.kind == blackwhite.KIND or (
            "chat_send_photos_forbidden" not in error
            and "not enough rights to send photos" not in error
        ):
            raise
        return await bot.send_message(
            table.chat_id, caption, reply_markup=markup, message_thread_id=table.message_thread_id,
        ), False
    if sent.photo:
        _photo_ids[key] = sent.photo[-1].file_id
    return sent, True


async def publish(bot, tid, scheduler=None):
    async with _publish_locks.setdefault(tid, asyncio.Lock()):
        async with get_sessionmaker()() as s:
            table = await s.get(CardTable, tid)
        if not table or table.announced or (table.active and table.kind not in _PHOTOS):
            return
        markup = None
        body = table.result
        if table.active and table.kind == blackwhite.KIND:
            body, markup = blackwhite.opening(table)
        elif table.active:
            body = opening_caption(
                tid, table.stake // 10, table.players[0][1], len(table.players), table.players
            )
            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=JOIN_LABEL, callback_data=f"cards:{tid}")]
                ]
            )
        mid = table.message_id
        photo = table.photo_post
        completed_round = bool(
            not table.active
            and table.result
            and len(table.players) >= 2
            and table.kind in _PHOTOS
            and "散桌" not in table.result.partition("\n")[0]
        )
        if completed_round:
            old_mid = mid
            sent = await bot.send_message(table.chat_id, body, message_thread_id=table.message_thread_id)
            mid = sent.message_id
            photo = False
            async with write() as s:
                fresh = await s.get(CardTable, tid)
                fresh.message_id = mid
                fresh.photo_post = False
                fresh.announced = True
            if old_mid and old_mid != mid and hasattr(bot, "delete_message"):
                deleted = False
                with suppress(TelegramAPIError, TimeoutError):
                    await bot.delete_message(chat_id=table.chat_id, message_id=old_mid)
                    deleted = True
                if not deleted and hasattr(bot, "edit_message_reply_markup"):
                    with suppress(TelegramAPIError, TimeoutError):
                        await bot.edit_message_reply_markup(
                            chat_id=table.chat_id, message_id=old_mid, reply_markup=None
                        )
            return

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
                if "message to edit not found" in error or (
                    table.result and "message can't be edited" in error
                ):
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
                sent, photo = await bot.send_message(table.chat_id, body, message_thread_id=table.message_thread_id), False
            mid = sent.message_id
        async with write() as s:
            fresh = await s.get(CardTable, tid)
            if fresh.active and not fresh.message_id:
                window = blackwhite.HOST_WINDOW if fresh.kind == blackwhite.KIND else timedelta(minutes=1)
                fresh.closes_at = datetime.now(UTC) + window
            fresh.message_id = mid
            fresh.photo_post = photo
            if fresh.active and fresh.kind == blackwhite.KIND and len(fresh.players) == len(table.players):
                fresh.retry_at = None
            if table.result:
                fresh.announced = True
        if table.result and scheduler is not None:
            scheduler.schedule_group_message_deletion(table.chat_id, mid)


async def settle_due(*, restart=False):
    def due(table):
        if restart and (table.kind != blackwhite.KIND or table.message_id is None):
            return True
        return table.kind not in _PHOTOS or table.closes_at <= datetime.now(UTC)

    async with get_sessionmaker()() as s:
        active = await s.scalar(select(CardTable).where(CardTable.active == 1))
    if active and due(active):
        async with write() as s:
            table = await s.get(CardTable, active.id)
            if table.active and due(table):
                cancel = not table.message_id or (restart and table.kind != blackwhite.KIND)
                await settle(s, table, cancel=cancel)


async def announce_pending(bot, scheduler=None):
    now = datetime.now(UTC)
    async with get_sessionmaker()() as s:
        refresh = await s.scalar(select(CardTable.id).where(
            CardTable.active == 1, CardTable.kind == blackwhite.KIND, CardTable.retry_at <= now,
        ))
        pending = list(
            await s.scalars(
                select(CardTable.id)
                .where(
                    CardTable.announced.is_(False),
                    CardTable.active.is_(None),
                    or_(CardTable.retry_at.is_(None), CardTable.retry_at <= now),
                )
                .order_by(CardTable.id)
                .limit(20)
            )
        )
    if refresh is not None:
        pending.insert(0, refresh)
    for tid in pending:
        try:
            await publish(bot, tid, scheduler=scheduler)
        except (TelegramAPIError, TimeoutError) as exc:
            async with write() as s:
                table = await s.get(CardTable, tid)
                if tid == refresh and not table.active:
                    continue  # The final announcement is already due.
                delay = exc.retry_after if isinstance(exc, TelegramRetryAfter) else (3 if table.active else 300)
                table.retry_at = datetime.now(UTC) + timedelta(seconds=delay)
            log.warning("牌桌 %s 消息待重试（%s）", tid, type(exc).__name__)


async def tick(bot, *, restart=False, scheduler=None):
    await settle_due(restart=restart)
    await announce_pending(bot, scheduler=scheduler)
