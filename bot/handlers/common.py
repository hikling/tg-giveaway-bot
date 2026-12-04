import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import timedelta
from typing import Any

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandObject
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message, TelegramObject

from bot.db.base import get_sessionmaker
from bot.db.models import PointsEntry
from bot.service_scope import GROUP_ID
from bot.services.groups import record_bot_group, remove_bot_group
from bot.services.scheduler import GiveawayScheduler

_GROUP_CHAT_TYPES = {ChatType.GROUP, ChatType.SUPERGROUP}
_AT_COMMAND_RE = re.compile(r"^@[A-Za-z0-9_]+\s+/")


def is_group_command(message: Message) -> bool:
    text = (message.text or message.caption or "").strip()
    if not text:
        return False
    if (len(text) > 1 and text.startswith("/")) or _AT_COMMAND_RE.match(text):
        return True
    for entity in (*(message.entities or ()), *(message.caption_entities or ())):
        if entity.type == "bot_command":
            return True
    return False


def build_group_command_cleanup_router() -> Router:
    router = Router(name="group_command_cleanup")

    @router.callback_query(F.data.regexp(r"^beg2?:[0-9]+:[0-9]+:(?:give|pass)(?::[0-9]+)?$"))
    async def retire_old_panel(query: CallbackQuery) -> None:
        notice = "乞讨功能已下线。"
        with suppress(TelegramAPIError, TimeoutError):
            await query.answer(notice)
        message = query.message
        if (not isinstance(message, Message) or message.chat.id != GROUP_ID
                or not message.from_user or message.from_user.id != query.bot.id
                or message.forward_origin or message.via_bot or not message.reply_markup
                or not any(b.callback_data == query.data for line in message.reply_markup.inline_keyboard for b in line)):
            return
        # A gift may have settled just before the upgrade while its panel edit was pending.
        request_id, requester_id = query.data.split(":")[1:3]
        async with get_sessionmaker()() as session:
            credit = await session.get(PointsEntry, f"beg:{request_id}:in")
        if credit and str(credit.user_id) == requester_id:
            notice += f" 本次施舍的 {credit.units // 10} 积分已到账。"
        with suppress(TelegramAPIError, TimeoutError):
            await message.edit_text(notice)

    @router.message(F.chat.type.in_(_GROUP_CHAT_TYPES), F.func(is_group_command))
    async def delete_unmatched_group_command(message: Message) -> None:
        if message.from_user and message.from_user.is_bot:
            return
        with suppress(TelegramAPIError, TimeoutError):
            await message.delete()

    @router.my_chat_member(F.chat.type.in_(_GROUP_CHAT_TYPES))
    async def track_bot_group(event: ChatMemberUpdated) -> None:
        status = str(
            getattr(event.new_chat_member.status, "value", event.new_chat_member.status) or ""
        )
        sm = get_sessionmaker()
        async with sm() as session:
            if status in {"member", "administrator"} or (
                status == "restricted" and getattr(event.new_chat_member, "is_member", True)
            ):
                await record_bot_group(session, event.chat.id, event.chat.title)
            elif status in {"left", "kicked"}:
                await remove_bot_group(session, event.chat.id)
            await session.commit()

    return router


async def lang_of(user_id: int) -> str:
    return "zh"


async def schedule_command_deletion(
    handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
    event: TelegramObject,
    data: dict[str, Any],
) -> Any:
    # Inner middleware runs only after a command and its permission filters match.
    if (
        isinstance(event, Message)
        and event.chat.type in _GROUP_CHAT_TYPES
        and isinstance(data.get("command"), CommandObject)
    ):
        scheduler: GiveawayScheduler = data["scheduler"]
        scheduler.schedule_group_message_deletion(event.chat.id, event.message_id)
    return await handler(event, data)


async def answer_notice(
    message: Message,
    text: str,
    scheduler: GiveawayScheduler | None = None,
    *,
    delay: timedelta | None = None,
    reply: bool = False,
) -> None:
    sent = await (message.reply if reply else message.answer)(text)
    if scheduler is not None and message.chat.type in _GROUP_CHAT_TYPES:
        if delay is None:
            scheduler.schedule_group_message_deletion(sent.chat.id, sent.message_id)
        else:
            scheduler.schedule_group_message_deletion(sent.chat.id, sent.message_id, delay=delay)
