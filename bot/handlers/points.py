from __future__ import annotations

import asyncio
import logging
import re
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from time import monotonic

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyParameters,
    User,
)
from sqlalchemy import delete, func, select

from bot.callbacks.factories import TransferCb
from bot.db.base import get_sessionmaker
from bot.db.models import (
    Giveaway,
    GiveawayStatus,
    GroupSpeech,
    PendingTipReceipt,
    PointsGroup,
    PointsStockRelease,
)
from bot.filters.admin import IsAdmin
from bot.handlers.common import answer_notice, is_group_command
from bot.handlers.wallet_queries import WalletQueries
from bot.i18n import t
from bot.keyboards.delivery import delivery_keyboard
from bot.service_scope import GROUP_ID, SCOPE_NOTICE, member_access, service_member_role
from bot.services import blackwhite, cards, points, points_ranking, tip_receipts
from bot.services.keyword_replies import match_reply
from bot.services.scheduler import GiveawayScheduler
from bot.utils.esc import user_mention
from bot.utils.ids import parse_id

log = logging.getLogger(__name__)
GROUP = F.chat.type.in_({"group", "supergroup"})
_ADMIN_ROLES = {"administrator", "creator"}
PRIVATE = F.chat.type == "private"
GAME = re.compile(r"(斗牛|黑白)\s*([1-9][0-9]?)\s*(?:积分|分)?")
GAME_PREFIX = re.compile(r"^(斗牛|黑白)(?=\s|[0-9]|$)")
KEYCAP_EMOJI = re.compile(r"[0-9#*]\ufe0f?\u20e3")
_GROUP_REF_RE = re.compile(r"-[1-9][0-9]{0,16}")


def _parse_award(args: list[str]) -> tuple[int | None, int | None, int] | None:
    if len(args) == 2 and (user_id := parse_id(args[0])) and (units := points.parse_units(args[1])):
        return user_id, None, units

    target_chat = None
    units = None
    for token in args:
        if target_chat is None and _GROUP_REF_RE.fullmatch(token):
            target_chat = int(token)
        elif units is None and (amount := points.parse_units(token)) is not None:
            units = amount
        else:
            return None
    return None, target_chat, 10 if units is None else units


def button(label, data):
    return InlineKeyboardButton(text=label, callback_data=data)


def points_menu():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [button("💰 我的积分", "pts:wallet"), button("🎁 兑换咕咕嘎嘎号 · 20积分", "pts:shop")],
        ]
    )


async def _is_group_admin(message: Message, user_id: int) -> bool:
    member = await message.bot.get_chat_member(message.chat.id, user_id, request_timeout=5)
    return member.status in _ADMIN_ROLES


async def _notify_transfer(
    message: Message, sender: User, recipient_id: int, recipient_name: str, units: int,
    reply_to_message_id: int, *, edit_prompt: bool = False,
) -> None:
    sender_tag = user_mention(sender.id, sender.full_name)
    recipient_tag = user_mention(recipient_id, recipient_name)
    amount = points.fmt(units)
    hint = "可以私聊机器人输入 /redeem 获取谷歌账户。"
    notice = f"💸 {sender_tag} 给 {recipient_tag} 转账 {amount} 积分。\n{hint}"
    try:
        await message.bot.send_message(
            recipient_id, f"💸 {sender_tag} 给你转账 {amount} 积分。\n{hint}", request_timeout=5,
        )
    except (TelegramAPIError, TimeoutError) as exc:
        log.info("积分转账私信未送达，群组 %s（%s）", message.chat.id, type(exc).__name__)
        notice += "\n私聊通知暂未送达，可直接打开机器人私聊。"
    if edit_prompt:
        try:
            await message.edit_text(notice)
            return
        except (TelegramAPIError, TimeoutError):
            pass
    await message.answer(notice, reply_parameters=ReplyParameters(
        message_id=reply_to_message_id, allow_sending_without_reply=True,
    ))


