from __future__ import annotations

import logging
from collections import OrderedDict
from contextlib import suppress
from datetime import UTC, datetime
from html import escape, unescape
from time import monotonic

from aiogram import Bot, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from sqlalchemy import select
from sqlalchemy.orm import aliased

from bot.callbacks.factories import ClaimCb, DeliveryCb, PrizeDraftCb
from bot.db.base import get_sessionmaker
from bot.db.models import Giveaway, GiveawayStatus, PointsAccount, ShopAccount
from bot.db.prize_repo import WinnerClaim, current_winner_claims
from bot.db.repo import get_giveaway
from bot.filters.admin import IsAdmin
from bot.filters.draft_input import STOCK_CONTROL, draft_input
from bot.handlers.common import answer_notice, lang_of
from bot.i18n import t
from bot.keyboards.delivery import delivery_keyboard
from bot.prize_policy import CLAIM_WINDOW, SELF_SERVICE_MODES
from bot.services import delivery, points
from bot.services import prize as prize_service
from bot.services.scheduler import GiveawayScheduler
from bot.utils.esc import telegram_text_length
from bot.utils.ids import parse_id
from bot.utils.prize_input import (
    parse_input,
    review_controls,
    serialize_draft,
    valid_action,
)

log = logging.getLogger("bot.handlers.prize")


class AddCodesDraft(StatesGroup):
    waiting_codes = State()
    waiting_review = State()


# Suppress duplicate stock alerts during the claim window. This cache contains
# no claim or accounting state and does not grow with historical giveaways.
_MAX_STOCK_ALERTS = 4096
_warned: OrderedDict[tuple[int, str], float] = OrderedDict()


async def _warn_creator(bot: Bot, giveaway_id: int, creator_id: int, tier: str) -> None:
    key = (giveaway_id, tier)
    now = monotonic()
    while _warned and next(iter(_warned.values())) <= now:
        _warned.popitem(last=False)
    if key in _warned:
        return
    if len(_warned) >= _MAX_STOCK_ALERTS:
        _warned.popitem(last=False)
    expires = now + CLAIM_WINDOW.total_seconds()
    _warned[key] = expires
    try:
        lang = await lang_of(creator_id)
        await bot.send_message(
            creator_id,
            t("prize.stock_alert", lang, id=giveaway_id, tier=tier),
            request_timeout=5,
        )
    except (TelegramAPIError, TimeoutError):
        if _warned.get(key) == expires:
            del _warned[key]
        log.warning("could not warn creator %s about empty stock", creator_id)


async def _send_prize_text(bot: Bot, user_id: int, text: str) -> None:
    # Prize translations contain plain text with HTML-escaped values. Preserve
    # the complete prize as a file if it won't fit in one Telegram message.
    if telegram_text_length(text) > 4096:
        await bot.send_document(
            user_id, BufferedInputFile(unescape(text).encode("utf-8"), filename="prizes.txt")
        )
        return
    await bot.send_message(user_id, text, link_preview_options={"is_disabled": True})


async def _send_claim_offer(bot: Bot, gid: int, uid: int, tier_index: int | None) -> None:
    async with get_sessionmaker()() as session:
        offer = await delivery.claim_offer(session, gid, uid, tier_index)
    lines = [t("delivery.claim_title", id=gid), t("delivery.terms")]
    if offer.has_guarantee:
        lines.append(t("delivery.decline_refund", price=points.fmt(offer.guarantee_price)))
    try:
        await bot.send_message(
            uid, "\n\n".join(lines), reply_markup=delivery_keyboard(uid, gid, tier_index)
        )
    except (TelegramAPIError, TimeoutError) as exc:
        raise points.RuleError(t("delivery.prompt_failed", id=gid)) from exc


def _giveaway_id(args: str | None, *, first: bool = False) -> int | None:
    text = (args or "").strip()
    return parse_id(text.split(maxsplit=1)[0] if first and text else text)


