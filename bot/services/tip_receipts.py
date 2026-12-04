"""Deliver paid tips after commit, including after a restart or Telegram backoff."""

import logging
from datetime import UTC, datetime, timedelta

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.types import ReplyParameters
from sqlalchemy import delete, select, update

from bot.db.base import get_sessionmaker
from bot.db.models import PendingTipReceipt, PointsEntry
from bot.services.game_media import send_game_post

log = logging.getLogger(__name__)
RECEIPT_LIFETIME = timedelta(hours=48)


async def deliver(bot, scheduler, chat_id: int, command_id: int) -> None:
    # Settlement queued the command for deletion even if Telegram never accepts the receipt.
    await scheduler.delete_due_group_message(chat_id, command_id)
    notice = PendingTipReceipt
    key = (notice.chat_id == chat_id, notice.command_id == command_id)
    now = datetime.now(UTC)
    lease = now + timedelta(minutes=2)
    async with get_sessionmaker().begin() as session:
        claimed = await session.execute(update(notice).where(*key, notice.retry_at <= now).values(retry_at=lease))
        if not claimed.rowcount:
            return
        row = await session.get(notice, (chat_id, command_id))
        posted_at = await session.scalar(select(PointsEntry.created_at).where(
            PointsEntry.key == f"tip:{chat_id}:{command_id}:out",
        ))
        if posted_at is None or posted_at + RECEIPT_LIFETIME <= now:
            await session.delete(row)
            return
        deadline = posted_at + RECEIPT_LIFETIME
    try:
        await send_game_post(
            bot, chat_id, "tip", row.caption, message_thread_id=row.message_thread_id, request_timeout=10,
            reply_parameters=ReplyParameters(message_id=row.reply_to_id, allow_sending_without_reply=True),
        )
    except (TelegramAPIError, TimeoutError) as exc:
        delay = 30
        permanent = False
        if isinstance(exc, TelegramRetryAfter):
            delay = max(1, exc.retry_after)
        elif isinstance(exc, (TelegramForbiddenError, TelegramBadRequest, TelegramNotFound)):
            delay = 3600
            permanent = any(reason in exc.message.lower() for reason in (
                "bot was kicked", "bot is not a member", "chat not found", "message thread not found",
            ))
            log.warning("打赏回执 %s/%s 发送失败（%s）", chat_id, command_id, type(exc).__name__)
        async with get_sessionmaker().begin() as session:
            if permanent:
                await session.execute(delete(notice).where(*key, notice.retry_at == lease))
            else:
                retry_at = min(deadline, datetime.now(UTC) + timedelta(seconds=delay))
                await session.execute(update(notice).where(*key, notice.retry_at == lease).values(retry_at=retry_at))
        return
    async with get_sessionmaker().begin() as session:
        await session.execute(delete(notice).where(*key, notice.retry_at == lease))


async def retry_due(bot, scheduler) -> None:
    async with get_sessionmaker()() as session:
        due = (await session.execute(
            select(PendingTipReceipt.chat_id, PendingTipReceipt.command_id)
            .where(PendingTipReceipt.retry_at <= datetime.now(UTC)).order_by(PendingTipReceipt.retry_at).limit(20)
        )).all()
    for chat_id, command_id in due:
        await deliver(bot, scheduler, chat_id, command_id)
