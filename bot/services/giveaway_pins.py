"""Match Telegram's automatic discussion copies to confirmed channel sends."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from functools import lru_cache
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db.base import get_sessionmaker
from bot.db.models import GiveawayChannelPost, GiveawayPost

log = logging.getLogger(__name__)
MessageKey = tuple[int, int]
_locks: WeakValueDictionary[MessageKey, asyncio.Lock] = WeakValueDictionary()


@lru_cache(maxsize=1)
def _early_copies(sessionmaker) -> OrderedDict[MessageKey, tuple[float, MessageKey]]:
    # The update can precede sendMessage's HTTP response. Unknown channel posts
    # are never written to disk. This cache is scoped to the live database.
    return OrderedDict()


async def _unpin(bot: Bot, origin: MessageKey, copy: MessageKey) -> None:
    """The caller holds the origin lock. Keep Telegram I/O outside DB transactions."""
    try:
        await bot.unpin_chat_message(chat_id=copy[0], message_id=copy[1])
    except TelegramBadRequest as exc:
        reason = exc.message.lower()
        if "not pinned" not in reason and "message to unpin not found" not in reason:
            log.warning("讨论群 %s 取消抽奖转发置顶失败：%s", copy[0], exc.message)
            return
    except (TelegramAPIError, TimeoutError) as exc:
        log.warning("讨论群 %s 取消抽奖转发置顶失败（%s）", copy[0], type(exc).__name__)
        return
    async with get_sessionmaker().begin() as session:
        await session.execute(update(GiveawayChannelPost).where(
            GiveawayChannelPost.channel_id == origin[0],
            GiveawayChannelPost.message_id == origin[1],
            GiveawayChannelPost.group_id == copy[0],
            GiveawayChannelPost.group_message_id == copy[1],
        ).values(unpin_pending=False))


async def _remember_copy(session, post: GiveawayChannelPost, copy: MessageKey) -> bool:
    # An unselected discussion group keeps its usual Telegram behavior.
    if await session.get(GiveawayPost, (post.giveaway_id, copy[0])) is None:
        return False
    post.group_id, post.group_message_id = copy
    post.unpin_pending = True
    return True


async def record_channel_post(bot: Bot, gid: int, channel: int, message_id: int) -> None:
    """Record the successful send before acting on a concurrently delivered forward."""
    origin = (channel, message_id)
    sm = get_sessionmaker()
    copy = None
    async with _locks.setdefault(origin, asyncio.Lock()):
        async with sm.begin() as session:
            post = await session.get(GiveawayChannelPost, origin)
            if post is None:
                post = GiveawayChannelPost(channel_id=channel, message_id=message_id, giveaway_id=gid)
                session.add(post)
            early = _early_copies(sm).pop(origin, None)
            if early and early[0] >= time.monotonic() and await _remember_copy(session, post, early[1]):
                copy = early[1]
        if copy:
            await _unpin(bot, origin, copy)


async def observe_forward(bot: Bot, origin: MessageKey, copy: MessageKey) -> None:
    sm = get_sessionmaker()
    async with _locks.setdefault(origin, asyncio.Lock()):
        async with sm.begin() as session:
            post = await session.get(GiveawayChannelPost, origin)
            if post is None:
                early = _early_copies(sm)
                early[origin] = (time.monotonic() + 120, copy)
                early.move_to_end(origin)
                if len(early) > 512:
                    early.popitem(last=False)
                return
            selected = await _remember_copy(session, post, copy)
        if selected:
            await _unpin(bot, origin, copy)


async def observe_inaccessible_pin(bot: Bot, copy: MessageKey) -> None:
    async with get_sessionmaker()() as session:
        stmt = (
            select(GiveawayChannelPost.channel_id, GiveawayChannelPost.message_id)
            .where(GiveawayChannelPost.group_id == copy[0], GiveawayChannelPost.group_message_id == copy[1])
            .limit(1)
        )
        origin = (await session.execute(stmt)).first()
    if origin is not None:
        await observe_forward(bot, (origin.channel_id, origin.message_id), copy)


def _pending(gid: int):
    return select(GiveawayChannelPost).where(
        GiveawayChannelPost.giveaway_id == gid,
        GiveawayChannelPost.unpin_pending.is_(True),
        GiveawayChannelPost.group_id.is_not(None),
        GiveawayChannelPost.group_message_id.is_not(None),
    )


async def pending_unpin_groups(session: AsyncSession, gid: int) -> set[int]:
    ids = _pending(gid).with_only_columns(GiveawayChannelPost.group_id).distinct()
    return set(await session.scalars(ids))


async def retry_discussion_unpins(bot: Bot, gid: int) -> None:
    sm = get_sessionmaker()
    async with sm() as session:
        origins = (await session.execute(_pending(gid).with_only_columns(
            GiveawayChannelPost.channel_id, GiveawayChannelPost.message_id,
        ))).all()
    for channel, mid in origins:
        origin = (channel, mid)
        async with _locks.setdefault(origin, asyncio.Lock()):
            async with sm() as session:
                post = await session.get(GiveawayChannelPost, origin)
                if not post or not post.unpin_pending:
                    continue
                copy = (post.group_id, post.group_message_id)
            await _unpin(bot, origin, copy)