async def shop(message, uid, queries: WalletQueries | None = None):
    offer = t("delivery.redeem_price") + "\n" + t("delivery.terms")
    if queries is not None and queries.admit(uid)[0]:
        # The confirmation transaction checks today's quota, funds and stock.
        # A recent wallet query needn't block the purchase or read the balance again.
        if queries.offer_checkout(uid):
            async with asyncio.timeout(5):
                await message.answer(offer, reply_markup=delivery_keyboard(uid))
        return
    async with get_sessionmaker()() as s:
        available = await s.scalar(
            select(func.count()).select_from(points.available_shop().subquery())
        )
        remaining = points.DAILY_LIMIT - await points.daily_used(s, uid, datetime.now(UTC))
        balance = await points.balance(s, uid)
    info = (
        f"🎁 咕咕嘎嘎账户 · 20 积分/个\n可用积分：{points.fmt(balance)} 分\n"
        f"剩余库存：{available} 个　今日可兑：{remaining} 个"
    )
    can_buy = available and remaining > 0 and balance >= points.PRICE
    async with asyncio.timeout(5):
        if can_buy:
            await message.answer(info + "\n\n" + offer, reply_markup=delivery_keyboard(uid))
            if queries is not None:
                queries.offer_checkout(uid)
        else:
            await message.answer(info)


