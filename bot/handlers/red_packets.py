from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from math import ceil
from time import monotonic

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import CallbackQuery, Message

from bot.handlers.common import answer_notice
from bot.service_scope import member_access
from bot.services import points, red_packets
from bot.services.game_media import send_game_post
from bot.services.red_packets import RedPacketButton
from bot.services.scheduler import GiveawayScheduler

_GROUPS = {"group", "supergroup"}


def build_red_packet_router() -> Router:
    router = Router(name="red_packets")
    # Only membership checks in progress hold these keys. No ledger or Telegram
    # state is cached; a failed check immediately releases the user and slot.
    pending: set[tuple[int, int, int, str, int]] = set()
    feedback_check = asyncio.Lock()
    membership_retry_at = 0.0
    # A player can see the panel before Telegram returns its message ID to the sender.
    publishing: dict[tuple[int, str], asyncio.Event] = {}

    @router.message(F.chat.type.in_(_GROUPS), F.text.strip().regexp(r"^(?:红包|口令)(?:\s|$)"), ~F.forward_origin, ~F.via_bot)
    async def on_open(message: Message, scheduler: GiveawayScheduler | None = None) -> None:
        sender = message.from_user
        if sender is None or sender.is_bot or message.sender_chat:
            return
        body = message.text.strip()
        phrase = blessing = None
        shares = red_packets.SLOTS
        if body.startswith("口令"):
            fields = body.split(maxsplit=3)
            units = points.parse_units(fields[1]) if len(fields) == 4 else None
            if units is None or not re.fullmatch(r"[0-9]{1,2}", fields[2]):
                await answer_notice(message, "格式：口令 总积分 份数 口令内容。例如「口令 20 5 今晚吃火锅」。", scheduler)
                return
            shares, phrase = int(fields[2]), fields[3]
        else:
            match = re.fullmatch(r"红包\s+([0-9]+(?:\.[0-9]+)?)(?:\s*(?:积分|分)(?=\s|$))?(?:\s+(.+))?",
                                 body, flags=re.DOTALL)
            units = points.parse_units(match[1]) if match else None
            if units is None:
                await answer_notice(message, "发送「红包 50」或「红包 50 祝大家好运」即可发出积分红包。", scheduler)
                return
            blessing = match[2]
        try:
            packet = await red_packets.open_packet(message.chat.id, message.message_id, sender.id,
                                                   sender.full_name, units, blessing, passphrase=phrase, shares=shares)
        except points.RuleError as exc:
            await answer_notice(message, str(exc), scheduler)
            return
        if packet is None:
            return
        text, markup = red_packets.render(packet, photo=True)
        publication = None
        if phrase is not None:
            publication = publishing[message.chat.id, phrase] = asyncio.Event()
        try:
            kind = "passphrase" if phrase is not None else "red_packet"
            sent, photo = await send_game_post(
                message.bot, message.chat.id, kind, text, reply_markup=markup,
                message_thread_id=message.message_thread_id if message.is_topic_message else None,
                request_timeout=5,
            )
        except (TelegramAPIError, TimeoutError):
            await red_packets.cancel_unpublished(packet.id)
            with suppress(TelegramAPIError, TimeoutError):
                await answer_notice(message, "红包发送失败，积分已退回。", scheduler)
            return
        else:
            await red_packets.bind_message(packet.id, sent.message_id, photo=photo)
        finally:
            if publication is not None:
                publication.set()
                if publishing.get((message.chat.id, phrase)) is publication:
                    del publishing[message.chat.id, phrase]
        if scheduler is not None:
            if phrase is not None:
                await scheduler.delete_due_group_message(message.chat.id, message.message_id)
            else:
                scheduler.schedule_group_message_deletion(message.chat.id, message.message_id)

    async def matching_phrase(message: Message):
        phrase = message.text.strip()
        ready = publishing.get((message.chat.id, phrase))
        if ready is not None:
            await ready.wait()
        packet_id = red_packets.match_passphrase(message.chat.id, message.message_id, phrase)
        return {"packet_id": packet_id, "phrase": phrase} if packet_id is not None else False

    @router.message(F.chat.type.in_(_GROUPS), F.text, ~F.forward_origin, ~F.via_bot,
                    ~F.sender_chat, ~F.from_user.is_bot, matching_phrase)
    async def on_phrase(message: Message, packet_id: int, phrase: str, scheduler: GiveawayScheduler) -> None:
        sender = message.from_user
        try:
            handled = await red_packets.claim_by_phrase(packet_id, message.chat.id, message.message_id,
                                                       phrase, sender.id, sender.full_name)
        except points.RuleError:
            # A full wallet cannot accept this share. Leave it for the next player.
            await scheduler.delete_group_message(message.chat.id, message.message_id)
            return
        if not handled:
            # Another claim may have finished this packet during the membership check.
            raise SkipHandler()
        await scheduler.delete_due_group_message(message.chat.id, message.message_id)

    @router.callback_query(RedPacketButton.filter(), flags={"checks_group_member": True})
    async def on_click(query: CallbackQuery, callback_data: RedPacketButton, require_group_member: bool = False) -> None:
        nonlocal membership_retry_at
        message = query.message
        if (
            not isinstance(message, Message) or message.chat.type not in _GROUPS
            or message.from_user is None or message.from_user.id != query.bot.id
            or message.forward_origin or query.from_user.is_bot
        ):
            if require_group_member:
                await query.answer()
            else:
                await query.answer("请在群内原红包消息上操作。", show_alert=True)
            return

        chat_id, message_id, packet_id = message.chat.id, message.message_id, callback_data.packet_id
        user = query.from_user
        keys = {(chat_id, message_id, packet_id, "user", user.id)}
        if callback_data.slot != red_packets.STOP:
            keys.add((chat_id, message_id, packet_id, "slot", callback_data.slot))
        if pending.intersection(keys):
            with suppress(TelegramAPIError, TimeoutError):
                notice = None if require_group_member else "正在处理领取请求，请稍后再试。"
                await query.bot.answer_callback_query(query.id, text=notice, request_timeout=4)
            return

        pending.update(keys)
        verified = False
        precheck_failed = False
        try:
            wait = ceil(membership_retry_at - monotonic())
            if wait > 0:
                raise points.RuleError(f"群成员查询暂时限流，请在 {wait} 秒后重试。")
            try:
                await red_packets.check_click(packet_id, chat_id, message_id, callback_data.slot, user.id)
            except points.RuleError:
                precheck_failed = True
                raise
            try:
                member = await query.bot.get_chat_member(chat_id, user.id, request_timeout=4)
            except TelegramRetryAfter as exc:
                wait = max(1, exc.retry_after)
                membership_retry_at = max(membership_retry_at, monotonic() + wait)
                raise points.RuleError(f"群成员查询暂时限流，请在 {wait} 秒后重试。") from exc
            except (TelegramAPIError, TimeoutError) as exc:
                raise points.RuleError("暂时无法核对群成员身份，请重试。") from exc
            admin = member.status in {"administrator", "creator"}
            verified = admin or member.status == "member" or (member.status == "restricted" and member.is_member)
            if callback_data.slot == red_packets.STOP:
                if not admin:
                    raise points.RuleError("只有本群管理员可以终止红包。")
                await red_packets.stop_packet(packet_id, chat_id, message_id)
                notice = "红包已终止，剩余积分已退回。"
            else:
                if not verified:
                    raise points.RuleError("只有本群成员可以抢红包。")
                amount = await red_packets.grab(packet_id, chat_id, message_id, callback_data.slot, user.id, user.full_name)
                if amount < 0:
                    notice = f"💥 踩雷了！系统已回收 {points.fmt(-amount)} 积分。"
                else:
                    notice = f"🧧 抢到 {points.fmt(amount)} 积分！"
        except points.RuleError as exc:
            notice = str(exc)
        finally:
            pending.difference_update(keys)
        if require_group_member and not verified:
            # Give a member their rejection reason without queuing a lookup for every stale click.
            if precheck_failed and not feedback_check.locked():
                async with feedback_check:
                    verified = await member_access(query.bot, user.id)
            if not verified:
                notice = None
        with suppress(TelegramAPIError, TimeoutError):
            await query.bot.answer_callback_query(query.id, text=notice, show_alert=bool(notice), request_timeout=4)

    return router
