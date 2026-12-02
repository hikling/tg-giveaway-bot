"""Rank the current group's regular members by their shared wallet balance."""

from __future__ import annotations

import asyncio
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import and_, or_, select

from bot.db.base import get_sessionmaker
from bot.db.models import Blacklist, PointsWallet
from bot.services.points import RuleError

_lookups: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
_available_scans = asyncio.Semaphore(3)
_PAGE_SIZE = 8
TOP_SIZE = 10


async def _ordinary_member(bot: Bot, chat_id: int, user_id: int) -> str | None:
    try:
        member = await bot.get_chat_member(chat_id, user_id, request_timeout=4)
    except TelegramBadRequest as exc:
        error = exc.message.lower()
        if any(reason in error for reason in (
            "user not found", "user_not_participant", "member not found", "user_id_invalid", "invalid user id",
        )):
            return None
        raise
    if member.user.is_bot:
        return None
    if member.status == "member" or (member.status == "restricted" and member.is_member):
        return member.user.full_name
    return None


async def top_members(bot: Bot, chat_id: int) -> list[tuple[int, str, int]]:
    lock = _lookups.setdefault(chat_id, asyncio.Lock())
    if lock.locked() or _available_scans.locked():
        raise RuleError("排行榜正在查询，请稍后再试。")
    async with lock, _available_scans, asyncio.timeout(18):
        return await _scan(bot, chat_id)


async def _scan(bot: Bot, chat_id: int) -> list[tuple[int, str, int]]:
    excluded = [member.user.id for member in await bot.get_chat_administrators(chat_id, request_timeout=4)]
    ranked: list[tuple[int, str, int]] = []
    seen: set[int] = set()
    query = (
        select(PointsWallet.user_id, PointsWallet.units)
        .where(PointsWallet.units > 0, PointsWallet.user_id.not_in(select(Blacklist.user_id)))
        .order_by(PointsWallet.units.desc(), PointsWallet.user_id.desc())
        .limit(_PAGE_SIZE)
    )
    if excluded:
        query = query.where(PointsWallet.user_id.not_in(excluded))
    page = query
    while len(ranked) < TOP_SIZE:
        async with get_sessionmaker()() as session:
            rows = (await session.execute(page)).all()
        if not rows:
            break
        candidates = [row for row in rows if row.user_id not in seen]
        seen.update(row.user_id for row in candidates)
        names = await asyncio.gather(*(_ordinary_member(bot, chat_id, row.user_id) for row in candidates))
        ranked.extend(
            (row.user_id, name, row.units) for row, name in zip(candidates, names, strict=True) if name is not None
        )
        if len(rows) < _PAGE_SIZE:
            break
        last_user, last_units = rows[-1]
        page = query.where(or_(
            PointsWallet.units < last_units,
            and_(PointsWallet.units == last_units, PointsWallet.user_id < last_user),
        ))
    return ranked[:TOP_SIZE]
