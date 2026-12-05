from __future__ import annotations

import asyncio
import logging
import math
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from aiogram import Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from bot.callbacks.factories import GuaranteeCb, JoinCb, LegacyGuaranteeCb, PoetryCb
from bot.db.base import get_sessionmaker
from bot.db.models import GiveawayStatus
from bot.db.repo import claim_giveaway, ensure_user, get_giveaway, has_participated, is_blacklisted
from bot.i18n import t
from bot.keyboards.participate import participate_keyboard
from bot.poetry import Poem, question_for
from bot.services import points
from bot.services.channels import display_requirement, linked_requirements, missing_channels
from bot.services.giveaway import draw_if_full, publish_draw
from bot.services.notifier import winner_delivery_lock
from bot.services.poetry import Challenge, answer, get_challenge, record_delivery
from bot.services.publication import cancel_post_count_sync, schedule_post_count_sync
from bot.settings import get_settings
from bot.utils.antiabuse import account_age_gate

log = logging.getLogger(__name__)


def question_message(challenge: Challenge) -> tuple[str, InlineKeyboardMarkup]:
    question = question_for(challenge.question_id, challenge.options)
    if question is None:
        raise ValueError("无效的题目或选项")
    is_poem = isinstance(question, Poem)
    text = t(
        "poetry.question" if is_poem else "poetry.song",
        id=challenge.giveaway_id,
        title=question.title if is_poem else "",
        author=question.author if is_poem else "",
        prompt=question.prompt,
        remaining=challenge.remaining,
        seconds=max(0, math.ceil((challenge.expires_at - datetime.now(UTC)).total_seconds()))
        if challenge.expires_at
        else 60,
    )
    buttons = [
        InlineKeyboardButton(
            text=f"{i + 1}．{option}",
            callback_data=PoetryCb(
                giveaway_id=challenge.giveaway_id, nonce=challenge.nonce, choice=i
            ).pack(),
        )
        for i, option in enumerate(challenge.options)
    ]
    return text, InlineKeyboardMarkup(inline_keyboard=[buttons[:2], buttons[2:]])


async def _eligible(cq: CallbackQuery, gid: int) -> bool:
    settings = get_settings()
    uid = cq.from_user.id
    if settings.account_age_gate and not account_age_gate(uid, settings.min_user_id):
        await cq.answer(t("join.too_new"), show_alert=True)
        return False
    async with get_sessionmaker()() as session:
        gw = await get_giveaway(session, gid)
        error = None
        if (
            gw is None
            or gw.status != GiveawayStatus.running
            or (gw.draw_mode != "count" and gw.end_at <= datetime.now(UTC))
        ):
            error = "join.ended"
        elif gw.publishing:
            error = "join.publishing"
        elif await is_blacklisted(session, uid):
            error = "join.banned"
        elif await has_participated(session, gid, uid):
            error = "join.already"
        else:
            channels = [*(gw.required_channels or []), *(gw.required_groups or [])]
    if error:
        await cq.answer(t(error), show_alert=True)
        return False
    if channels:
        missing = await missing_channels(cq.bot, uid, channels)
        if missing:
            notice = t(
                "join.not_member", channels="\n".join(display_requirement(raw) for raw in missing)
            )
            if len(notice) <= 190 and not any("|" in raw for raw in missing):
                await cq.answer(notice, show_alert=True)
            else:
                # Telegram回调弹窗最多200字符；完整要求发私聊，避免多群组时按钮报错。
                try:
                    await cq.bot.send_message(
                        uid, t("join.not_member", channels=linked_requirements(missing))
                    )
                    summary = "请先加入必加频道和群组，完整清单已发送到私聊。"
                except (TelegramAPIError, TimeoutError):
                    summary = "请先私聊机器人发送 /start，再点击参加查看完整的必加频道和群组清单。"
                await cq.answer(summary, show_alert=True)
            return False
    return True


async def _locked_eligibility(session, gid: int, uid: int) -> str | None:
    gw = await claim_giveaway(session, gid, GiveawayStatus.running, require_open=True)
    # The UPDATE might have waited for a database writer across the deadline.
    if gw is None or (gw.draw_mode != "count" and gw.end_at <= datetime.now(UTC)):
        return "join.ended"
    if await is_blacklisted(session, uid):
        return "join.banned"
    if await has_participated(session, gid, uid):
        return "join.already"
    return None


@asynccontextmanager
async def _answer_lock(gid: int):
    # The last answer and timed draws keep this lock until all winner DMs finish.
    # A queued answer can stop as soon as the committed giveaway closes.
    lock = winner_delivery_lock(gid)
    while True:
        try:
            async with asyncio.timeout(1):
                await lock.acquire()
            break
        except TimeoutError:
            async with get_sessionmaker()() as session:
                gw = await get_giveaway(session, gid)
                closed = (
                    gw is None or gw.status != GiveawayStatus.running
                    or (gw.draw_mode != "count" and gw.end_at <= datetime.now(UTC))
                )
            if closed:
                yield False
                return
    try:
        yield True
    finally:
        lock.release()