def _winner_result(giveaway: Giveaway, awards: dict[str, WinnerClaim]) -> str:
    if not awards:
        return t("result.not_won", id=giveaway.id, title=giveaway.title)
    lines = [
        t("result.won", id=giveaway.id, title=giveaway.title, tiers="、".join(sorted(awards)))
    ]
    if giveaway.prize_mode not in SELF_SERVICE_MODES:
        lines.extend([t("result.host"), prize_service.claim_window_notice(giveaway.prize_mode)])
        return "\n".join(lines)

    now = datetime.now(UTC)
    open_deadlines = [
        award.deadline for award in awards.values()
        if not award.claimed and award.drawn_at <= now < award.deadline
    ]
    if open_deadlines:
        lines.append(t("result.claim", id=giveaway.id))
        lines.append(prize_service.claim_deadline_notice(min(open_deadlines)))
    expired = sorted(
        tier for tier, award in awards.items() if not award.claimed and award.deadline <= now
    )
    if expired:
        lines.append(t("result.expired", tiers="、".join(expired)))
    claimed = sorted(tier for tier, award in awards.items() if award.claimed)
    if claimed:
        lines.append(t("result.already", tiers="、".join(claimed)))
    return "\n".join(lines)


def build_prize_router() -> Router:
    """Private results, the claim button, /claim and /myprizes."""
    router = Router(name="prize")

    @router.callback_query(ClaimCb.filter())
    async def on_claim_button(cq: CallbackQuery, callback_data: ClaimCb, bot: Bot) -> None:
        uid = cq.from_user.id
        try:
            await _send_claim_offer(bot, callback_data.giveaway_id, uid, callback_data.tier_index)
        except points.RuleError as exc:
            await cq.answer(str(exc), show_alert=True)
            return
        await cq.answer()

    @router.callback_query(DeliveryCb.filter())
    async def on_delivery_choice(cq: CallbackQuery, callback_data: DeliveryCb, bot: Bot) -> None:
        uid = cq.from_user.id
        message = cq.message
        if (
            not isinstance(message, Message) or message.chat.type != ChatType.PRIVATE
            or message.chat.id != uid or callback_data.owner != uid
        ):
            await cq.answer(t("delivery.private"), show_alert=True)
            return
        # Telegram supplies the message and its keyboard. Only a choice actually
        # offered by this bot on this disclosure can authorize a delivery.
        if (
            not message.from_user or message.from_user.id != bot.id
            or t("delivery.terms") not in (message.text or "")
            or not message.reply_markup
            or not any(
                b.callback_data == callback_data.pack()
                for row in message.reply_markup.inline_keyboard for b in row
            )
        ):
            await cq.answer(t("delivery.stale"), show_alert=True)
            return
        gid = callback_data.giveaway_id
        try:
            result = await delivery.decide(
                uid, message.message_id, accepted=callback_data.accepted,
                gid=gid, tier_index=callback_data.tier_index,
            )
        except points.RuleError as exc:
            await cq.answer(str(exc), show_alert=True)
            return

        if result.missing_stock:
            creator_id, tier = result.missing_stock
            await _warn_creator(bot, gid, creator_id, tier)
        try:
            await _send_prize_text(bot, uid, result.text)
        except (TelegramAPIError, TimeoutError):
            key = "prize.dm_failed" if callback_data.accepted and not result.retry_after_restock else None
            await cq.answer(t(key) if key else result.text.strip(), show_alert=True)
            return
        await cq.answer()
        if not result.retry_after_restock:
            with suppress(TelegramAPIError, TimeoutError):
                await bot.edit_message_reply_markup(chat_id=uid, message_id=message.message_id)

    @router.message(Command("result"))
    async def on_result(
        message: Message, command: CommandObject, scheduler: GiveawayScheduler
    ) -> None:
        uid = message.from_user.id
        if message.chat.type != ChatType.PRIVATE or message.chat.id != uid:
            await answer_notice(message, t("common.in_private_only"), scheduler)
            return
        gid = _giveaway_id(command.args)
        if gid is None:
            await message.answer(t("result.usage"))
            return
        async with get_sessionmaker()() as session:
            giveaway = await get_giveaway(session, gid)
            if giveaway is None:
                response = t("prize.unknown")
            elif giveaway.status == GiveawayStatus.canceled:
                response = t("giveaway.canceled", id=gid)
            elif giveaway.status != GiveawayStatus.finished or giveaway.publishing or not giveaway.draw_time_reached(datetime.now(UTC)):
                response = t("result.pending", id=gid, title=giveaway.title)
            else:
                awards = await current_winner_claims(session, gid, uid)
                item = await points.reservation(session, gid, uid)
                now = datetime.now(UTC)
                visible_awards = {tier: award for tier, award in awards.items() if award.drawn_at <= now}
                if points.earned_guarantee(giveaway, item) and item.deadline - CLAIM_WINDOW <= now and (
                    not item.claimed_at or item.claimed_at <= now and giveaway.draw_time_reached(item.claimed_at)
                    and item.deadline - CLAIM_WINDOW <= item.claimed_at < item.deadline
                ):
                    price, count = points.guarantee_terms(item)
                    if item.claimed_at:
                        info = "🎁 保底账户已领取，可用 /myprizes 查看。"
                    elif item.deadline <= now:
                        info = f"保底领取期限已过，系统将退回 {points.fmt(price)} 积分。"
                    else:
                        info = (f"🎁 已获得 {count} 个保底账户。私聊发送 /claim {gid} 领取。\n"
                                + prize_service.claim_deadline_notice(item.deadline))
                    response = (_winner_result(giveaway, visible_awards) + "\n" if visible_awards else "") + info
                elif not visible_awards and (awards or item and item.deadline and item.deadline - CLAIM_WINDOW > now):
                    response = t("result.pending", id=gid, title=giveaway.title)
                else:
                    response = _winner_result(giveaway, visible_awards)
        await message.answer(response)

    @router.message(Command("claim"))
    async def on_claim_command(
        message: Message, command: CommandObject, bot: Bot, scheduler: GiveawayScheduler
    ) -> None:
        uid = message.from_user.id
        lang = await lang_of(uid)
        gid = _giveaway_id(command.args, first=True)
        if gid is None:
            await answer_notice(message, t("prize.claim_usage", lang), scheduler)
            return

        try:
            await _send_claim_offer(bot, gid, uid, None)
        except points.RuleError as exc:
            await answer_notice(message, str(exc), scheduler)

    @router.message(Command("myprizes"))
    async def on_myprizes(message: Message, bot: Bot, scheduler: GiveawayScheduler) -> None:
        uid = message.from_user.id
        lang = await lang_of(uid)
        if message.chat.type != ChatType.PRIVATE or message.chat.id != uid:
            await answer_notice(message, t("prize.private_history", lang), scheduler)
            return
        rows = await prize_service.claimed_by(uid)
        async with get_sessionmaker()() as session:
            partner = aliased(PointsAccount)
            held = await session.execute(
                select(PointsAccount, partner.code, Giveaway)
                .join_from(PointsAccount, Giveaway)
                .outerjoin(partner, (partner.id == PointsAccount.partner_id)
                           & (partner.giveaway_id == PointsAccount.giveaway_id)
                           & (partner.claimed_at == PointsAccount.claimed_at) & partner.user_id.is_(None))
                .where(
                    Giveaway.status == GiveawayStatus.finished,
                    Giveaway.publishing.is_(False),
                    Giveaway.prize_mode == "unique",
                    PointsAccount.user_id == uid,
                    PointsAccount.claimed_at <= datetime.now(UTC),
                    Giveaway.draw_time_reached(PointsAccount.claimed_at),
                    PointsAccount.deadline.is_not(None),
                )
                .order_by(PointsAccount.claimed_at.desc())
            )
            guarantees = [
                (item.giveaway_id, code) for item, second_code, giveaway in held
                if points.earned_guarantee(giveaway, item) and item.deadline - CLAIM_WINDOW <= item.claimed_at < item.deadline
                for code in (item.code, second_code) if code is not None
            ]
            shop_items = list(
                await session.scalars(
                    select(ShopAccount)
                    .where(
                        ShopAccount.user_id == uid,
                        ShopAccount.claimed_at.is_not(None),
                    )
                    .order_by(ShopAccount.claimed_at.desc())
                )
            )
        if not rows and not guarantees and not shop_items:
            await message.answer(t("prize.myprizes_empty", lang))
            return
        lines = [t("prize.myprizes_header", lang, count=len(rows) + len(guarantees) + len(shop_items))]
        for item in shop_items:
            lines.append(f"积分兑换\n{escape(item.code)}")
        for gid, code in guarantees:
            lines.append(f"抽奖 #{gid} 保底\n{escape(code)}")
        for row in rows:
            lines.append(
                t(
                    "prize.myprizes_row",
                    lang,
                    id=row.giveaway_id,
                    title=row.giveaway_title,
                    tier=row.tier_name,
                    code=row.code,
                )
            )
        await _send_prize_text(bot, uid, "\n\n".join(lines))

    return router


