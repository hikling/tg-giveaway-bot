"""Restrict Telegram group activity at both the update and Bot API boundaries."""

import asyncio
from math import ceil
from time import monotonic
from weakref import WeakKeyDictionary, WeakValueDictionary

from aiogram import Bot
from aiogram.dispatcher.flags import get_flag
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import GetChat, GetChatMember
from aiogram.types import Chat, Update

GROUP_ID = -1003511277189
CHANNEL_ID = -1003971742299
SCOPE_NOTICE = "机器人仅服务指定群组和频道。"
_checks: WeakValueDictionary[tuple[int, int], asyncio.Task] = WeakValueDictionary()
_retry_at: WeakKeyDictionary[Bot, float] = WeakKeyDictionary()


class OutsideServiceChat(TelegramForbiddenError):
    """A permanent local refusal, including for destinations saved by an older release."""


class MemberLookupTimeout(TimeoutError):
    """An outbound private message has not reached the sendMessage request yet."""


def permits_chat(chat: Chat) -> bool:
    if chat.type == "private":
        return chat.id > 0
    if chat.type == "channel":
        return chat.id == CHANNEL_ID
    return chat.type in {"group", "supergroup"} and chat.id == GROUP_ID


async def _lookup_member(bot: Bot, uid: int) -> str | None:
    wait = ceil(_retry_at.get(bot, 0) - monotonic())
    if wait > 0:
        raise TelegramRetryAfter(GetChatMember(chat_id=GROUP_ID, user_id=uid), "成员核对暂时限流", wait)
    try:
        async with asyncio.timeout(4):
            member = await bot.get_chat_member(GROUP_ID, uid)
    except TelegramRetryAfter as exc:
        _retry_at[bot] = max(_retry_at.get(bot, 0), monotonic() + max(1, exc.retry_after))
        raise
    except TelegramBadRequest as exc:
        if any(reason in exc.message.lower() for reason in ("user not found", "member not found", "user_not_participant")):
            return None
        raise
    if member.status in {"member", "administrator", "creator"} or (
        member.status == "restricted" and getattr(member, "is_member", False)
    ):
        return member.status
    return None


async def service_member_role(bot: Bot, uid: int) -> str | None:
    # Share only an in-flight lookup. A completed check cannot authorize a later request.
    key = (id(bot), uid)
    task = _checks.get(key)
    if task is None or task.done():
        task = asyncio.create_task(_lookup_member(bot, uid))
        _checks[key] = task
    return await asyncio.shield(task)


async def is_service_member(bot: Bot, uid: int) -> bool:
    return await service_member_role(bot, uid) is not None


async def service_update(handler, event: Update, data):
    chat = data.get("event_chat")
    if chat is None or not permits_chat(chat):
        return None
    # Telegram membership events, channel posts and group service messages run
    # housekeeping even when the affected member is leaving or still applying.
    if event.callback_query:
        actor = event.callback_query.from_user
    elif event.message:
        if chat.id == GROUP_ID and (event.message.is_automatic_forward or event.message.pinned_message
                                    or event.message.new_chat_members or event.message.left_chat_member):
            return await handler(event, data)
        if event.message.sender_chat:
            return None
        actor = event.message.from_user
    else:
        return await handler(event, data)
    if actor is None or actor.is_bot or (chat.type == "private" and actor.id != chat.id):
        return None
    if chat.id == GROUP_ID:
        data["require_group_member"] = True
        return await handler(event, data)
    if await member_access(data["bot"], actor.id):
        return await handler(event, data)
    return None


async def member_access(bot: Bot, uid: int) -> bool:
    try:
        return await is_service_member(bot, uid)
    except (TelegramAPIError, TimeoutError):
        return False


async def group_access(handler, event, data):
    # Busy handlers can defer the lookup until a request actually needs a reply or write.
    if data.get("require_group_member") and not get_flag(data, "checks_group_member"):
        if not await member_access(data["bot"], event.from_user.id):
            return None
    return await handler(event, data)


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
    if int(target) > 0 and method.__api_method__ not in {"deleteMessage", "deleteMessages"}:
        try:
            member = await is_service_member(bot, int(target))
        except TimeoutError as exc:
            raise MemberLookupTimeout("服务群身份核对超时") from exc
        if not member:
            raise OutsideServiceChat(method, "该用户不是服务群成员。")
    return await make_request(bot, method)
