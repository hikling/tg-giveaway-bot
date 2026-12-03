"""Approve Telegram join requests after checking the configured channels."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import Annotated, Literal

from aiogram import Bot, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    CallbackQuery,
    ChatJoinRequest,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from pydantic import Field

from bot.db.models import JoinGate
from bot.services.channels import (
    missing_channels,
    requirement_buttons,
    unlinked_requirement_notice,
)
from bot.services.join_gate import gate_access, get_rule, member_is_blacklisted, member_lock
from bot.utils.esc import esc
from bot.utils.ids import MAX_DB_ID, DatabaseId

log = logging.getLogger(__name__)
_Verdict = Literal["disabled", "blocked", "checking", "missing", "retry", "approved"]


class JoinGateCb(CallbackData, prefix="join_gate"):
    group_id: Annotated[int, Field(ge=-MAX_DB_ID - 1, lt=0)]
    applicant_id: DatabaseId


async def _send_request_notice(
    bot: Bot, group_id: int, user_chat_id: int, uid: int, text: str,
    *, markup: InlineKeyboardMarkup | None = None,
) -> None:
    try:
        try:
            await bot.send_message(
                user_chat_id, text, reply_markup=markup, link_preview_options={"is_disabled": True},
                request_timeout=2,
            )
        except (TelegramBadRequest, TelegramForbiddenError):
            if user_chat_id == uid:
                raise
            # The request's temporary chat may have expired. A user who has
            # previously started the bot may still be reachable in their inbox.
            await bot.send_message(
                uid, text, reply_markup=markup, link_preview_options={"is_disabled": True},
                request_timeout=2,
            )
    except (TelegramAPIError, TimeoutError) as exc:
        log.info("入群验证私信未送达，群组 %s，%s", group_id, type(exc).__name__)


async def _verify(
    bot: Bot, group_id: int, uid: int, *, notify_chat_id: int | None = None,
) -> tuple[_Verdict, JoinGate | None]:
    guard = member_lock(group_id, uid)
    if guard.locked():
        return "checking", None
    async with guard:
        rule = await get_rule(group_id)
        if rule is None or not rule.channels:
            return "disabled", None
        if await member_is_blacklisted(uid):
            return "blocked", None

        try:
            async with asyncio.timeout(8):
                missing = await missing_channels(bot, uid, rule.channels)
        except TimeoutError:
            return "retry", rule

        current = rule
        try:
            async with asyncio.timeout(11 if notify_chat_id is not None else 6), gate_access(group_id).approval():
                current = await get_rule(group_id)
                if current is None or not current.channels:
                    return "disabled", None
                if await member_is_blacklisted(uid):
                    return "blocked", None
                if (rule.channels, rule.invite_link) != (current.channels, current.invite_link):
                    return "retry", current
                if missing:
                    return "missing", current
                if notify_chat_id is not None:
                    # Telegram may withdraw the temporary chat as soon as the
                    # request is approved, so notify after checking and before approval.
                    await _send_request_notice(
                        bot, group_id, notify_chat_id, uid,
                        f"✅ <b>{esc(current.title)}</b> 频道验证通过\n\n"
                        "已核对全部必加频道，正在批准你的入群申请。请返回群组查看。",
                    )
                if await bot.approve_chat_join_request(group_id, uid, request_timeout=5):
                    return "approved", current
        except TelegramBadRequest as exc:
            reason = exc.message.lower()
            if "user_already_participant" in reason or "already a participant" in reason:
                return "approved", current
            log.info("入群请求暂未批准，群组 %s，%s", group_id, type(exc).__name__)
        except (TelegramAPIError, TimeoutError) as exc:
            log.info("入群请求暂未批准，群组 %s，%s", group_id, type(exc).__name__)
        return "retry", current


def _prompt(rule: JoinGate, callback_data: JoinGateCb) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        f"🔐 <b>{esc(rule.title)}</b> 入群验证\n\n"
        f"请点击下方按钮加入频道，然后点击「验证并入群」。"
        f"{unlinked_requirement_notice(rule.channels)}"
    )
    return text, requirement_buttons(
        rule.channels,
        InlineKeyboardButton(text="验证并入群", callback_data=callback_data.pack()),
    )


def build_join_gate_router() -> Router:
    router = Router(name="join_gate")

    @router.chat_join_request()
    async def on_join_request(request: ChatJoinRequest, bot: Bot) -> None:
        uid = request.from_user.id
        if request.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP} or request.from_user.is_bot:
            return

        # Telegram's assigned-bot query protocol requires an immediate answer.
        # Queue it as a normal pending request so the same verification flow applies.
        query_id = getattr(request, "query_id", None)
        if query_id:
            answer_query = getattr(bot, "answer_chat_join_request_query", None)
            if answer_query is None or not await get_rule(request.chat.id):
                return
            try:
                if not await answer_query(query_id, "queue", request_timeout=5):
                    return
            except (TelegramAPIError, TimeoutError) as exc:
                log.info("入群审核请求暂无法排队，群组 %s，%s", request.chat.id, type(exc).__name__)
                return

        verdict, rule = await _verify(bot, request.chat.id, uid, notify_chat_id=request.user_chat_id)
        if verdict not in {"missing", "retry"} or rule is None:
            return

        text, markup = _prompt(rule, JoinGateCb(group_id=request.chat.id, applicant_id=uid))
        await _send_request_notice(bot, request.chat.id, request.user_chat_id, uid, text, markup=markup)

    @router.callback_query(JoinGateCb.filter())
    async def on_recheck(query: CallbackQuery, callback_data: JoinGateCb, bot: Bot) -> None:
        message = query.message
        if (
            query.from_user.id != callback_data.applicant_id
            or not isinstance(message, Message)
            or message.chat.type != ChatType.PRIVATE
            or message.from_user is None
            or message.from_user.id != bot.id
            or message.reply_markup is None
            or not any(
                button.callback_data == callback_data.pack()
                for row in message.reply_markup.inline_keyboard for button in row
            )
        ):
            await query.answer("请在机器人发给你的入群验证消息中操作。", show_alert=True)
            return

        verdict, rule = await _verify(bot, callback_data.group_id, callback_data.applicant_id)
        reply = {
            "blocked": "无法批准这次入群申请，请联系群管理员。",
            "disabled": "该群的入群验证已关闭，请联系群管理员。",
            "checking": "正在核对频道成员身份，请稍候。",
            "missing": "还未验证通过。请核对所有必加频道后重试。",
            "retry": "暂未完成验证或入群审批，请稍后重试。",
            "approved": "验证通过，已批准你的入群申请。",
        }[verdict]
        await query.answer(reply, show_alert=verdict != "approved")
        if verdict == "approved":
            with suppress(TelegramAPIError, TimeoutError):
                await message.edit_text(f"✅ {reply}")
        elif rule is not None:
            text, markup = _prompt(rule, callback_data)
            if message.html_text != text:
                with suppress(TelegramAPIError, TimeoutError):
                    await message.edit_text(text, reply_markup=markup, link_preview_options={"is_disabled": True})

    return router
