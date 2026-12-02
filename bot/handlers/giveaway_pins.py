from aiogram import Bot, F, Router
from aiogram.types import InaccessibleMessage, Message, MessageOriginChannel

from bot.services.giveaway_pins import observe_forward, observe_inaccessible_pin


def build_giveaway_pin_router() -> Router:
    router = Router(name="giveaway_pins")

    @router.message(F.chat.type.in_({"group", "supergroup"}), F.is_automatic_forward | F.pinned_message)
    async def on_discussion_post(message: Message, bot: Bot) -> None:
        target = message.pinned_message or message
        if target.chat.id != message.chat.id:
            return
        copy = (target.chat.id, target.message_id)
        if isinstance(target, InaccessibleMessage):
            await observe_inaccessible_pin(bot, copy)
        elif target.is_automatic_forward and isinstance(target.forward_origin, MessageOriginChannel):
            origin = target.forward_origin
            await observe_forward(bot, (origin.chat.id, origin.message_id), copy)

    return router
