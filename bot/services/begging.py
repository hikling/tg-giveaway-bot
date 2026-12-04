"""Group requests for a single, donor-funded gift of one to four whole points."""

import asyncio
import logging
import math
import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import delete, func, or_, select, update

from bot.db.base import get_sessionmaker
from bot.db.models import BeggingDecline, BeggingRequest
from bot.db.repo import blacklist_ids, is_blacklisted
from bot.i18n import t
from bot.services import points
from bot.utils.esc import user_mention
from bot.utils.ids import DatabaseId

log = logging.getLogger(__name__)
DAILY_LIMIT = 15
REFUSAL_LIMIT = 2
_edit_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
COOLDOWN = timedelta(seconds=45)
# Sending normally takes at most five seconds. A crashed sender must not keep a quota slot.
SEND_RESERVATION = timedelta(minutes=1)


class BeggingButton(CallbackData, prefix="beg"):
    request_id: DatabaseId
    requester_id: DatabaseId
    action: Literal["give", "pass"]


class PanelButton(BeggingButton, prefix="beg2"):
    command_id: DatabaseId


def panel_keyboard(row: BeggingRequest) -> InlineKeyboardMarkup:
    buttons = []
    for label, action in (("施舍", "give"), ("不施舍", "pass")):
        data = PanelButton(request_id=row.id, requester_id=row.requester_id, action=action, command_id=row.command_id)
        buttons.append(InlineKeyboardButton(text=label, callback_data=data.pack()))
    return InlineKeyboardMarkup(inline_keyboard=[buttons])


def panel_text(row: BeggingRequest) -> str:
    if row.receipt_text:
        return row.receipt_text
    requester = user_mention(row.requester_id, row.requester_name)
    if row.donor_id is not None:  # A donation settled before custom receipts were stored.
        donor = user_mention(row.donor_id, row.donor_name)
        return f"🪙 {donor} 施舍给 {requester} {points.fmt(row.units)} 积分，已到账。本次乞求已结束。"
    parts = [f"🙏 {requester}：求求大佬施舍！"]
    if row.rejected_at is None:
        parts.append("点「施舍」会从你的余额中随机赠送 1～4 个整分，以可用余额为限，首笔到账即收摊。\n"
                     f"{REFUSAL_LIMIT} 位不同群友点「不施舍」也会收摊，发起人冷却 45 秒。每人每天最多发起 15 次。")
    if row.decline_history:
        parts.append(row.decline_history)
    if row.decline_count:
        parts.append(f"不施舍人数：{row.decline_count}/{REFUSAL_LIMIT}")
    if row.rejected_at is not None:
        parts.append("本次乞求已结束。发起人需等 45 秒才能再发起。")
    return "\n\n".join(parts)


def random_line(key: str, row: BeggingRequest, actor_id: int, actor_name: str) -> str:
    template = secrets.choice(t("begging." + key).splitlines())
    return template.format(actor=user_mention(actor_id, actor_name),
                           requester=user_mention(row.requester_id, row.requester_name),
                           amount=points.fmt(row.units or 0))


async def _check_opening_limits(s, uid: int, now: datetime) -> None:
    last_rejection = await s.scalar(select(BeggingRequest.rejected_at).where(
        BeggingRequest.requester_id == uid, BeggingRequest.rejected_at > now - COOLDOWN,
    ).order_by(BeggingRequest.rejected_at.desc()).limit(1))
    if last_rejection is not None:
        seconds = math.ceil((last_rejection + COOLDOWN - now).total_seconds())
        raise points.RuleError(f"乞求冷却中，还需等 {seconds} 秒。")
    day = points.day_start(now)
    used = await s.scalar(select(func.count()).select_from(BeggingRequest).where(
        BeggingRequest.requester_id == uid, BeggingRequest.opened_at >= day,
        BeggingRequest.opened_at < day + timedelta(days=1),
        or_(BeggingRequest.panel_id.is_not(None), BeggingRequest.opened_at > now - SEND_RESERVATION),
    ))
    if used >= DAILY_LIMIT:
        raise points.RuleError(f"今天已发起 {DAILY_LIMIT} 次乞求，北京时间零点后可再发起。")


async def open_request(chat_id: int, command_id: int, uid: int, name: str) -> BeggingRequest | None:
    async with points.write() as s:
        row = await s.scalar(select(BeggingRequest).where(
            BeggingRequest.chat_id == chat_id, BeggingRequest.command_id == command_id,
        ))
        now = datetime.now(UTC)
        if row is not None and (row.panel_id is not None or row.requester_id != uid
                                or (row.opened_at and row.opened_at > now - SEND_RESERVATION)):
            return None
        if await is_blacklisted(s, uid):
            raise points.RuleError("当前无法发起乞求。")
        if await points.balance(s, uid) >= 20:
            raise points.RuleError("只有可用积分低于 2 分时才能发起乞求。")
        await _check_opening_limits(s, uid, now)
        if row is None:
            row = BeggingRequest(chat_id=chat_id, command_id=command_id, requester_id=uid, requester_name=name[:160])
            s.add(row)
        row.opened_at = now
        await s.flush()
        return row


