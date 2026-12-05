"""Settle the group points game and keep the result on a single Telegram message."""

import logging
import secrets
from datetime import UTC, datetime, timedelta
from math import ceil

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from sqlalchemy import func, select, update

from bot.db.base import get_sessionmaker
from bot.db.models import RobberyResult
from bot.db.repo import blacklist_ids
from bot.i18n import t
from bot.services import points
from bot.services.game_media import send_game_post
from bot.services.scheduler import group_message_lock
from bot.utils.esc import user_mention

log = logging.getLogger(__name__)
DAILY_LIMIT = 10
COOLDOWN = timedelta(seconds=45)
SUCCESS_PERCENT = 65
DOUBLE_PERCENT = 5
NOTICE_LIFETIME = timedelta(seconds=30)


def _receipt(row: RobberyResult, base: int, actor_name: str, target_name: str) -> str:
    # Both names appear twice, so reserve space for the story in a 1024-unit caption.
    actor = user_mention(row.actor_id, actor_name[:90])
    target = user_mention(row.target_id, target_name[:90])
    if row.success:
        kind = "lucky" if row.doubled else "success"
        title = "🍀 抢劫成功 · 好运翻倍" if row.doubled else "🎯 抢劫成功"
        payment = f"{actor} 从 {target} 手里抢到"
    else:
        kind = "unlucky" if row.doubled else "failure"
        title = "🫠 抢劫失手 · 霉运翻倍" if row.doubled else "🪤 抢劫失手"
        payment = f"{actor} 赔给 {target}"
    story = secrets.choice(t(f"robbery.{kind}").splitlines()).format(actor=actor, target=target)
    rolled = base * (2 if row.doubled else 1)
    detail = f"本次掷出 {base} × 2 = {rolled} 分。" if row.doubled else ""
    if row.units < rolled * 10:
        detail += f"付款方可用整分不足 {rolled} 分，按实际余额结算。"
    return "\n".join(filter(None, (title, story, detail, f"{payment} <b>{points.fmt(row.units)} 积分</b>。")))


async def settled(chat_id: int, command_id: int) -> RobberyResult | None:
    async with get_sessionmaker()() as s:
        return await s.get(RobberyResult, (chat_id, command_id))


