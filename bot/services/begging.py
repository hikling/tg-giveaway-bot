"""Group requests for a single, donor-funded gift of one to four whole points."""

import logging
import secrets
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from sqlalchemy import delete, select, update

from bot.db.base import get_sessionmaker
from bot.db.models import BeggingDecline, BeggingRequest
from bot.db.repo import blacklist_ids, is_blacklisted
from bot.services import points
from bot.utils.esc import user_mention

log = logging.getLogger(__name__)


async def open_request(chat_id: int, command_id: int, uid: int, name: str) -> BeggingRequest | None:
    async with points.write() as s:
        row = await s.scalar(select(BeggingRequest).where(
            BeggingRequest.chat_id == chat_id, BeggingRequest.command_id == command_id,
        ))
        if row is not None and (row.panel_id is not None or row.requester_id != uid):
            return None
        if await is_blacklisted(s, uid):
            raise points.RuleError("当前无法发起乞求。")
        if await points.balance(s, uid) >= 20:
            raise points.RuleError("只有可用积分低于 2 分时才能发起乞求。")
        if row is None:
            row = BeggingRequest(chat_id=chat_id, command_id=command_id, requester_id=uid, requester_name=name[:160])
            s.add(row)
            await s.flush()
        return row


async def bind_panel(request_id: int, panel_id: int) -> bool:
    async with points.write() as s:
        row = await s.get(BeggingRequest, request_id)
        if row is None or panel_id <= 0:
            return False
        if row.panel_id is None:
            row.panel_id = panel_id
        return row.panel_id == panel_id


async def respond(
    request_id: int, chat_id: int, panel_id: int, requester_id: int,
    actor_id: int, actor_name: str, *, give: bool, callback_id: str, reply_to_id: int | None,
) -> tuple[BeggingRequest, bool]:
    async with points.write() as s:
        row = await s.get(BeggingRequest, request_id)
        if row is None or (row.chat_id, row.requester_id) != (chat_id, requester_id):
            raise points.RuleError("请在原乞求面板上操作。")
        # A click can arrive after Telegram delivers the panel but before bind_panel commits.
        if row.panel_id is None and reply_to_id == row.command_id:
            row.panel_id = panel_id
        if panel_id <= 0 or row.panel_id != panel_id:
            raise points.RuleError("请在原乞求面板上操作。")
        if row.donor_id is not None:
            return row, False
        if actor_id == requester_id:
            raise points.RuleError("这是你自己的乞求，请等其他群友回应。")
        if await blacklist_ids(s, (actor_id, requester_id)):
            raise points.RuleError("当前无法参与这次乞求。")
        if not give:
            if await s.get(BeggingDecline, (request_id, callback_id)) is not None:
                raise points.RuleError("这次点击已处理。")
            s.add(BeggingDecline(request_id=request_id, callback_id=callback_id))
            return row, True

        maximum = min(4, (await points.balance(s, actor_id)) // 10)
        if maximum < 1:
            raise points.RuleError("至少需要 1 分可用积分才能施舍。")
        units = (1 + secrets.randbelow(maximum)) * 10
        key = f"beg:{request_id}"
        if not await points.change(s, actor_id, -units, key + ":out", "施舍群友"):
            raise points.RuleError("这笔施舍已处理。")
        if not await points.change(s, requester_id, units, key + ":in", "收到施舍"):
            raise points.RuleError("这笔施舍已处理。")
        row.donor_id, row.donor_name, row.units = actor_id, actor_name[:160], units
        row.receipt_due = datetime.now(UTC)
        await s.execute(delete(BeggingDecline).where(BeggingDecline.request_id == request_id))
        return row, True


async def undo_decline(request_id: int, callback_id: str) -> None:
    """Allow another click if the group reply could not be sent."""
    async with points.write() as s:
        await s.execute(delete(BeggingDecline).where(
            BeggingDecline.request_id == request_id, BeggingDecline.callback_id == callback_id,
        ))


async def publish_receipt(bot: Bot, row: BeggingRequest) -> None:
    """An edit can be repeated after a restart without replaying the transfer."""
    donor = user_mention(row.donor_id, row.donor_name)
    requester = user_mention(row.requester_id, row.requester_name)
    retry_at = None
    try:
        await bot.edit_message_text(
            chat_id=row.chat_id, message_id=row.panel_id, reply_markup=None, request_timeout=5,
            text=f"🪙 {donor} 施舍给 {requester} {points.fmt(row.units)} 积分，已到账。本次乞求已结束。",
        )
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound) as exc:
        if "message is not modified" not in str(exc).lower():
            log.warning("无法更新乞求面板 %s（%s）", row.id, type(exc).__name__)
    except (TelegramAPIError, TimeoutError) as exc:
        wait = max(1, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 15
        retry_at = datetime.now(UTC) + timedelta(seconds=wait)
    async with get_sessionmaker().begin() as s:
        await s.execute(update(BeggingRequest).where(
            BeggingRequest.id == row.id, BeggingRequest.receipt_due == row.receipt_due,
        ).values(receipt_due=retry_at))


async def retry_receipts(bot: Bot) -> None:
    async with get_sessionmaker()() as s:
        rows = (await s.scalars(select(BeggingRequest).where(BeggingRequest.receipt_due <= datetime.now(UTC))
                                .order_by(BeggingRequest.receipt_due).limit(20))).all()
    for row in rows:
        await publish_receipt(bot, row)
