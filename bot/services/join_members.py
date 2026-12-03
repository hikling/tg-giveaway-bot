"""Track, enforce, and expire join-gate restrictions placed by this bot."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
)
from aiogram.types import ChatMember, ChatPermissions
from sqlalchemy import or_, select, tuple_

from bot.db.base import get_sessionmaker
from bot.db.models import JoinGateRestriction
from bot.services.join_gate import gate_access, get_rule

if TYPE_CHECKING:
    from bot.services.scheduler import GiveawayScheduler

log = logging.getLogger(__name__)
VERIFY_WINDOW = timedelta(seconds=60)
# Telegram treats a duration above 366 days as indefinite. A recognizable
# finite expiry distinguishes our restriction from a moderator's own mute.
_MUTE_DURATION = timedelta(days=365)
_MUTED = ChatPermissions(**dict.fromkeys(ChatPermissions.model_fields, False))
_UNRESTRICTED = ChatPermissions(**dict.fromkeys(ChatPermissions.model_fields, True))
_checks: WeakValueDictionary[tuple[int, int], asyncio.Lock] = WeakValueDictionary()
_pending_join_messages: OrderedDict[tuple[int, int], tuple[float, int]] = OrderedDict()


def member_lock(chat_id: int, user_id: int) -> asyncio.Lock:
    return _checks.setdefault((chat_id, user_id), asyncio.Lock())


def remember_join_message(chat_id: int, user_id: int, message_id: int) -> None:
    now = time.monotonic()
    while _pending_join_messages:
        first_key, (expires, _) = next(iter(_pending_join_messages.items()))
        if expires > now and len(_pending_join_messages) < 1024:
            break
        _pending_join_messages.pop(first_key, None)
    key = (chat_id, user_id)
    _pending_join_messages[key] = (now + 120.0, message_id)
    _pending_join_messages.move_to_end(key)


def consume_join_message(chat_id: int, user_id: int) -> int | None:
    entry = _pending_join_messages.pop((chat_id, user_id), None)
    if entry is None or entry[0] < time.monotonic():
        return None
    return entry[1]


def owns_restriction(member: ChatMember, until_timestamp: int) -> bool:
    return (
        member.status == "restricted"
        and member.until_date is not None
        and int(member.until_date.timestamp()) == until_timestamp
        and all(not getattr(member, field, False) for field in ChatPermissions.model_fields)
    )


async def get_restriction(chat_id: int, user_id: int) -> JoinGateRestriction | None:
    async with get_sessionmaker()() as session:
        return await session.get(JoinGateRestriction, (chat_id, user_id))


async def _delete_row(chat_id: int, user_id: int, until_timestamp: int | None = None) -> None:
    async with get_sessionmaker().begin() as session:
        row = await session.get(JoinGateRestriction, (chat_id, user_id))
        if row is not None and (until_timestamp is None or row.until_timestamp == until_timestamp):
            await session.delete(row)


async def _delete_messages(bot: Bot, chat_id: int, *message_ids: int | None) -> None:
    for mid in dict.fromkeys(mid for mid in message_ids if mid):
        with suppress(TelegramAPIError, TimeoutError):
            await bot.delete_message(chat_id=chat_id, message_id=mid, request_timeout=4)


async def restrict_joined_member(bot: Bot, chat_id: int, user_id: int) -> int | None:
    """Skip existing restrictions unless this gate owns them."""
    now = datetime.now(UTC)
    verify_deadline = now + VERIFY_WINDOW
    join_message_id = consume_join_message(chat_id, user_id)
    record = await get_restriction(chat_id, user_id)
    member = await bot.get_chat_member(chat_id, user_id, request_timeout=4)
    if record is not None and owns_restriction(member, record.until_timestamp) and member.is_member:
        async with get_sessionmaker().begin() as session:
            row = await session.get(JoinGateRestriction, (chat_id, user_id))
            if row is not None:
                row.expires_at = verify_deadline
                if join_message_id is not None:
                    row.join_message_id = join_message_id
        return record.until_timestamp
    if member.status != "member":
        return None

    expires_at = int((now + _MUTE_DURATION).timestamp())
    # Store the expiry before the Telegram call so a restart or ambiguous
    # network failure cannot leave a successful mute without a record.
    async with get_sessionmaker().begin() as session:
        await session.merge(
            JoinGateRestriction(
                chat_id=chat_id,
                user_id=user_id,
                until_timestamp=expires_at,
                expires_at=verify_deadline,
                join_message_id=join_message_id,
            )
        )
    try:
        muted = await bot.restrict_chat_member(
            chat_id, user_id, _MUTED, until_date=expires_at,
            use_independent_chat_permissions=True, request_timeout=4,
        )
    except (TelegramNetworkError, TimeoutError):
        # A timeout may arrive after the server has actually applied the mute.
        member = await bot.get_chat_member(chat_id, user_id, request_timeout=4)
        if not owns_restriction(member, expires_at) or not member.is_member:
            raise
        muted = True
    if muted:
        return expires_at
    return None


async def set_prompt_message(
    chat_id: int, user_id: int, until_timestamp: int, prompt_message_id: int
) -> int | None:
    async with get_sessionmaker().begin() as session:
        row = await session.get(JoinGateRestriction, (chat_id, user_id))
        if row is None or row.until_timestamp != until_timestamp:
            return None
        previous = row.prompt_message_id
        row.prompt_message_id = prompt_message_id
        return previous


async def attach_join_message(chat_id: int, user_id: int, join_message_id: int) -> bool:
    async with get_sessionmaker().begin() as session:
        row = await session.get(JoinGateRestriction, (chat_id, user_id))
        if row is None:
            return False
        row.join_message_id = join_message_id
        return True


async def clear_restriction(bot: Bot, record: JoinGateRestriction) -> bool | None:
    """Report whether our mute was lifted. None indicates a Telegram failure."""
    member = await bot.get_chat_member(record.chat_id, record.user_id, request_timeout=4)
    owned = owns_restriction(member, record.until_timestamp)
    if owned:
        try:
            lifted = await bot.restrict_chat_member(
                record.chat_id, record.user_id, _UNRESTRICTED,
                use_independent_chat_permissions=True, request_timeout=4,
            )
        except (TelegramNetworkError, TimeoutError):
            # Telegram may already have restored the member while its response was lost.
            current = await bot.get_chat_member(record.chat_id, record.user_id, request_timeout=4)
            if current.status != "member":
                raise
            lifted = True
        if not lifted:
            return None
    await _delete_row(record.chat_id, record.user_id, record.until_timestamp)
    return owned


async def _kick_member(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        kicked = await bot.ban_chat_member(
            chat_id,
            user_id,
            until_date=datetime.now(UTC) + timedelta(seconds=35),
            request_timeout=4,
        )
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        reason = exc.message.lower()
        if any(token in reason for token in ("user_not_participant", "not found")):
            return True
        log.warning("群组 %s 移出超时未验证成员 %s 失败：%s", chat_id, user_id, exc.message)
        return False
    if kicked:
        with suppress(TelegramAPIError, TimeoutError):
            await bot.unban_chat_member(chat_id, user_id, only_if_banned=True, request_timeout=4)
    return bool(kicked)


async def expire_unverified_member(
    bot: Bot,
    chat_id: int,
    user_id: int,
    *,
    force: bool = False,
    scheduler: GiveawayScheduler | None = None,
) -> bool:
    """Cancel a stuck/expired verification restriction, kick the user, and delete messages."""
    async with member_lock(chat_id, user_id), gate_access(chat_id).approval():
        record = await get_restriction(chat_id, user_id)
        if record is None:
            return False
        now = datetime.now(UTC)
        if not force and record.expires_at is not None and record.expires_at > now:
            return False

        rule = await get_rule(chat_id)
        if rule is None:
            with suppress(TelegramAPIError, TimeoutError):
                await clear_restriction(bot, record)
            await _delete_messages(bot, chat_id, record.prompt_message_id)
            if scheduler is not None:
                scheduler.cancel_join_verification(chat_id, user_id)
            return False

        try:
            member = await bot.get_chat_member(chat_id, user_id, request_timeout=4)
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            reason = exc.message.lower()
            if isinstance(exc, TelegramForbiddenError) or any(
                token in reason for token in ("not found", "user_not_participant", "kicked")
            ):
                await _delete_row(chat_id, user_id, record.until_timestamp)
                await _delete_messages(bot, chat_id, record.prompt_message_id, record.join_message_id)
                if scheduler is not None:
                    scheduler.cancel_join_verification(chat_id, user_id)
                return False
            raise

        kicked = False
        if member.status in {"left", "kicked"}:
            await _delete_row(chat_id, user_id, record.until_timestamp)
            await _delete_messages(bot, chat_id, record.prompt_message_id, record.join_message_id)
        elif member.status in {"administrator", "creator"} or (
            member.status == "member" and record.expires_at is None
        ) or (
            member.status == "restricted" and not owns_restriction(member, record.until_timestamp)
        ):
            await _delete_row(chat_id, user_id, record.until_timestamp)
            await _delete_messages(bot, chat_id, record.prompt_message_id)
        else:
            kicked = await _kick_member(bot, chat_id, user_id)
            await _delete_row(chat_id, user_id, record.until_timestamp)
            await _delete_messages(bot, chat_id, record.prompt_message_id, record.join_message_id)
        if scheduler is not None:
            scheduler.cancel_join_verification(chat_id, user_id)
        return kicked


async def _restriction_pages(size: int, *, chat_id: int | None = None, due_at: datetime | None = None):
    records = select(JoinGateRestriction)
    if chat_id is not None:
        records = records.where(JoinGateRestriction.chat_id == chat_id)
    if due_at is not None:
        due = records.where(or_(JoinGateRestriction.expires_at.is_(None), JoinGateRestriction.expires_at <= due_at))
        async with get_sessionmaker()() as session:
            rows = (await session.scalars(due.order_by(JoinGateRestriction.expires_at).limit(size))).all()
        yield rows
        return

    key = tuple_(JoinGateRestriction.chat_id, JoinGateRestriction.user_id)
    ordered = records.order_by(JoinGateRestriction.chat_id, JoinGateRestriction.user_id).limit(size)
    page = ordered
    while True:
        async with get_sessionmaker()() as session:
            rows = (await session.scalars(page)).all()
        if not rows:
            return
        yield rows
        if len(rows) < size:
            return
        last = rows[-1]
        page = ordered.where(key > (last.chat_id, last.user_id))


async def sweep_unverified_members(
    bot: Bot,
    *,
    scheduler: GiveawayScheduler | None = None,
    startup: bool = False,
    limit: int = 50,
) -> int:
    now = datetime.now(UTC)
    kicked = 0
    if limit <= 0:
        return kicked
    async for rows in _restriction_pages(limit, due_at=None if startup else now):
        for row in rows:
            if startup and row.expires_at is not None and row.expires_at > now:
                if scheduler is not None:
                    scheduler.schedule_join_verification(row.chat_id, row.user_id, row.expires_at)
                continue
            try:
                if await expire_unverified_member(bot, row.chat_id, row.user_id, scheduler=scheduler):
                    kicked += 1
            except (TelegramAPIError, TimeoutError) as exc:
                log.warning(
                    "群组 %s 检查超时未验证成员 %s 失败（%s）",
                    row.chat_id, row.user_id, type(exc).__name__,
                )
    return kicked


async def release_group_restrictions(
    bot: Bot, chat_id: int, *, scheduler: GiveawayScheduler | None = None
) -> bool:
    """Called under the group rule write lock when turning the gate off."""
    async def _release(record: JoinGateRestriction) -> bool | None:
        result = await clear_restriction(bot, record)
        if result is not None:
            await _delete_messages(bot, chat_id, record.prompt_message_id)
            if scheduler is not None:
                scheduler.cancel_join_verification(chat_id, record.user_id)
        return result

    async for records in _restriction_pages(8, chat_id=chat_id):
        results = await asyncio.gather(*(_release(record) for record in records), return_exceptions=True)
        if any(result is None or isinstance(result, BaseException) for result in results):
            log.warning("群组 %s 的入群验证禁言未全部解除", chat_id)
            return False
    return True