def build_points_router():
    router = Router(name="points")
    queries = WalletQueries()

    @router.message(Command("pointsgroup"), IsAdmin())
    async def group_config(
        m: Message,
        command: CommandObject,
        scheduler: GiveawayScheduler | None = None,
    ):
        args = (command.args or "").split()
        if len(args) == 2 and _GROUP_REF_RE.fullmatch(args[1]):
            chat = int(args[1])
        elif len(args) == 1 and m.chat.type in {"group", "supergroup"}:
            chat = m.chat.id
        else:
            await answer_notice(
                m,
                "在目标群发送 /pointsgroup on 或 /pointsgroup off。私聊时在末尾加上群编号。",
                scheduler,
            )
            return
        if chat != GROUP_ID:
            await answer_notice(m, SCOPE_NOTICE, scheduler)
            return
        if args[0] not in {"on", "off"}:
            await answer_notice(
                m,
                "请使用 /pointsgroup on 开启积分，或 /pointsgroup off 关闭积分。",
                scheduler,
            )
            return
        async with points.write() as s:
            row = await s.get(PointsGroup, chat)
            if args[0] == "on" and row is None:
                s.add(PointsGroup(chat_id=chat, enabled_at=datetime.now(UTC).replace(microsecond=0)))
            elif args[0] == "off" and row is not None:
                await s.delete(row)
                await s.execute(delete(GroupSpeech).where(GroupSpeech.chat_id == chat))
                await cards.close_group_table(s, chat)
        if args[0] == "off":
            points.clear_speech_cache(chat)
            await answer_notice(m, f"群 {chat} 积分功能已关闭。", scheduler)
            return
        await answer_notice(
            m,
            "\n".join(
                [
                    f"群 {chat} 积分功能已开启。",
                    f"群友在群内发送「签到」即可每日领取 {points.fmt(points.CHECKIN_REWARD_UNITS)} 分，同时系统已开始统计开启积分后 7 天内发言的成员。",
                    "请确认机器人为本群管理员（或已在 BotFather 关闭隐私模式），否则可能无法收到普通群消息。清理签到指令需要授予机器人群管理员的删除消息权限。",
                ]
            ),
            scheduler,
        )

    @router.message(Command("points7d"), IsAdmin())
    async def award_7d(
        m: Message,
        command: CommandObject,
        scheduler: GiveawayScheduler | None = None,
    ):
        award = _parse_award((command.args or "").split())
        if award is None:
            await answer_notice(
                m,
                "单人加分：/points7d 123456789 5\n"
                "本群批量加分：/points7d [分值]，默认每人 1 分\n"
                "指定群加分：/points7d 5 -1003511277189\n"
                "群内转账：群管理员回复群友的消息，发送「转账 5」，从自己的余额扣分。"
                "当天给同一位群友的首笔直接到账，第二笔起每次由发起人确认。",
                scheduler,
            )
            return
        user_id, target_chat, units = award
        if target_chat is not None and target_chat != GROUP_ID:
            await answer_notice(m, SCOPE_NOTICE, scheduler)
            return
        amount = points.fmt(units)

        try:
            async with points.write() as s:
                batch_key = await points.begin_award(s, m.chat.id, m.message_id)
                if batch_key is None:
                    response = "这条加分指令已处理。"
                elif user_id is not None:
                    await points.change(s, user_id, units, f"{batch_key}:{user_id}", "管理员加分")
                    total = points.fmt(await points.balance(s, user_id))
                    response = f"已为用户 {user_id} 增加 {amount} 分。当前可用积分 {total} 分。"
                elif target_chat is not None and await s.get(PointsGroup, target_chat) is None:
                    response = f"群 {target_chat} 尚未开启积分。"
                else:
                    scope = f"群 {GROUP_ID} "
                    count = await points.award_recent_speakers(s, [GROUP_ID], units, batch_key)
                    if count:
                        response = f"已为{scope}近 7 天内发言的 {count} 位成员每人增加 {amount} 分。"
                    else:
                        response = f"{scope}在开启积分后近 7 天内暂无可加分的发言记录。"
        except points.RuleError as exc:
            response = str(exc)
        await answer_notice(m, response, scheduler)

    @router.message(
        F.chat.id == GROUP_ID, F.text.strip().regexp(r"^(?:转账|扣除|打赏)(?:\s|$)"), ~F.forward_origin, ~F.via_bot,
        flags={"checks_group_member": True},
    )
    async def transfer_points(m: Message, scheduler: GiveawayScheduler) -> None:
        sender = m.from_user
        if m.sender_chat or sender is None or sender.is_bot:
            return
        parts = m.text.strip().split(maxsplit=1)
        action = parts[0]
        try:
            sender_role = await service_member_role(m.bot, sender.id)
        except (TelegramAPIError, TimeoutError):
            return
        if sender_role is None or (action != "打赏" and sender_role not in _ADMIN_ROLES):
            return
        original = m.reply_to_message
        recipient = original.from_user if original is not None else None
        if (
            original is None or original.chat.id != m.chat.id or original.sender_chat
            or recipient is None or recipient.is_bot
        ):
            await m.reply(f"请回复本群一位用户的消息，发送「{action} 20」。")
            return
        amount = re.sub(r"\s*(?:积分|分)$", "", parts[1]) if len(parts) == 2 else ""
        units = points.parse_units(amount, for_tip=action == "打赏")
        if units is None:
            limit = "至少 0.1" if action == "打赏" else "0.1 至 10000"
            await m.reply(f"请输入{limit}的分值，最多一位小数。例如「{action} 2.5」。")
            return
        if action == "打赏":
            try:
                recipient_role = await service_member_role(m.bot, recipient.id)
                if recipient_role is None:
                    raise points.RuleError("只能打赏当前仍在群里的群友。")
                receipt = PendingTipReceipt(
                    chat_id=m.chat.id, command_id=m.message_id, reply_to_id=original.message_id,
                    message_thread_id=m.message_thread_id if m.is_topic_message else None,
                    caption=f"🎁 {user_mention(sender.id, sender.full_name)} 打赏给 "
                            f"{user_mention(recipient.id, recipient.full_name)} {points.fmt(units)} 积分，已到账。",
                )
                applied = await points.tip(
                    m.chat.id, m.message_id, sender.id, recipient.id, units, receipt=receipt,
                    sender_is_admin=sender_role in _ADMIN_ROLES,
                    recipient_is_admin=recipient_role in _ADMIN_ROLES,
                )
            except (TelegramAPIError, TimeoutError):
                await m.reply("暂时无法核对打赏双方的群成员身份，请稍后重试。")
                return
            except points.RuleError as exc:
                await m.reply(str(exc))
                return
            if applied:
                await tip_receipts.deliver(m.bot, scheduler, m.chat.id, m.message_id)
            return
        if action == "扣除":
            try:
                remaining = await points.deduct(m.chat.id, m.message_id, sender.id, recipient.id, units)
            except points.RuleError as exc:
                await m.reply(str(exc))
                return
            if remaining is not None:
                await m.reply(
                    f"已扣除 {user_mention(recipient.id, recipient.full_name)} {points.fmt(units)} 积分，"
                    f"剩余 {points.fmt(remaining)} 分。"
                )
            return
        try:
            transferred = await points.transfer(
                m.chat.id, m.message_id, sender.id, recipient.id, units,
                recipient_name=recipient.full_name, reply_to_message_id=original.message_id,
            )
        except points.RuleError as exc:
            await m.reply(str(exc))
            return
        if not transferred:
            return

        if isinstance(transferred, points.TransferPrompt):
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[
                button("确认", TransferCb(action="yes", owner=sender.id, command_id=m.message_id).pack()),
                button("取消", TransferCb(action="no", owner=sender.id, command_id=m.message_id).pack()),
            ]])
            try:
                prompt = await m.answer(
                    f"💸 给 {user_mention(recipient.id, recipient.full_name)} 转账 <b>{points.fmt(units)} 积分</b>\n"
                    f"今天已给该用户转账{transferred.completed_today}次，是否再次转账？",
                    reply_markup=keyboard, reply_parameters=original.as_reply_parameters(allow_sending_without_reply=True),
                )
            except (TelegramAPIError, TimeoutError):
                await m.reply("转账正在等待确认。如果没看到确认按钮，请重新发送转账指令。")
                return
            if not await points.bind_transfer_prompt(m.chat.id, m.message_id, prompt.message_id):
                with suppress(TelegramAPIError, TimeoutError):
                    await prompt.delete()
        else:
            await _notify_transfer(m, sender, recipient.id, recipient.full_name, units, original.message_id)
        await scheduler.delete_group_message(m.chat.id, m.message_id)

    @router.callback_query(TransferCb.filter())
    async def decide_transfer(cq: CallbackQuery, callback_data: TransferCb) -> None:
        message, actor = cq.message, cq.from_user
        if not isinstance(message, Message) or message.chat.type not in {"group", "supergroup"} or (
            message.from_user is None or message.from_user.id != cq.bot.id or message.forward_origin
        ):
            await cq.answer("请在群里的原转账提示上操作。", show_alert=True)
            return
        if actor.is_bot or actor.id != callback_data.owner:
            await cq.answer("只有发起这笔转账的管理员可以操作。", show_alert=True)
            return
        try:
            is_admin = await _is_group_admin(message, actor.id)
        except (TelegramAPIError, TimeoutError):
            await cq.answer("暂时无法核对群管理员身份，请稍后重试。", show_alert=True)
            return
        if not is_admin:
            await cq.answer("你当前不是本群管理员，无法操作这笔转账。", show_alert=True)
            return
        confirmed = callback_data.action == "yes"
        markup = message.reply_markup
        matches_keyboard = markup is not None and any(
            item.callback_data == cq.data for row in markup.inline_keyboard for item in row
        )
        try:
            request = await points.decide_transfer(
                message.chat.id, callback_data.command_id, actor.id, message.message_id,
                confirmed=confirmed, matches_keyboard=matches_keyboard,
            )
        except points.RuleError as exc:
            await cq.answer(str(exc), show_alert=True)
            return
        notice = "转账成功。" if confirmed else "已取消转账。"
        with suppress(TelegramAPIError, TimeoutError):
            await cq.answer(notice)
        if confirmed:
            await _notify_transfer(
                message, actor, request.recipient_id, request.recipient_name, request.units,
                request.reply_to_message_id or request.command_id, edit_prompt=True,
            )
        else:
            with suppress(TelegramAPIError, TimeoutError):
                await message.edit_text("已取消本次转账，未扣除积分。")

    @router.message(PRIVATE, Command("baodi"), IsAdmin())
    async def report(m: Message):
        async with get_sessionmaker()() as s:
            n = await points.eligible_count(s)
        await m.answer(f"🎁 当前积分够保底的玩家有 {n} 人，本场保底需准备 {n * points.GUARANTEE_COUNT} 个账户。")

    @router.message(PRIVATE, Command("pointsstock"), IsAdmin())
    async def stock(m: Message, command: CommandObject):
        lines = (command.args or "").strip().splitlines()
        target = lines[0].strip() if lines else ""
        gid = parse_id(target)
        if (target != "shop" and not gid) or len(lines) < 2:
            await m.answer(
                "第一行写 /pointsstock shop 或 /pointsstock 抽奖编号，从第二行起每行填一个账户。"
            )
            return
        try:
            async with points.write() as s:
                n = await points.load_stock(s, gid, lines[1:])
        except points.RuleError as e:
            await m.answer(str(e))
            return
        if target == "shop":
            await m.answer(f"已向独立的积分兑换奖池录入 {n} 个新账户。")
        else:
            await m.answer(f"已向抽奖 #{gid} 保底奖池录入 {n} 个新账户。")

    @router.message(PRIVATE, Command("pointsrelease"), IsAdmin())
    async def release(m: Message, command: CommandObject):
        args = (command.args or "").split()
        if len(args) != 2 or not all(parse_id(arg) for arg in args):
            await m.answer(
                "使用 /pointsrelease 抽奖编号 数量，将已结束场次的空闲保底账户转入兑换库存。"
            )
            return
        gid, count = map(int, args)
        async with points.write() as s:
            receipt = await s.get(PointsStockRelease, (m.from_user.id, m.message_id))
            gw = await s.get(Giveaway, gid)
            if receipt:
                response = f"本次已转入兑换库存 {receipt.quantity} 个账户。"
            elif not gw or gw.status == GiveawayStatus.running:
                response = "请选择已结束的抽奖。"
            else:
                moved_count = await points.release_guarantee_to_shop(s, gid, count)
                s.add(
                    PointsStockRelease(
                        admin_id=m.from_user.id, message_id=m.message_id, quantity=moved_count
                    )
                )
                response = f"已转入兑换库存 {moved_count} 个账户。"
        await m.answer(response)

    @router.message(PRIVATE, Command("redeem"))
    async def redeem_menu(m: Message):
        await shop(m, m.from_user.id, queries)

    @router.message(Command("points"), flags={"checks_group_member": True})
    @router.message(GROUP | PRIVATE, StateFilter(None), F.text.strip() == "积分", ~F.forward_origin, ~F.via_bot,
                    flags={"checks_group_member": True})
    async def wallet(m: Message, scheduler: GiveawayScheduler, command: CommandObject | None = None,
                     require_group_member: bool = False):
        if not m.from_user or m.from_user.is_bot or m.sender_chat:
            return
        private = m.chat.type == "private"
        if not private:
            if command is None:
                scheduler.schedule_group_message_deletion(m.chat.id, m.message_id)
            check = partial(member_access, m.bot, m.from_user.id) if require_group_member else None
            if await queries.admit_in_group(m.from_user.id, check):
                await queries.reply_in_group(m, scheduler)
            return
        wait, remind = queries.admit(m.from_user.id, private_message=True)
        if wait:
            if remind:
                await m.bot(m.reply(f"请在 {wait} 秒后再查询积分。"), request_timeout=5)
            return
        async with get_sessionmaker()() as s:
            response = await points.wallet_text(s, m.from_user.id, True)
        await m.bot(m.reply(response, reply_markup=points_menu()), request_timeout=5)

    @router.callback_query(F.data.in_({"pts:wallet", "pts:shop", "pts:buy"}))
    async def menu(cq: CallbackQuery):
        uid = cq.from_user.id
        if not cq.message or cq.message.chat.type != "private" or cq.message.chat.id != uid:
            await cq.answer("请在自己的私聊中操作。", show_alert=True)
            return
        if cq.data == "pts:buy":
            # An old shop message may already have a receipt keyed by its ID.
            # Upgrade it in place so it can never debit a second time.
            try:
                await cq.message.edit_text(
                    t("delivery.redeem_price") + "\n\n" + t("delivery.terms"),
                    reply_markup=delivery_keyboard(uid),
                )
            except TelegramBadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    await cq.answer("请在私聊发送 /redeem 打开新的兑换提示。", show_alert=True)
                    return
        elif cq.data == "pts:shop":
            await shop(cq.message, uid, queries)
        else:
            wait, _ = queries.admit(uid)
            if wait:
                with suppress(TelegramAPIError, TimeoutError):
                    await cq.bot.answer_callback_query(cq.id, text=f"请在 {wait} 秒后再查询积分。", request_timeout=4)
                return
            with suppress(TelegramAPIError, TimeoutError):
                await cq.bot.answer_callback_query(cq.id, request_timeout=4)
            async with get_sessionmaker()() as s:
                response = await points.wallet_text(s, uid, True)
            await cq.bot.send_message(uid, response, reply_markup=points_menu(), request_timeout=5)
            return
        await cq.answer()

    @router.message(GROUP, F.text.strip() == "积分排行榜", ~F.forward_origin, ~F.via_bot)
    async def ranking(m: Message, scheduler: GiveawayScheduler | None = None):
        if m.from_user is None or m.from_user.is_bot:
            return
        if scheduler is not None:
            scheduler.schedule_group_message_deletion(m.chat.id, m.message_id)
        try:
            leaders = await points_ranking.top_members(m.bot, m.chat.id)
        except points.RuleError as exc:
            await answer_notice(m, str(exc), scheduler)
            return
        except (TelegramAPIError, TimeoutError):
            await answer_notice(m, "暂时无法完整核对本群成员，请稍后再查排行榜。", scheduler)
            return
        lines = ["🏆 <b>本群积分排行榜</b>"]
        for rank, (user_id, name, units) in enumerate(leaders, 1):
            icon = ("🥇", "🥈", "🥉")[rank - 1] if rank <= 3 else f"{rank}."
            lines.append(f"{icon} {user_mention(user_id, name)} · <b>{points.fmt(units)}</b> 分")
        if not leaders:
            lines.append("本群暂无可上榜的普通成员。")
        await answer_notice(m, "\n".join(lines), scheduler)

    @router.callback_query(F.data.regexp(r"^cards:[1-9][0-9]{0,17}$"))
    async def join(cq: CallbackQuery, scheduler: GiveawayScheduler):
        if not cq.message or cq.message.chat.type not in {"group", "supergroup"}:
            await cq.answer("请在开桌群参加。", show_alert=True)
            return
        tid = int(cq.data.split(":")[1])
        try:
            joined = await cards.join_table(
                cq.message.chat.id, tid, cq.from_user.id, cq.from_user.full_name,
                message_id=cq.message.message_id,
            )
        except points.RuleError as e:
            await cq.answer(str(e), show_alert=True)
            return
        if not joined:
            await cq.answer("你已经在本桌了。")
            return
        try:
            await cq.answer("已参加本局。")
        finally:
            await cards.publish(cq.bot, tid, scheduler=scheduler)

    @router.callback_query(blackwhite.Choice.filter())
    async def select_color(cq: CallbackQuery, callback_data: blackwhite.Choice):
        if not cq.message or cq.message.chat.type not in {"group", "supergroup"} or cq.from_user.is_bot:
            await cq.answer("请在本桌原消息上选色。", show_alert=True)
            return
        try:
            notice = await blackwhite.choose(
                cq.message.chat.id, cq.message.message_id, callback_data.table_id,
                cq.from_user.id, cq.from_user.full_name, callback_data.side,
            )
        except points.RuleError as exc:
            await cq.answer(str(exc), show_alert=True)
            return
        await cq.answer(notice, show_alert=True)

    @router.message(GROUP, StateFilter(None), F.text.strip() == "签到", ~F.func(is_group_command),
                    ~F.forward_origin, ~F.via_bot, flags={"checks_group_member": True})
    async def check_in(m: Message, scheduler: GiveawayScheduler, require_group_member: bool = False):
        if not m.from_user or m.from_user.is_bot or m.sender_chat:
            return
        # Cleanup is independent of eligibility and must survive a restart.
        await scheduler.expire_group_message(m.chat.id, m.message_id)
        if require_group_member and not await member_access(m.bot, m.from_user.id):
            return
        outcome = await points.check_in(m.chat.id, m.from_user.id, m.date, include_repeat_balance=False)
        if outcome is None:
            return
        credited_now, total_units = outcome
        if credited_now:
            notice = (
                f"✅ 签到完成！本次 +{points.fmt(points.CHECKIN_REWARD_UNITS)} 分，"
                f"当前可用积分：{points.fmt(total_units)} 分。\n"
                "为避免机器人集体签到，已调整每日签到积分。"
            )
        else:
            notice = "今天已经签到过了，今日积分已领取。"
        sent = await m.answer(notice, reply_parameters=m.as_reply_parameters(allow_sending_without_reply=True))
        await scheduler.expire_group_message(m.chat.id, sent.message_id)

    @router.message(GROUP, StateFilter(None), F.text.strip().regexp(GAME_PREFIX), ~F.func(is_group_command))
    async def group_points_command(m: Message, scheduler: GiveawayScheduler):
        if not m.from_user or m.from_user.is_bot or m.sender_chat or m.forward_origin or m.via_bot:
            return
        body = m.text.strip()
        scheduler.schedule_group_message_deletion(m.chat.id, m.message_id)
        match = GAME.fullmatch(body)
        if not match:
            await answer_notice(
                m,
                f"发送「{body[:2]} 2」开桌，每人可押 1～20 整数积分。",
                scheduler,
                reply=True,
            )
            return
        try:
            tid = await cards.open_table(
                m.chat.id,
                m.message_id,
                cards.BULL_KIND if match[1] == "斗牛" else blackwhite.KIND,
                int(match[2]),
                m.from_user.id,
                m.from_user.full_name,
                message_thread_id=m.message_thread_id if m.is_topic_message else None,
            )
        except points.RuleError as e:
            await answer_notice(m, str(e), scheduler, reply=True)
            return
        await cards.publish(m.bot, tid, scheduler=scheduler)

    keyword_retry_at = 0.0

    @router.message(GROUP, StateFilter(None), F.text | F.caption, ~F.func(is_group_command),
                    ~F.forward_origin, ~F.via_bot, flags={"checks_group_member": True})
    async def speech(m: Message, scheduler: GiveawayScheduler, require_group_member: bool = False):
        nonlocal keyword_retry_at
        if not m.from_user or m.from_user.is_bot or m.sender_chat:
            return
        reply = None
        if m.chat.id == GROUP_ID and monotonic() >= keyword_retry_at:
            reply = await match_reply(m.text or m.caption)
        check = partial(member_access, m.bot, m.from_user.id) if require_group_member else None
        if reply is not None and check is not None:
            if not await check():
                return
            check = None  # The same update may also record activity.
        if m.text and any(c.isalnum() for c in KEYCAP_EMOJI.sub("", m.text)):
            await points.record_speech(m.chat.id, m.from_user.id, m.date, check_member=check)
        if reply is not None and monotonic() >= keyword_retry_at:
            try:
                sent = await m.bot(m.reply(reply, parse_mode=None), request_timeout=5)
            except TelegramRetryAfter as exc:
                keyword_retry_at = max(keyword_retry_at, monotonic() + max(1, exc.retry_after))
            except (TelegramAPIError, TimeoutError) as exc:
                log.info("关键词回复未送达，群组 %s（%s）", m.chat.id, type(exc).__name__)
            else:
                scheduler.schedule_group_message_deletion(m.chat.id, m.message_id)
                scheduler.schedule_group_message_deletion(sent.chat.id, sent.message_id)

    return router
