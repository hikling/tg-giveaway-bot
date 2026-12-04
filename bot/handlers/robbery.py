from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.types import Message

from bot.service_scope import GROUP_ID, is_service_member
from bot.services import points, robbery
from bot.services.game_media import send_game_post
from bot.services.scheduler import GiveawayScheduler, group_message_lock


def build_robbery_router() -> Router:
    router = Router(name="robbery")
    processing: set[int] = set()

    @router.message(F.chat.id == GROUP_ID, F.text.strip() == "抢劫", StateFilter(None),
                    ~F.sender_chat, ~F.forward_origin, ~F.via_bot)
    async def play(message: Message, scheduler: GiveawayScheduler) -> None:
        actor = message.from_user
        if actor is None or actor.is_bot or message.message_id in processing:
            return
        chat_id, command_id = message.chat.id, message.message_id
        processing.add(command_id)
        try:
            if await robbery.settled(chat_id, command_id) is not None:
                await scheduler.delete_group_message(chat_id, command_id)
                return
            original = message.reply_to_message
            target = original.from_user if original else None
            if not original or original.chat.id != chat_id or original.sender_chat or not target or target.is_bot:
                raise points.RuleError("请回复本群另一位群友的消息，发送「抢劫」。")
            if actor.id == target.id:
                raise points.RuleError("不能抢劫自己，请回复另一位群友。")
            try:
                member = await is_service_member(message.bot, target.id)
            except (TelegramAPIError, TimeoutError) as exc:
                raise points.RuleError("暂时无法核对对方的群成员身份，请稍后重试。") from exc
            if not member:
                raise points.RuleError("对方已不在服务群内，无法抢劫。")
            # Obtain a Telegram message we can edit and retry before moving any points.
            thread_id = message.message_thread_id if message.is_topic_message else None
            receipt, is_photo = await send_game_post(
                message.bot, chat_id, "robbery", "🎲 正在结算这次抢劫……",
                message_thread_id=thread_id, reply_parameters=original.as_reply_parameters(allow_sending_without_reply=True),
                request_timeout=5,
            )
            await scheduler.expire_group_message(chat_id, receipt.message_id, delay=robbery.NOTICE_LIFETIME)
            try:
                result = await robbery.play(chat_id, command_id, actor.id, target.id, receipt_id=receipt.message_id,
                                            actor_name=actor.full_name, target_name=target.full_name,
                                            receipt_photo=is_photo, message_thread_id=thread_id)
            except points.RuleError as exc:
                async with group_message_lock(chat_id, receipt.message_id):
                    try:
                        edit = receipt.edit_caption(caption=str(exc)) if is_photo else receipt.edit_text(str(exc))
                        await message.bot(edit, request_timeout=5)
                    except TelegramBadRequest as edit_error:
                        if "message to edit not found" not in str(edit_error).lower():
                            raise
                        receipt = await message.answer(str(exc))
                    await scheduler.expire_group_message(chat_id, receipt.message_id, delay=robbery.NOTICE_LIFETIME)
            else:
                if result is None:  # Another worker already owns the receipt for this command.
                    await scheduler.delete_group_message(chat_id, receipt.message_id)
                else:
                    await scheduler.delete_group_message(chat_id, command_id)
                    await robbery.publish_receipt(message.bot, result, scheduler)
                    return
        except points.RuleError as exc:
            notice = await message.answer(str(exc))
            await scheduler.expire_group_message(chat_id, notice.message_id, delay=robbery.NOTICE_LIFETIME)
        finally:
            processing.discard(command_id)
        await scheduler.delete_group_message(chat_id, command_id)

    return router
