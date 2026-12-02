from __future__ import annotations

import re
from contextlib import suppress

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message

from bot.handlers.common import answer_notice
from bot.services import points, red_packets
from bot.services.red_packets import RedPacketButton
from bot.services.scheduler import GiveawayScheduler

_GROUPS = {"group", "supergroup"}


def build_red_packet_router() -> Router:
    router = Router(name="red_packets")

    @router.message(F.chat.type.in_(_GROUPS), F.text.strip().regexp(r"^红包(?:\s|$)"), ~F.forward_origin, ~F.via_bot)
    async def on_open(message: Message, scheduler: GiveawayScheduler | None = None) -> None:
        sender = message.from_user
        if sender is None or sender.is_bot or message.sender_chat:
            return
        args = message.text.strip().split(maxsplit=1)
        value = re.sub(r"\s*(?:积分|分)$", "", args[1]) if len(args) == 2 else ""
        units = points.parse_units(value)
        if units is None:
            await answer_notice(message, "发送「红包 50」即可从自己的余额发出 50 积分红包。", scheduler)
            return
        try:
            packet = await red_packets.open_packet(message.chat.id, message.message_id, sender.id, sender.full_name, units)
        except points.RuleError as exc:
            await answer_notice(message, str(exc), scheduler)
            return
        if packet is None:
            return
        text, markup = red_packets.render(packet)
        try:
            sent = await message.bot.send_message(
                chat_id=message.chat.id, text=text, reply_markup=markup,
                message_thread_id=message.message_thread_id if message.is_topic_message else None,
                request_timeout=5,
            )
        except (TelegramAPIError, TimeoutError):
            await red_packets.cancel_unpublished(packet.id)
            with suppress(TelegramAPIError, TimeoutError):
                await answer_notice(message, "红包发送失败，积分已退回。", scheduler)
            return
        await red_packets.bind_message(packet.id, sent.message_id)
        if scheduler is not None:
            scheduler.schedule_group_message_deletion(message.chat.id, message.message_id)

    @router.callback_query(RedPacketButton.filter())
    async def on_click(query: CallbackQuery, callback_data: RedPacketButton) -> None:
        message = query.message
        if (
            not isinstance(message, Message) or message.chat.type not in _GROUPS
            or message.from_user is None or message.from_user.id != query.bot.id
            or query.from_user.is_bot
        ):
            await query.answer("请在群内原红包消息上操作。", show_alert=True)
            return

        chat_id, message_id, packet_id = message.chat.id, message.message_id, callback_data.packet_id
        user = query.from_user
        try:
            member = await query.bot.get_chat_member(chat_id, user.id, request_timeout=4)
        except (TelegramAPIError, TimeoutError):
            await query.answer("暂时无法核对群成员身份，请重试。", show_alert=True)
            return
        admin = member.status in {"administrator", "creator"}
        if not (admin or member.status == "member" or (member.status == "restricted" and member.is_member)):
            await query.answer("只有本群成员可以抢红包。", show_alert=True)
            return

        try:
            if callback_data.slot == red_packets.STOP:
                if not admin:
                    await query.answer("只有本群管理员可以终止红包。", show_alert=True)
                    return
                await red_packets.stop_packet(packet_id, chat_id, message_id)
                notice = "红包已终止，剩余积分已退回。"
            else:
                amount = await red_packets.grab(packet_id, chat_id, message_id, callback_data.slot, user.id, user.full_name)
                if amount < 0:
                    notice = f"💥 踩雷了！系统已回收 {points.fmt(-amount)} 积分。"
                else:
                    notice = f"🧧 抢到 {points.fmt(amount)} 积分！"
        except points.RuleError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        with suppress(TelegramAPIError, TimeoutError):
            await query.answer(notice, show_alert=True)
        await red_packets.refresh(query.bot, packet_id)

    return router
