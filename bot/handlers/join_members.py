"""Verify members who enter a protected supergroup without an approval link."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import JOIN_TRANSITION, ChatMemberUpdatedFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    CallbackQuery,
    ChatMemberUpdated,
    InlineKeyboardButton,
    Message,
)

from bot.services.channels import (
    missing_channels,
    requirement_buttons,
    unlinked_requirement_notice,
)
from bot.services.join_gate import gate_access, get_rule, member_is_blacklisted, member_lock
from bot.services.join_members import (
    VERIFY_WINDOW,
    attach_join_message,
    clear_restriction,
    consume_join_message,
    expire_unverified_member,
    get_restriction,
    remember_join_message,
    restrict_joined_member,
    set_prompt_message,
)
from bot.services.scheduler import GiveawayScheduler
from bot.utils.esc import user_mention
from bot.utils.ids import DatabaseId

log = logging.getLogger(__name__)


class JoinMemberCb(CallbackData, prefix="join_member"):
    user_id: DatabaseId
    until_timestamp: DatabaseId


async def _missing(bot: Bot, user_id: int, channels: list[str]) -> tuple[str, ...]:
    try:
        async with asyncio.timeout(8):
            return await missing_channels(bot, user_id, channels)
    except TimeoutError:
        return tuple(channels)


def _verify_button(user_id: int, until_timestamp: int) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text="验证频道并恢复发言",
        callback_data=JoinMemberCb(user_id=user_id, until_timestamp=until_timestamp).pack(),
    )


def build_join_members_router() -> Router:
    router = Router(name="join_members")

    @router.message(F.chat.type == ChatType.SUPERGROUP, F.new_chat_members)
    async def on_new_chat_members(message: Message) -> None:
        chat_id = message.chat.id
        if await get_rule(chat_id) is None:
            return
        for joined in message.new_chat_members or ():
            if joined.is_bot:
                continue
            async with member_lock(chat_id, joined.id):
                if not await attach_join_message(chat_id, joined.id, message.message_id):
                    remember_join_message(chat_id, joined.id, message.message_id)

    @router.chat_member(ChatMemberUpdatedFilter(JOIN_TRANSITION))
    async def on_member_join(
        event: ChatMemberUpdated, bot: Bot, scheduler: GiveawayScheduler | None = None,
    ) -> None:
        member = event.new_chat_member
        user = member.user
        chat_id = event.chat.id
        if (
            event.chat.type != ChatType.SUPERGROUP or event.from_user.id == bot.id
            or user.is_bot or member.status not in {"member", "restricted"}
        ):
            return

        try:
            async with member_lock(chat_id, user.id), gate_access(chat_id).approval():
                rule = await get_rule(chat_id)
                if rule is None or not rule.channels:
                    return
                if await member_is_blacklisted(user.id):
                    await bot.ban_chat_member(chat_id, user.id, request_timeout=4)
                    return
                mention = user_mention(user.id, user.full_name)
                missing = await _missing(bot, user.id, rule.channels)
                if not missing:
                    consume_join_message(chat_id, user.id)
                    record = await get_restriction(chat_id, user.id)
                    if record is not None and await clear_restriction(bot, record) is None:
                        return
                    if scheduler is not None:
                        scheduler.cancel_join_verification(chat_id, user.id)
                    sent = await bot.send_message(
                        chat_id, f"✅ {mention} 频道验证通过。", request_timeout=4,
                    )
                    if scheduler is not None:
                        scheduler.schedule_group_message_deletion(chat_id, sent.message_id)
                    return

                until = await restrict_joined_member(bot, chat_id, user.id)
                if until is None:
                    return
                markup = requirement_buttons(missing, _verify_button(user.id, until))
                try:
                    sent = await bot.send_message(
                        chat_id,
                        f"🔐 {mention}，请在 60 秒内点击下方按钮加入频道，再点「验证频道并恢复发言」，超时将移出群组。"
                        f"{unlinked_requirement_notice(missing)}",
                        reply_markup=markup,
                        link_preview_options={"is_disabled": True},
                        request_timeout=4,
                    )
                except (TelegramAPIError, TimeoutError):
                    # A member needs a way to finish verification. Do not
                    # intentionally leave them muted without a usable notice.
                    record = await get_restriction(chat_id, user.id)
                    if record is not None:
                        await clear_restriction(bot, record)
                    raise
                prompt_id = getattr(sent, "message_id", None)
                if prompt_id is not None:
                    old_prompt_id = await set_prompt_message(chat_id, user.id, until, prompt_id)
                    if old_prompt_id and old_prompt_id != prompt_id:
                        with suppress(TelegramAPIError, TimeoutError):
                            await bot.delete_message(chat_id, old_prompt_id, request_timeout=4)
                record = await get_restriction(chat_id, user.id)
                deadline = (
                    record.expires_at
                    if record is not None and record.expires_at is not None
                    else datetime.now(UTC) + VERIFY_WINDOW
                )
                if scheduler is not None:
                    scheduler.schedule_join_verification(chat_id, user.id, deadline)
        except (TelegramAPIError, TimeoutError) as exc:
            log.warning("群组 %s 的进群后验证未完成（%s）", chat_id, type(exc).__name__)

    @router.callback_query(JoinMemberCb.filter())
    async def on_verify_member(
        query: CallbackQuery, callback_data: JoinMemberCb, bot: Bot,
        scheduler: GiveawayScheduler | None = None,
    ) -> None:
        message = query.message
        uid = query.from_user.id
        if (
            uid != callback_data.user_id or not isinstance(message, Message)
            or message.chat.type != ChatType.SUPERGROUP or message.from_user is None
            or message.from_user.id != bot.id or message.reply_markup is None
            or not any(
                button.callback_data == callback_data.pack()
                for row in message.reply_markup.inline_keyboard for button in row
            )
        ):
            await query.answer("请使用群里发给你本人的验证按钮。", show_alert=True)
            return

        chat_id = message.chat.id
        lock = member_lock(chat_id, uid)
        if lock.locked():
            await query.answer("正在核对频道，请稍候。", show_alert=True)
            return

        expired = False
        try:
            async with lock, gate_access(chat_id).approval():
                record = await get_restriction(chat_id, uid)
                if record is None or record.until_timestamp != callback_data.until_timestamp:
                    await query.answer("这条验证已失效。", show_alert=True)
                    return
                if await member_is_blacklisted(uid):
                    await query.answer("无法通过这次入群验证，请联系群管理员。", show_alert=True)
                    return
                if record.expires_at is not None and record.expires_at <= datetime.now(UTC):
                    expired = True
                else:
                    rule = await get_rule(chat_id)
                    if rule is not None:
                        missing = await _missing(bot, uid, rule.channels)
                        if missing:
                            await query.answer("还有频道未通过验证，请加入后重试。", show_alert=True)
                            markup = requirement_buttons(
                                missing, _verify_button(uid, callback_data.until_timestamp)
                            )
                            with suppress(TelegramAPIError, TimeoutError):
                                await bot.edit_message_text(
                                    text=f"🔐 {user_mention(uid, query.from_user.full_name)}，请在 60 秒内点击下方按钮加入频道并完成验证。"
                                    f"{unlinked_requirement_notice(missing)}",
                                    chat_id=chat_id, message_id=message.message_id,
                                    reply_markup=markup, link_preview_options={"is_disabled": True},
                                    request_timeout=4,
                                )
                            return
                    lifted = await clear_restriction(bot, record)
                    if lifted is not None and scheduler is not None:
                        scheduler.cancel_join_verification(chat_id, uid)
        except (TelegramAPIError, TimeoutError) as exc:
            log.warning("群组 %s 的频道验证重试失败（%s）", chat_id, type(exc).__name__)
            lifted = None

        if expired:
            with suppress(TelegramAPIError, TimeoutError):
                await query.answer("验证已超时（超过 60 秒），将被移出群组。", show_alert=True)
            await expire_unverified_member(bot, chat_id, uid, scheduler=scheduler)
            return

        if lifted is None:
            await query.answer("暂时无法恢复发言，请稍后重试。", show_alert=True)
            return
        reply = "验证通过，已恢复发言。" if lifted else "本次验证的禁言已失效，请联系群管理员核对发言权限。"
        with suppress(TelegramAPIError, TimeoutError):
            await query.answer(reply, show_alert=not lifted)
        with suppress(TelegramAPIError, TimeoutError):
            await bot.edit_message_text(
                text=f"{user_mention(uid, query.from_user.full_name)} {reply}",
                chat_id=chat_id, message_id=message.message_id, request_timeout=4,
            )
        if lifted and scheduler is not None:
            scheduler.schedule_group_message_deletion(chat_id, message.message_id)

    return router
