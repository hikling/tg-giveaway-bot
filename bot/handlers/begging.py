from contextlib import suppress

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import StateFilter
from aiogram.types import CallbackQuery, Message

from bot.service_scope import GROUP_ID, is_service_member
from bot.services import begging, points
from bot.services.scheduler import GiveawayScheduler


def build_begging_router() -> Router:
    router = Router(name="begging")
    publishing: set[int] = set()

    @router.message(F.chat.id == GROUP_ID, StateFilter(None), F.text.strip() == "求求大佬施舍",
                    ~F.sender_chat, ~F.forward_origin, ~F.via_bot)
    async def open_panel(message: Message, scheduler: GiveawayScheduler) -> None:
        user = message.from_user
        if user is None or user.is_bot or message.message_id in publishing:
            return
        publishing.add(message.message_id)
        try:
            row = await begging.open_request(message.chat.id, message.message_id, user.id, user.full_name)
            if row is None:
                return
            try:
                sent = await message.bot(message.answer(
                    begging.panel_text(row), reply_markup=begging.panel_keyboard(row),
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
                return
            await scheduler.delete_group_message(message.chat.id, message.message_id)
        except points.RuleError as exc:
            await message.answer(str(exc))
            await scheduler.delete_group_message(message.chat.id, message.message_id)
        finally:
            publishing.discard(message.message_id)

    @router.callback_query(begging.BeggingButton.filter())
    @router.callback_query(begging.PanelButton.filter())
    async def respond(query: CallbackQuery, callback_data: begging.BeggingButton) -> None:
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
                reply_to_id=(callback_data.command_id if isinstance(callback_data, begging.PanelButton)
                             else original.message_id if original else None),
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
        if give:
            answer = f"已赠送 {points.fmt(row.units)} 积分。"
        elif row.rejected_at is not None:
            answer = f"第 {begging.REFUSAL_LIMIT} 票，本次乞求已结束。"
        else:
            answer = "已记下你的选择。"
        with suppress(TelegramAPIError, TimeoutError):
            await query.bot.answer_callback_query(query.id, text=answer, request_timeout=4)
        await begging.publish_receipt(query.bot, row)

    return router
