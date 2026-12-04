"""Group membership tracking and group-level ban/unban helpers."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from sqlalchemy import delete, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from bot.db.base import get_sessionmaker
from bot.db.models import (
    BotGroup,
    CardTable,
    Giveaway,
    GiveawayChannelPost,
    JoinGate,
    JoinGateRestriction,
    PointsGroup,
)
from bot.db.repo import ban_user, delete_participations, unban_user
from bot.services.join_gate import member_lock

log = logging.getLogger(__name__)
_moderation_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
_NEG_ID_RE = re.compile(r"-[1-9][0-9]{0,18}")


@dataclass(frozen=True)
class GroupModerationResult:
    synced_groups: int
    known_groups: int
    primary_failed: bool
    removed_participations: int = 0


async def record_bot_group(session: AsyncSession, chat_id: int, title: str | None = None) -> None:
    if chat_id >= 0:
        return
    cleaned = (title or "")[:255] or None
    entry = sqlite_insert(BotGroup).values(chat_id=chat_id, title=cleaned)
    if cleaned is None:
        await session.execute(entry.on_conflict_do_nothing(index_elements=[BotGroup.chat_id]))
    else:
        await session.execute(entry.on_conflict_do_update(
            index_elements=[BotGroup.chat_id], set_={"title": cleaned},
            where=BotGroup.title.is_distinct_from(cleaned),
        ))


async def remove_bot_group(session: AsyncSession, chat_id: int) -> None:
    await session.execute(delete(BotGroup).where(BotGroup.chat_id == chat_id))


async def known_group_ids(session: AsyncSession, *, include_chat_id: int | None = None) -> list[int]:
    ids: set[int] = set()
    if include_chat_id is not None and include_chat_id < 0:
        ids.add(include_chat_id)
    for stmt in (
        select(BotGroup.chat_id),
        select(PointsGroup.chat_id),
        select(JoinGate.chat_id),
        select(JoinGateRestriction.chat_id),
        select(CardTable.chat_id),
        select(GiveawayChannelPost.group_id).where(GiveawayChannelPost.group_id.is_not(None)),
    ):
        ids.update(cid for cid in await session.scalars(stmt.distinct()) if cid is not None and cid < 0)
    # Historical configurations may all refer to the same group. SQLAlchemy's
    # normal scalars() buffers every JSON value before yielding the first one.
    history = await session.stream_scalars(select(Giveaway.required_groups).execution_options(yield_per=100))
    async for groups in history:
        for raw in groups or ():
            head = str(raw).split("|", 1)[0].strip()
            if _NEG_ID_RE.fullmatch(head):
                ids.add(int(head))
    return sorted(ids)


async def _run_group_action(
    group_ids: list[int],
    call: Callable[[int], Awaitable[bool]],
    *,
    action_label: str,
    user_id: int,
    primary_chat_id: int | None = None,
) -> tuple[int, bool]:
    succeeded = 0
    primary_failed = False
    for gid in group_ids:
        try:
            async with member_lock(gid, user_id):
                ok = await call(gid)
            if ok:
                succeeded += 1
            elif gid == primary_chat_id:
                primary_failed = True
        except (TelegramAPIError, TimeoutError) as exc:
            log.info("群组 %s %s用户 %s 未成功（%s）", gid, action_label, user_id, type(exc).__name__)
            if gid == primary_chat_id:
                primary_failed = True
    return succeeded, primary_failed


async def ban_in_groups(
    bot: Bot, group_ids: list[int], user_id: int, *, primary_chat_id: int | None = None, scheduler=None,
) -> tuple[int, bool]:
    """Kick and permanently ban ``user_id`` across known groups."""
    async def ban_and_clear(gid: int) -> bool:
        if not await bot.ban_chat_member(gid, user_id, request_timeout=5):
            return False
        # A successful ban supersedes our mute. A failed ban leaves both the
        # verification prompt and its owner record available for recovery.
        async with get_sessionmaker().begin() as session:
            row = await session.get(JoinGateRestriction, (gid, user_id))
            if row is None:
                return True
            message_ids = (row.prompt_message_id, row.join_message_id)
            await session.delete(row)
        if scheduler is not None:
            scheduler.cancel_join_verification(gid, user_id)
        for mid in message_ids:
            if mid is not None:
                with suppress(TelegramAPIError, TimeoutError):
                    await bot.delete_message(gid, mid, request_timeout=4)
        return True

    return await _run_group_action(
        group_ids,
        ban_and_clear,
        action_label="拉黑",
        user_id=user_id,
        primary_chat_id=primary_chat_id,
    )


async def unban_in_groups(
    bot: Bot, group_ids: list[int], user_id: int, *, primary_chat_id: int | None = None
) -> tuple[int, bool]:
    """Remove ``user_id`` from group ban lists without kicking current members."""
    return await _run_group_action(
        group_ids,
        lambda gid: bot.unban_chat_member(gid, user_id, only_if_banned=True, request_timeout=5),
        action_label="解除拉黑",
        user_id=user_id,
        primary_chat_id=primary_chat_id,
    )


async def ban_user_globally(
    bot: Bot,
    user_id: int,
    *,
    banned_by: int,
    reason: str | None = None,
    chat_id: int | None = None,
    chat_title: str | None = None,
    scheduler=None,
) -> GroupModerationResult:
    """Blacklist ``user_id``, purge giveaway entries, and permanently ban across known groups."""
    async with _moderation_locks.setdefault(user_id, asyncio.Lock()):
        primary_chat_id = chat_id if chat_id is not None and chat_id < 0 else None
        async with get_sessionmaker()() as session:
            if primary_chat_id is not None:
                await record_bot_group(session, primary_chat_id, chat_title)
            await ban_user(session, user_id, reason=reason, banned_by=banned_by)
            removed = await delete_participations(session, user_id)
            group_ids = await known_group_ids(session, include_chat_id=primary_chat_id)
            await session.commit()
        if removed:
            from bot.services.publication import schedule_running_post_counts_sync

            await schedule_running_post_counts_sync(bot)
        synced_groups, primary_failed = await ban_in_groups(
            bot, group_ids, user_id, primary_chat_id=primary_chat_id, scheduler=scheduler,
        )
        return GroupModerationResult(
            synced_groups=synced_groups,
            known_groups=len(group_ids),
            primary_failed=primary_failed,
            removed_participations=removed,
        )


async def unban_user_globally(
    bot: Bot,
    user_id: int,
    *,
    chat_id: int | None = None,
    chat_title: str | None = None,
) -> GroupModerationResult:
    """Remove ``user_id`` from the giveaway blacklist and Telegram group ban lists."""
    async with _moderation_locks.setdefault(user_id, asyncio.Lock()):
        primary_chat_id = chat_id if chat_id is not None and chat_id < 0 else None
        async with get_sessionmaker()() as session:
            if primary_chat_id is not None:
                await record_bot_group(session, primary_chat_id, chat_title)
            await unban_user(session, user_id)
            group_ids = await known_group_ids(session, include_chat_id=primary_chat_id)
            await session.commit()
        synced_groups, primary_failed = await unban_in_groups(
            bot, group_ids, user_id, primary_chat_id=primary_chat_id
        )
        return GroupModerationResult(
            synced_groups=synced_groups,
            known_groups=len(group_ids),
            primary_failed=primary_failed,
        )


def format_group_sync_note(action: str, result: GroupModerationResult) -> str:
    """Summarize group kick/ban or unban execution alongside the blacklist change."""
    verb = "踢出并永久拉黑" if action == "ban" else "解除黑名单"
    if result.known_groups == 0:
        return "（暂无已知群组记录）"
    if result.synced_groups > 0 and not result.primary_failed:
        prefix = " 并" if action == "unban" else " "
        return f"{prefix}已在 {result.synced_groups} 个群组{verb}。"
    if result.synced_groups > 0 and result.primary_failed:
        return f" 已在 {result.synced_groups} 个其他群组{verb}；当前群组失败，请检查机器人封禁权限。"
    if result.primary_failed:
        return f" 但在当前群组{verb}失败，请检查机器人管理员及封禁权限。"
    return f" 已知群组暂未完成{verb}，请检查机器人封禁权限。"
