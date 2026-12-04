from contextlib import suppress
from typing import Literal

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from bot.service_scope import GROUP_ID, is_service_member
from bot.services import begging, points
from bot.utils.esc import user_mention
from bot.utils.ids import DatabaseId


class BeggingButton(CallbackData, prefix="beg"):
    request_id: DatabaseId
    requester_id: DatabaseId
    action: Literal["give", "pass"]


def build_begging_router() -> Router:
    router = Router(name="begging")
    publishing: set[int] = set()

    @router.message(F.chat.id == GROUP_ID, StateFilter(None), F.text.strip() == "求求大佬施舍",
                    ~F.sender_chat, ~F.forward_origin, ~F.via_bot)
    async def open_panel(message: Message) -> None:
        user = message.from_user
        if user is None or user.is_bot or message.message_id in publishing:
            return
        publishing.add(message.message_id)
        try:
            row = await begging.open_request(message.chat.id, message.message_id, user.id, user.full_name)
            if row is None:
                return
            buttons = []
            for label, action in (("施舍", "give"), ("不施舍", "pass")):
                data = BeggingButton(request_id=row.id, requester_id=user.id, action=action)
                buttons.append(InlineKeyboardButton(text=label, callback_data=data.pack()))
            try:
                sent = await message.bot(message.reply(
                    f"🙏 {user_mention(user.id, user.full_name)}：求求大佬施舍！\n"
                    "点「施舍」会从你的余额中随机赠送 1～4 个整分，以可用余额为限，首笔到账即收摊。\n"
                    "3 位不同群友点「不施舍」也会收摊，发起人冷却 45 秒。每人每天最多发起 15 次。",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]),
                ), request_timeout=5)
            except TelegramRetryAfter:
                await begging.release_opening(row)
                return
            except (TelegramAPIError, TimeoutError):
                await begging.release_opening(row)
                with suppress(TelegramAPIError, TimeoutError):
                    await message.bot(message.reply("面板发送暂未确认。如果没有看到面板，请稍后重试。"), request_timeout=5)
                return
            if not await begging.bind_panel(row.id, sent.message_id):
                await sent.delete()
        except points.RuleError as exc:
            await message.reply(str(exc))
        finally:
            publishing.discard(message.message_id)

    @router.callback_query(BeggingButton.filter())
    async def respond(query: CallbackQuery, callback_data: BeggingButton) -> None:
        panel = query.message
        if (not isinstance(panel, Message) or panel.chat.id != GROUP_ID or panel.forward_origin or panel.via_bot
                or not panel.from_user or panel.from_user.id != query.bot.id or not panel.reply_markup
                or not any(b.callback_data == query.data for line in panel.reply_markup.inline_keyboard for b in line)):
            await query.answer("请在原乞求面板上操作。", show_alert=True)
            return
        actor = query.from_user
        give = callback_data.action == "give"
        original = panel.reply_to_message
        try:
            if actor.id == callback_data.requester_id:
                raise points.RuleError("这是你自己的乞求，请等其他群友回应。")
            if not await is_service_member(query.bot, callback_data.requester_id):
                raise points.RuleError("发起人已不在群内。")
            row, applied = await begging.respond(
                callback_data.request_id, panel.chat.id, panel.message_id, callback_data.requester_id,
                actor.id, actor.full_name, give=give, callback_id=query.id,
                reply_to_id=original.message_id if original else None,
            )
        except points.RuleError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        except (TelegramAPIError, TimeoutError):
            await query.answer("暂时无法核对群成员身份，请稍后重试。", show_alert=True)
            return
        if not applied:
            await query.answer("本次乞求已经结束。")
            return
        if give or row.rejected_at is not None:
            answer = f"已赠送 {points.fmt(row.units)} 积分。" if give else "第 3 票，本次乞求已结束。"
            with suppress(TelegramAPIError, TimeoutError):
                await query.bot.answer_callback_query(query.id, text=answer, request_timeout=4)
            await begging.publish_receipt(query.bot, row)
        if give:
            return
        try:
            line = begging.random_line("refusals", row, actor.id, actor.full_name)
            await query.bot(panel.reply(
                f"{line}\n\n不施舍人数：{row.decline_count}/{begging.REFUSAL_LIMIT}"
            ), request_timeout=5)
        except (TelegramAPIError, TimeoutError):
            if row.rejected_at is None:
                await begging.retry_decline_notice(row.id, actor.id)
                await query.answer("你的票已计入。群消息暂时发送失败，可点击重试。")
            return
        if row.rejected_at is None:
            await query.answer()

    return router
