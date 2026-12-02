"""Restrict Telegram group activity at both the update and Bot API boundaries."""

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import GetChat
from aiogram.types import Chat, Update

GROUP_ID = -1003511277189
CHANNEL_ID = -1003971742299
SCOPE_NOTICE = "机器人仅服务指定群组和频道。"


class OutsideServiceChat(TelegramForbiddenError):
    """A permanent local refusal, including for destinations saved by an older release."""


def permits_chat(chat: Chat) -> bool:
    if chat.type == "private":
        return chat.id > 0
    if chat.type == "channel":
        return chat.id == CHANNEL_ID
    return chat.type in {"group", "supergroup"} and chat.id == GROUP_ID


async def service_update(handler, event: Update, data):
    chat = data.get("event_chat")
    if chat is not None and permits_chat(chat):
        return await handler(event, data)
    return None


async def service_request(make_request, bot: Bot, method):
    target = getattr(method, "chat_id", None)
    if target is None:
        return await make_request(bot, method)
    if isinstance(target, str) and not target.lstrip("-").isdigit():
        if isinstance(method, GetChat):
            chat = await make_request(bot, method)
            if chat.id not in (GROUP_ID, CHANNEL_ID) or not permits_chat(chat):
                raise OutsideServiceChat(method, SCOPE_NOTICE)
            return chat
        # Resolve a public username again before use and address the immutable ID.
        chat = await bot.get_chat(target, request_timeout=5)
        method = method.model_copy(update={"chat_id": chat.id})
        target = chat.id
    if int(target) <= 0 and int(target) not in (GROUP_ID, CHANNEL_ID):
        raise OutsideServiceChat(method, SCOPE_NOTICE)
    return await make_request(bot, method)