async def _show_stock_review(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    pending = list(data.get("stock_pending", []))
    count = await prize_service.new_stock_count(data["gid"], data["stock_mode"], pending)
    owner = data.get("prize_draft_owner", message.from_user.id)
    controls = await review_controls(state, owner, "stock")
    await state.set_state(AddCodesDraft.waiting_review)
    text = t(
        "prize.stock_review",
        id=data["gid"],
        tier=data["tier"],
        count=count,
        kind="份共享文本" if data.get("stock_mode") == "shared" else "条独立码",
    )
    if count < len(pending):
        text += "\n\n" + t("prize.stock_duplicates", count=len(pending) - count)
    await message.answer(text, reply_markup=controls)


async def _reset_stock_draft(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    await state.update_data(stock_pending=[], prize_review_token=None)
    await state.set_state(AddCodesDraft.waiting_codes)
    await message.answer(t("prize.stock_reset", tier=data["tier"]))


async def _accept_stock(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    gid, tier = int(data["gid"]), data["tier"]
    pending = list(data.get("stock_pending", []))
    async with get_sessionmaker()() as session:
        gw = await get_giveaway(session, gid)
    if gw is None or gw.prize_mode == "none":
        await state.clear()
        await message.answer(t("prize.unknown" if gw is None else "prize.none_mode"))
        return
    try:
        added = await prize_service.add_codes(
            gid,
            tier,
            pending,
            max_claims=prize_service.max_claims_for(gw.prize_mode),
        )
    except prize_service.StockUnavailable:
        await state.clear()
        await message.answer(t("prize.stock_unavailable"))
        return
    await state.clear()
    text = t("prize.addcodes_ok", id=gid, tier=tier, count=added)
    if added < len(pending):
        text += "\n\n" + t("prize.stock_duplicates", count=len(pending) - added)
    await message.answer(text)


def build_prize_admin_router() -> Router:
    """Admin stock routes: /addcodes, /prizestatus and /reclaim."""
    router = Router(name="prize_admin")
    router.message.filter(IsAdmin())

    @router.message(Command("prizestatus"))
    async def on_prizestatus(
        message: Message, command: CommandObject, scheduler: GiveawayScheduler
    ) -> None:
        lang = await lang_of(message.from_user.id)
        gid = _giveaway_id(command.args, first=True)
        if gid is None:
            await answer_notice(message, t("prize.status_usage", lang), scheduler)
            return

        stock = await prize_service.stock(gid)
        if not stock:
            await answer_notice(message, t("prize.stock_empty", lang, id=gid), scheduler)
            return
        lines = [t("prize.stock_header", lang, id=gid)]
        for tier in stock.values():
            lines.append(
                t(
                    "prize.stock_row",
                    lang,
                    tier=tier.tier_name,
                    total=tier.total,
                    claimed=tier.claimed,
                    remaining=tier.remaining,
                )
            )
        recoverable = sum(tier.recoverable for tier in stock.values())
        withdrawn = sum(tier.withdrawn for tier in stock.values())
        if recoverable or withdrawn:
            lines.extend([
                "",
                t("prize.recovery_stock", lang, recoverable=recoverable, withdrawn=withdrawn),
                t("prize.reclaim_hint", lang, id=gid),
            ])
        await answer_notice(message, "\n".join(lines), scheduler)

    @router.message(Command("reclaim"))
    async def on_reclaim(
        message: Message, command: CommandObject, bot: Bot, scheduler: GiveawayScheduler
    ) -> None:
        uid = message.from_user.id
        if message.chat.type != ChatType.PRIVATE or message.chat.id != uid:
            await answer_notice(message, t("common.in_private_only"), scheduler)
            return
        gid = _giveaway_id(command.args)
        if gid is None:
            await message.answer(t("prize.reclaim_usage"))
            return
        codes = await prize_service.withdraw_recovered_codes(gid, uid)
        if codes is None:
            await message.answer(t("prize.reclaim_unavailable"))
            return
        if not codes:
            await message.answer(t("prize.reclaim_empty", id=gid))
            return
        document = BufferedInputFile(
            ("\n".join(codes) + "\n").encode("utf-8"), filename=f"giveaway-{gid}-recovered.txt"
        )
        try:
            await bot.send_document(
                uid, document, caption=t("prize.reclaim_caption", id=gid, count=len(codes))
            )
        except (TelegramAPIError, TimeoutError):
            await message.answer(t("prize.reclaim_retry", id=gid))

    @router.message(Command("addcodes"))
    @serialize_draft
    async def on_addcodes(
        message: Message,
        command: CommandObject,
        state: FSMContext,
        scheduler: GiveawayScheduler,
    ) -> None:
        lang = await lang_of(message.from_user.id)
        if message.chat.type != ChatType.PRIVATE:
            await answer_notice(message, t("prize.private_admin", lang), scheduler)
            return
        parts = (command.args or "").split(None, 1)
        if len(parts) < 2:
            await message.answer(t("prize.addcodes_usage", lang))
            return
        gid = parse_id(parts[0])
        if gid is None:
            await message.answer(t("prize.addcodes_usage", lang))
            return
        tier_name = parts[1].strip()

        sm = get_sessionmaker()
        async with sm() as session:
            gw = await get_giveaway(session, gid)
        if gw is None:
            await message.answer(t("prize.unknown", lang))
            return
        if gw.prize_mode == "none":
            await message.answer(t("prize.none_mode", lang))
            return
        known = [str(tier.get("name")) for tier in (gw.prize_tiers or [])]
        if tier_name not in known:
            await message.answer(
                t(
                    "prize.addcodes_unknown_tier",
                    lang,
                    id=gid,
                    tier=tier_name,
                    tiers=", ".join(known) or "-",
                )
            )
            return

        await state.set_state(AddCodesDraft.waiting_codes)
        await state.update_data(
            gid=gid,
            tier=tier_name,
            stock_mode=gw.prize_mode,
            stock_pending=[],
            prize_draft_owner=message.from_user.id,
            prize_review_token=None,
        )
        await message.answer(t("prize.addcodes_prompt", lang, tier=tier_name))

    @router.message(Command("cancel", magic=~F.args), StateFilter(AddCodesDraft))
    @serialize_draft
    async def on_cancel_codes(
        message: Message, state: FSMContext, scheduler: GiveawayScheduler
    ) -> None:
        await state.clear()
        await answer_notice(
            message, t("common.cancel", await lang_of(message.from_user.id)), scheduler
        )

    @router.message(StateFilter(AddCodesDraft.waiting_codes, AddCodesDraft.waiting_review), STOCK_CONTROL)
    @router.message(StateFilter(AddCodesDraft.waiting_codes, AddCodesDraft.waiting_review), draft_input)
    @serialize_draft
    async def step_codes(message: Message, state: FSMContext, command: CommandObject | None = None) -> None:
        current = await state.get_state()
        if current not in {AddCodesDraft.waiting_codes.state, AddCodesDraft.waiting_review.state}:
            return
        raw = (message.text or "").strip()
        if command and command.command == "reset":
            await _reset_stock_draft(message, state)
            return
        if raw == "-":
            await state.clear()
            await message.answer(t("common.cancel"))
            return
        if command and current == AddCodesDraft.waiting_review.state:
            await _accept_stock(message, state)
            return
        if command or not raw:
            await message.answer(t("prize.addcodes_empty"))
            return
        data = await state.get_data()
        codes = parse_input(raw, data["stock_mode"], data.get("stock_pending", []))
        await state.update_data(stock_pending=codes, prize_draft_owner=message.from_user.id)
        await _show_stock_review(message, state)

    @router.callback_query(PrizeDraftCb.filter(F.scope == "stock"))
    @serialize_draft
    async def on_stock_action(
        cq: CallbackQuery, callback_data: PrizeDraftCb, state: FSMContext
    ) -> None:
        if not await IsAdmin()(cq):
            await cq.answer(t("common.not_admin"), show_alert=True)
            return
        current = await state.get_state()
        if (
            not await valid_action(state, cq.from_user.id, callback_data)
            or current
            not in {AddCodesDraft.waiting_codes.state, AddCodesDraft.waiting_review.state}
            or cq.message is None
        ):
            await cq.answer(t("prize.draft_stale"), show_alert=True)
            return
        if callback_data.action == "accept" and current != AddCodesDraft.waiting_review.state:
            await cq.answer(t("prize.draft_stale"), show_alert=True)
            return
        if callback_data.action == "reset":
            await _reset_stock_draft(cq.message, state)
        else:
            await _accept_stock(cq.message, state)
        await cq.answer()

    return router