async def release_opening(row: BeggingRequest) -> None:
    async with points.write() as s:
        await s.execute(update(BeggingRequest).where(
            BeggingRequest.id == row.id, BeggingRequest.panel_id.is_(None), BeggingRequest.opened_at == row.opened_at,
        ).values(opened_at=None))


async def _attach_panel(s, row: BeggingRequest, panel_id: int) -> None:
    now = datetime.now(UTC)
    if row.opened_at is None or row.opened_at <= now - SEND_RESERVATION:
        # Telegram can deliver a panel after a timeout. Reclaim a slot before activating it.
        await _check_opening_limits(s, row.requester_id, now)
        row.opened_at = now
    row.panel_id = panel_id


async def bind_panel(request_id: int, panel_id: int) -> bool:
    async with points.write() as s:
        row = await s.get(BeggingRequest, request_id)
        if row is None or panel_id <= 0:
            return False
        if row.panel_id is None:
            try:
                await _attach_panel(s, row, panel_id)
            except points.RuleError:
                return False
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
        if row.panel_id is None and panel_id > 0 and reply_to_id == row.command_id:
            await _attach_panel(s, row, panel_id)
        if panel_id <= 0 or row.panel_id != panel_id:
            raise points.RuleError("请在原乞求面板上操作。")
        if row.donor_id is not None or row.rejected_at is not None:
            return row, False
        if actor_id == requester_id:
            raise points.RuleError("这是你自己的乞求，请等其他群友回应。")
        if await blacklist_ids(s, (actor_id, requester_id)):
            raise points.RuleError("当前无法参与这次乞求。")
        if not give:
            vote = await s.scalar(select(BeggingDecline).where(
                BeggingDecline.request_id == request_id, BeggingDecline.actor_id == actor_id,
            ))
            if vote is not None:
                raise points.RuleError("你已经点过「不施舍」了，每人只算一票。")
            if await s.get(BeggingDecline, (request_id, callback_id)) is not None:
                raise points.RuleError("这次点击已处理。")
            s.add(BeggingDecline(request_id=request_id, callback_id=callback_id, actor_id=actor_id))
            row.decline_count += 1
            line = random_line("refusals", row, actor_id, actor_name)
            row.decline_history = f"{row.decline_history}\n{line}" if row.decline_history else line
            row.receipt_due = datetime.now(UTC)
            if row.decline_count >= REFUSAL_LIMIT:
                row.rejected_at = row.receipt_due
                row.receipt_text = panel_text(row)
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
        row.receipt_text = ("🪙 " + random_line("gifts", row, actor_id, actor_name)
                            + "\n\n积分已到账，本次乞求已结束。")
        if row.decline_history:
            row.receipt_text = row.decline_history + "\n\n" + row.receipt_text
        row.receipt_due = datetime.now(UTC)
        await s.execute(delete(BeggingDecline).where(BeggingDecline.request_id == request_id))
        return row, True


async def publish_receipt(bot: Bot, row: BeggingRequest) -> None:
    """Order edits for this panel; late callbacks must render the latest committed state."""
    async with _edit_locks.setdefault(row.id, asyncio.Lock()):
        async with get_sessionmaker()() as s:
            latest = await s.get(BeggingRequest, row.id)
        if latest is not None and latest.receipt_due is not None and latest.receipt_due <= datetime.now(UTC):
            await _edit_panel(bot, latest)


async def _edit_panel(bot: Bot, row: BeggingRequest) -> None:
    active = row.donor_id is None and row.rejected_at is None
    retry_at = None
    try:
        await bot.edit_message_text(
            chat_id=row.chat_id, message_id=row.panel_id, reply_markup=panel_keyboard(row) if active else None,
            request_timeout=5, text=panel_text(row),
        )
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound) as exc:
        if "message is not modified" not in str(exc).lower():
            log.warning("无法更新乞求面板 %s（%s）", row.id, type(exc).__name__)
    except (TelegramAPIError, TimeoutError) as exc:
        wait = max(1, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 15
        retry_at = datetime.now(UTC) + timedelta(seconds=wait)
    async with get_sessionmaker().begin() as s:
        saved = await s.execute(update(BeggingRequest).where(
            BeggingRequest.id == row.id, BeggingRequest.receipt_due == row.receipt_due,
            BeggingRequest.decline_count == row.decline_count, BeggingRequest.donor_id == row.donor_id,
        ).values(receipt_due=retry_at))
        if active and not saved.rowcount:
            # Another worker may already have published the closing edit while this one was in flight.
            await s.execute(update(BeggingRequest).where(
                BeggingRequest.id == row.id, BeggingRequest.receipt_due.is_(None),
                or_(BeggingRequest.rejected_at.is_not(None), BeggingRequest.donor_id.is_not(None)),
            ).values(receipt_due=datetime.now(UTC)))


async def retry_receipts(bot: Bot) -> None:
    async with get_sessionmaker()() as s:
        rows = (await s.scalars(select(BeggingRequest).where(BeggingRequest.receipt_due <= datetime.now(UTC))
                                .order_by(BeggingRequest.receipt_due).limit(20))).all()
    for row in rows:
        await publish_receipt(bot, row)
