"""Track and remove only the restrictions placed by the join gate."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import ChatMember, ChatPermissions
from sqlalchemy import select

from bot.db.base import get_sessionmaker
from bot.db.models import JoinGateRestriction

log = logging.getLogger(__name__)
# Telegram treats a duration above 366 days as indefinite. A recognizable
# finite expiry distinguishes our restriction from a moderator's own mute.
_MUTE_DURATION = timedelta(days=365)
_MUTED = ChatPermissions(**dict.fromkeys(ChatPermissions.model_fields, False))
_UNRESTRICTED = ChatPermissions(**dict.fromkeys(ChatPermissions.model_fields, True))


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


async def restrict_joined_member(bot: Bot, chat_id: int, user_id: int) -> int | None:
    """Skip existing restrictions unless this gate owns them."""
    record = await get_restriction(chat_id, user_id)
    member = await bot.get_chat_member(chat_id, user_id, request_timeout=4)
    if record is not None and owns_restriction(member, record.until_timestamp) and member.is_member:
        return record.until_timestamp
    if member.status != "member":
        return None

    expires_at = int((datetime.now(UTC) + _MUTE_DURATION).timestamp())
    # Store the expiry before the Telegram call so a restart or ambiguous
    # network failure cannot leave a successful mute without a record.
    async with get_sessionmaker().begin() as session:
        await session.merge(JoinGateRestriction(chat_id=chat_id, user_id=user_id, until_timestamp=expires_at))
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
    async with get_sessionmaker().begin() as session:
        row = await session.get(JoinGateRestriction, (record.chat_id, record.user_id))
        if row is not None and row.until_timestamp == record.until_timestamp:
            await session.delete(row)
    return owned


async def release_group_restrictions(bot: Bot, chat_id: int) -> bool:
    """Called under the group rule write lock when turning the gate off."""
    async with get_sessionmaker()() as session:
        records = (await session.scalars(select(JoinGateRestriction).where(
            JoinGateRestriction.chat_id == chat_id,
        ))).all()
    for start in range(0, len(records), 8):
        results = await asyncio.gather(*(
            clear_restriction(bot, record) for record in records[start:start + 8]
        ), return_exceptions=True)
        if any(result is None or isinstance(result, BaseException) for result in results):
            log.warning("群组 %s 的入群验证禁言未全部解除", chat_id)
            return False
    return True