async def _send_question(cq: CallbackQuery, challenge: Challenge) -> bool:
    text, keyboard = question_message(challenge)
    try:
        await cq.bot.send_message(cq.from_user.id, text, reply_markup=keyboard)
    except (TelegramAPIError, TimeoutError) as exc:
        if isinstance(exc, (TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter)):
            await record_delivery(challenge, cq.from_user.id, delivered=False)
        log.warning("无法向用户 %s 发送答题私信", cq.from_user.id)
        key = (
            "join.open_bot_first"
            if isinstance(exc, TelegramForbiddenError)
            else "poetry.send_failed"
        )
        await cq.answer(t(key), show_alert=True)
        return False
    active = await record_delivery(challenge, cq.from_user.id, delivered=True)
    if not active:
        await cq.answer(t("poetry.stale"), show_alert=True)
    return active


async def _report_answer(cq: CallbackQuery, result: str, challenge: Challenge | None) -> None:
    messages = {
        "ok": "join.ok",
        "already": "join.already",
        "locked": "poetry.locked",
        "stale": "poetry.stale",
        "timeout": "poetry.timeout",
        "wrong": "poetry.previous_wrong",
        "replaced": "poetry.replaced",
    }
    if result in {"wrong", "replaced"} and challenge is not None:
        # Record the answer before attempting to send the next question.
        if await _send_question(cq, challenge):
            key = "poetry.replaced" if result == "replaced" else "poetry.wrong"
            await cq.answer(t(key, remaining=challenge.remaining), show_alert=True)
    else:
        await cq.answer(t(messages[result]), show_alert=result != "ok")
    if result != "stale" and getattr(cq, "message", None) and cq.message.chat.id == cq.from_user.id:
        try:
            await cq.message.edit_text(t(messages[result]))
        except (TelegramAPIError, TimeoutError):
            log.debug("旧答题消息更新失败", exc_info=True)


def build_participate_router() -> Router:
    router = Router(name="participate")

    @router.callback_query(LegacyGuaranteeCb.filter())
    @router.callback_query(GuaranteeCb.filter())
    @router.callback_query(JoinCb.filter())
    async def on_join(cq: CallbackQuery, callback_data: JoinCb | GuaranteeCb | LegacyGuaranteeCb) -> None:
        gid, uid = callback_data.giveaway_id, cq.from_user.id
        if not await _eligible(cq, gid):
            return
        if isinstance(callback_data, LegacyGuaranteeCb):
            async with get_sessionmaker()() as session:
                reserved = await points.reservation(session, gid, uid)
            if reserved is None:
                try:
                    await cq.bot.send_message(uid, f"抽奖 #{gid} 的新保底为 30 积分领 2 个账户。请选择报名方式。",
                                              reply_markup=participate_keyboard(gid, guarantee=True))
                except (TelegramAPIError, TimeoutError):
                    await cq.answer("请先私聊机器人发送 /start，再回来选择新保底。", show_alert=True)
                    return
                await cq.answer("保底规则已更新，请在私聊确认。", show_alert=True)
                return
        try:
            async with get_sessionmaker()() as session:
                error = await _locked_eligibility(session, gid, uid)
                if error:
                    raise points.RuleError(t(error))
                await ensure_user(session, uid, cq.from_user.username)
                challenge = await get_challenge(session, gid, uid)
                if challenge and isinstance(callback_data, GuaranteeCb):
                    await points.reserve(session, gid, uid)
                if challenge is None:
                    await points.refund_failed(session, gid, uid)
                reserved = await points.reservation(session, gid, uid)
                await session.commit()
        except points.RuleError as exc:
            await cq.answer(str(exc), show_alert=True)
            return
        if challenge is None:
            await cq.answer(t("poetry.locked"), show_alert=True)
        elif await _send_question(cq, challenge):
            notice = t("poetry.sent")
            if reserved:
                price, count = points.guarantee_terms(reserved)
                notice = f"已扣 {points.fmt(price)} 分，预留 {count} 个保底账户。请在私聊答题。"
            await cq.answer(notice, show_alert=False)

    @router.callback_query(PoetryCb.filter())
    async def on_poetry(cq: CallbackQuery, callback_data: PoetryCb) -> None:
        gid, uid = callback_data.giveaway_id, cq.from_user.id
        if not await _eligible(cq, gid):
            return
        async with _answer_lock(gid) as acquired:
            if not acquired:
                await cq.answer(t("join.ended"), show_alert=True)
                return
            async with get_sessionmaker()() as session:
                error = await _locked_eligibility(session, gid, uid)
                if not error:
                    result, challenge = await answer(
                        session, gid, uid, cq.from_user.username, callback_data.nonce, callback_data.choice
                    )
                    if result == "locked":
                        await points.refund_failed(session, gid, uid)
                    draw = await draw_if_full(session, gid) if result == "ok" else None
                    await session.commit()
            if not error and draw is not None:
                cancel_post_count_sync(gid)
                # The draw is committed. A slow answer popup or edit must not
                # hold up private notifications. Join both tasks under the draw lock.
                delivery = asyncio.create_task(publish_draw(cq.bot, draw))
                try:
                    await _report_answer(cq, result, challenge)
                finally:
                    await delivery
                return
            if not error and result == "ok":
                schedule_post_count_sync(cq.bot, gid)
        if error:
            await cq.answer(t(error), show_alert=True)
            return
        await _report_answer(cq, result, challenge)

    return router