async def play(chat_id: int, command_id: int, actor_id: int, target_id: int, *, now: datetime | None = None,
               receipt_id: int | None = None, actor_name: str = "", target_name: str = "",
               receipt_photo: bool = False, message_thread_id: int | None = None) -> RobberyResult | None:
    async with points.write() as s:
        if await s.get(RobberyResult, (chat_id, command_id)) is not None:
            return None
        if actor_id == target_id:
            raise points.RuleError("不能抢劫自己，请回复另一位群友。")
        if await blacklist_ids(s, (actor_id, target_id)):
            raise points.RuleError("当前无法与这位群友进行抢劫。")
        when = now or datetime.now(UTC)
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        start = points.day_start(when)
        day_count = select(func.count()).select_from(RobberyResult).where(
            RobberyResult.settled_at >= start, RobberyResult.settled_at < start + timedelta(days=1),
        )
        initiated, targeted = (await s.execute(select(
            day_count.where(RobberyResult.actor_id == actor_id).scalar_subquery(),
            day_count.where(RobberyResult.target_id == target_id).scalar_subquery(),
        ))).one()
        if initiated >= DAILY_LIMIT:
            raise points.RuleError(f"今天的 {DAILY_LIMIT} 次抢劫机会已用完，北京时间零点刷新。")
        if targeted >= DAILY_LIMIT:
            raise points.RuleError(f"对方今天已被抢 {DAILY_LIMIT} 次，北京时间零点后才能再次被抢。")
        for role, uid, notice in (
            (RobberyResult.actor_id, actor_id, "你刚发起过抢劫"),
            (RobberyResult.target_id, target_id, "对方刚被抢过，正在保护期内"),
        ):
            last = await s.scalar(select(RobberyResult.settled_at).where(
                role == uid, RobberyResult.settled_at > when - COOLDOWN,
            ).order_by(RobberyResult.settled_at.desc()).limit(1))
            if last is not None:
                remaining = ceil((last + COOLDOWN - when).total_seconds())
                raise points.RuleError(f"{notice}，请在 {remaining} 秒后再试。")
        actor_units = await points.balance(s, actor_id)
        target_units = await points.balance(s, target_id)
        if min(actor_units, target_units) < 10:
            raise points.RuleError("双方都至少需要 1 积分才能抢劫，本次不计次数。")
        success = secrets.randbelow(100) < SUCCESS_PERCENT
        base = 1 + secrets.randbelow(4)
        doubled = secrets.randbelow(100) < DOUBLE_PERCENT
        payer, recipient = (target_id, actor_id) if success else (actor_id, target_id)
        available = target_units if success else actor_units
        units = 10 * min(base * (2 if doubled else 1), available // 10)
        key = f"rob:{chat_id}:{command_id}"
        reason = "抢劫得手" if success else "抢劫赔付"
        if not await points.change(s, payer, -units, key + ":out", reason, created_at=when):
            raise points.RuleError("这条抢劫指令已处理。")
        if not await points.change(s, recipient, units, key + ":in", reason, created_at=when):
            raise points.RuleError("这条抢劫指令已处理。")
        row = RobberyResult(chat_id=chat_id, command_id=command_id, actor_id=actor_id, target_id=target_id,
                            settled_at=when, success=success, doubled=doubled, units=units, receipt_id=receipt_id,
                            receipt_photo=receipt_photo, message_thread_id=message_thread_id)
        if receipt_id is not None:
            row.receipt_text = _receipt(row, base, actor_name, target_name)
            row.receipt_due = when
        s.add(row)
        return row


async def publish_receipt(bot: Bot, row: RobberyResult, scheduler) -> None:
    async with group_message_lock(row.chat_id, row.receipt_id):
        latest = await settled(row.chat_id, row.command_id)
        if (latest is None or latest.receipt_id != row.receipt_id or latest.receipt_due is None
                or latest.receipt_due > datetime.now(UTC)):
            return
        await _deliver_receipt(bot, latest, scheduler)


async def _deliver_receipt(bot: Bot, row: RobberyResult, scheduler) -> None:
    message_id = row.receipt_id
    is_photo = row.receipt_photo
    retry_at = None
    try:
        try:
            if is_photo:
                await bot.edit_message_caption(caption=row.receipt_text, chat_id=row.chat_id,
                                               message_id=message_id, request_timeout=5)
            else:
                await bot.edit_message_text(text=row.receipt_text, chat_id=row.chat_id, message_id=message_id,
                                            request_timeout=5)
        except TelegramBadRequest as exc:
            reason = str(exc).lower()
            if "message to edit not found" in reason:
                # Telegram can rate-limit the edit for longer than the progress notice lives.
                replacement, is_photo = await send_game_post(
                    bot, row.chat_id, "robbery", row.receipt_text, message_thread_id=row.message_thread_id,
                    request_timeout=5,
                )
                message_id = replacement.message_id
            elif "message is not modified" not in reason:
                raise
        await scheduler.expire_group_message(row.chat_id, message_id, delay=NOTICE_LIFETIME)
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound) as exc:
        log.warning("无法更新抢劫收据 %s/%s（%s）", row.chat_id, message_id, type(exc).__name__)
    except (TelegramAPIError, TimeoutError) as exc:
        delay = max(1, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 15
        retry_at = datetime.now(UTC) + timedelta(seconds=delay)
    async with get_sessionmaker().begin() as s:
        await s.execute(update(RobberyResult).where(
            RobberyResult.chat_id == row.chat_id, RobberyResult.command_id == row.command_id,
            RobberyResult.receipt_due == row.receipt_due,
        ).values(receipt_id=message_id, receipt_photo=is_photo, receipt_due=retry_at))


async def retry_receipts(bot: Bot, scheduler) -> None:
    async with get_sessionmaker()() as s:
        rows = list(await s.scalars(select(RobberyResult).where(RobberyResult.receipt_due <= datetime.now(UTC))
                                    .order_by(RobberyResult.receipt_due).limit(20)))
    for row in rows:
        await scheduler.delete_group_message(row.chat_id, row.command_id)
        await publish_receipt(bot, row, scheduler)
