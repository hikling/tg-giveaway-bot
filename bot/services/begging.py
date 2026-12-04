"""Group requests for a single, donor-funded gift of one to four whole points."""

import logging
import math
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
from sqlalchemy import delete, func, or_, select, update

from bot.db.base import get_sessionmaker
from bot.db.models import BeggingDecline, BeggingRequest
from bot.db.repo import blacklist_ids, is_blacklisted
from bot.i18n import t
from bot.services import points
from bot.utils.esc import user_mention

log = logging.getLogger(__name__)
DAILY_LIMIT = 15
REFUSAL_LIMIT = 3
COOLDOWN = timedelta(seconds=45)
# Sending normally takes at most five seconds. A crashed sender must not keep a quota slot.
SEND_RESERVATION = timedelta(minutes=1)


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
                if vote.retry_notice:
                    vote.retry_notice = False
                    return row, True
                raise points.RuleError("你已经点过「不施舍」了，每人只算一票。")
            if await s.get(BeggingDecline, (request_id, callback_id)) is not None:
                raise points.RuleError("这次点击已处理。")
            s.add(BeggingDecline(request_id=request_id, callback_id=callback_id, actor_id=actor_id))
            row.decline_count += 1
            if row.decline_count == REFUSAL_LIMIT:
                row.rejected_at = row.receipt_due = datetime.now(UTC)
                voter = user_mention(actor_id, actor_name)
                requester = user_mention(row.requester_id, row.requester_name)
                row.receipt_text = (f"🥣 {voter}投下最后一票，{requester}只好把空碗倒扣收摊。\n\n"
                                    "已有 3 位群友不施舍，本次乞求已结束。发起人需等 45 秒才能再发起。")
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
        row.receipt_due = datetime.now(UTC)
        await s.execute(delete(BeggingDecline).where(BeggingDecline.request_id == request_id))
        return row, True


async def retry_decline_notice(request_id: int, actor_id: int) -> None:
    """Allow another click to retry the group message without taking back the vote."""
    async with points.write() as s:
        await s.execute(update(BeggingDecline).where(
            BeggingDecline.request_id == request_id, BeggingDecline.actor_id == actor_id,
        ).values(retry_notice=True))


async def publish_receipt(bot: Bot, row: BeggingRequest) -> None:
    """An edit can be repeated after a restart without replaying the transfer."""
    text = row.receipt_text
    if text is None:  # A donation settled on an older version may still have a pending receipt.
        donor = user_mention(row.donor_id, row.donor_name)
        requester = user_mention(row.requester_id, row.requester_name)
        text = f"🪙 {donor} 施舍给 {requester} {points.fmt(row.units)} 积分，已到账。本次乞求已结束。"
    retry_at = None
    try:
        await bot.edit_message_text(
            chat_id=row.chat_id, message_id=row.panel_id, reply_markup=None, request_timeout=5,
            text=text,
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
