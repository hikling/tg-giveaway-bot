from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import GetChatMember
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from bot.callbacks.factories import ClaimCb
from bot.db.base import get_sessionmaker
from bot.db.models import (
    Blacklist,
    Giveaway,
    GiveawayAnnouncement,
    GiveawayStatus,
    PointsAccount,
    User,
    WinnerLog,
)
from bot.db.repo import (
    GiveawayView,
    TierShortfall,
    begin_winner_notification,
    get_giveaway_view,
    giveaway_post_locations,
    list_winners,
    mark_winner_notified,
    pending_notifications,
    unattempted_notification_giveaways,
)
from bot.i18n import t
from bot.prize_policy import CLAIM_WINDOW, SELF_SERVICE_MODES
from bot.service_scope import MemberLookupTimeout, OutsideServiceChat
from bot.services.giveaway_pins import record_channel_post
from bot.services.points import guarantee_terms, write
from bot.services.prize import claim_deadline_notice, claim_window_notice
from bot.settings import get_settings
from bot.utils.esc import user_mention

log = logging.getLogger("bot.services.notifier")

_winner_delivery_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
_DM_WORKERS = 4


def winner_delivery_lock(giveaway_id: int) -> asyncio.Lock:
    """Order draws, rerolls and retries for one giveaway in the bot process."""
    return _winner_delivery_locks.setdefault(giveaway_id, asyncio.Lock())


async def _send_with_retry(bot: Bot, chat_id: int, text: str, **kwargs):
    try:
        return await bot.send_message(chat_id, text, **kwargs)
    except TelegramRetryAfter as exc:
        if exc.retry_after > 0:
            raise
        return await bot.send_message(chat_id, text, **kwargs)


def _build_announcement(
    giveaway: GiveawayView,
    winner_count: int,
    *,
    shortfalls: Sequence[TierShortfall],
    reason: str,
    reveal_round: int | None,
    pool_digest: str | None,
    lang: str,
) -> str:
    header = "giveaway.finished_header" if reason == "draw" else "giveaway.reroll_header"
    lines = [
        t(header, lang, id=giveaway.id),
        t("giveaway.result_title", lang, title=giveaway.title),
        "",
        t("giveaway.result_count", lang, count=winner_count),
    ]
    missing = sum(short.missing for short in shortfalls)
    if missing:
        lines.append(t("giveaway.result_shortfall", lang, missing=missing))
    lines.extend([
        "",
        t("giveaway.result_check", lang, id=giveaway.id),
        claim_window_notice(giveaway.prize_mode, lang),
    ])
    if giveaway.prize_mode == "unique":
        lines.append("🎁 保底报名者也请在开奖后 48 小时内私聊领取。")
    if giveaway.draw_commit:
        proof = t(
            "giveaway.reveal_line",
            lang,
            seed=giveaway.draw_seed or "-",
            commit=giveaway.draw_commit,
            digest=pool_digest or "-",
            round=reveal_round or 1,
        ).strip()
        lines.extend(["", f"<blockquote expandable>{proof}</blockquote>"])
    return "\n".join(lines)


async def queue_announcement(
    session: AsyncSession,
    giveaway: GiveawayView,
    winner_count: int,
    *,
    shortfalls: Sequence[TierShortfall],
    pool_digest: str,
    reason: str = "draw",
    reveal_round: int | None = None,
) -> None:
    locations = await giveaway_post_locations(
        session, giveaway.id, giveaway.chat_id, giveaway.message_id
    )
    if not locations:
        return
    body = _build_announcement(
        giveaway, winner_count, shortfalls=shortfalls, reason=reason,
        reveal_round=reveal_round, pool_digest=pool_digest, lang=get_settings().default_lang,
    )
    session.add_all(
        GiveawayAnnouncement(giveaway_id=giveaway.id, chat_id=chat_id, reply_to_message_id=mid, body=body)
        for chat_id, mid in locations
    )


def _due_announcements():
    earlier = aliased(GiveawayAnnouncement)
    now = datetime.now(UTC)
    return select(GiveawayAnnouncement).join(Giveaway).where(
        Giveaway.status == GiveawayStatus.finished, Giveaway.publishing.is_(False),
        Giveaway.draw_time_reached(now), GiveawayAnnouncement.retry_at <= now,
        ~select(earlier.id).where(
            earlier.giveaway_id == GiveawayAnnouncement.giveaway_id,
            earlier.chat_id == GiveawayAnnouncement.chat_id,
            earlier.id < GiveawayAnnouncement.id,
        ).exists(),
    )


async def _publish_announcements(bot: Bot, gid: int) -> None:
    async with get_sessionmaker()() as session:
        rows = (await session.scalars(_due_announcements().where(
            GiveawayAnnouncement.giveaway_id == gid,
        ).order_by(GiveawayAnnouncement.id))).all()

    for row in rows:
        try:
            try:
                sent = await bot.send_message(
                    row.chat_id, row.body, reply_to_message_id=row.reply_to_message_id,
                    allow_sending_without_reply=True,
                )
            except TelegramBadRequest as exc:
                reason = exc.message.lower()
                if row.reply_to_message_id and (
                    ("repl" in reason and "not found" in reason)
                    or "thread not found" in reason
                    or "message_thread_not_found" in reason
                ):
                    sent = await bot.send_message(row.chat_id, row.body)
                else:
                    raise
        except OutsideServiceChat:
            async with get_sessionmaker().begin() as session:
                await session.execute(delete(GiveawayAnnouncement).where(GiveawayAnnouncement.id == row.id))
            continue
        except (TelegramAPIError, TimeoutError, OSError) as exc:
            delay = max(60, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 60
            async with get_sessionmaker().begin() as session:
                await session.execute(update(GiveawayAnnouncement).where(
                    GiveawayAnnouncement.id == row.id,
                ).values(retry_at=datetime.now(UTC) + timedelta(seconds=delay)))
            log.warning("抽奖 %s 公告待重试，位置 %s（%s）", gid, row.chat_id, type(exc).__name__)
            continue
        async with get_sessionmaker().begin() as session:
            await session.execute(delete(GiveawayAnnouncement).where(GiveawayAnnouncement.id == row.id))
        if sent and getattr(sent.chat, "type", None) == "channel":
            await record_channel_post(bot, gid, row.chat_id, sent.message_id)


async def _refresh_finished_post(bot: Bot, gid: int) -> None:
    from bot.services.publication import refresh_giveaway_post_count

    try:
        await refresh_giveaway_post_count(bot, gid, status=GiveawayStatus.finished)
    except Exception:
        log.exception("抽奖 %s 原帖更新失败", gid)


async def retry_announcements(bot: Bot) -> None:
    async with get_sessionmaker()() as session:
        gid = GiveawayAnnouncement.giveaway_id
        due = _due_announcements().with_only_columns(gid).group_by(gid)
        ids = list(await session.scalars(due.order_by(func.min(GiveawayAnnouncement.retry_at)).limit(32)))
        busy = [gid for gid, lock in list(_winner_delivery_locks.items()) if lock.locked()]
        pending = await unattempted_notification_giveaways(session, limit=32, exclude=busy)
    for gid in pending:
        lock = winner_delivery_lock(gid)
        if not lock.locked():
            async with lock:
                try:
                    await _retry_pending(bot, gid, only_unattempted=True, one_page=True)
                except Exception:
                    log.exception("恢复抽奖 %s 中奖私信失败", gid)
    for gid in ids:
        lock = winner_delivery_lock(gid)
        if lock.locked():
            continue
        async with lock:
            try:
                await _publish_announcements(bot, gid)
                await _refresh_finished_post(bot, gid)
            except Exception:
                log.exception("恢复抽奖 %s 公告失败", gid)


def _claim_keyboard(giveaway: GiveawayView, tier: str, lang: str) -> InlineKeyboardMarkup | None:
    """The "claim my prize" button, or None when the host delivers by hand.

    The tier travels as its position in ``prize_tiers``; a tier that no longer
    exists (rerolled away, edited post) yields no button rather than a dead
    one that would do nothing when pressed.
    """
    if giveaway.prize_mode not in SELF_SERVICE_MODES:
        return None
    tiers = list(giveaway.prize_tiers or ())
    index = next((i for i, item in enumerate(tiers) if str(item.get("name")) == tier), None)
    if index is None:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("button.claim", lang),
                    callback_data=ClaimCb(giveaway_id=giveaway.id, tier_index=index).pack(),
                )
            ]
        ]
    )


async def _notify_winner(
    bot: Bot, giveaway: GiveawayView, winner: WinnerLog, lang: str, creator_username: str | None,
    *, only_unattempted: bool = False,
) -> bool:
    deadline = winner.drawn_at + CLAIM_WINDOW
    self_service = giveaway.prize_mode in SELF_SERVICE_MODES
    if self_service and deadline <= datetime.now(UTC):
        return False

    creator = (
        f"@{creator_username}"
        if creator_username
        else user_mention(giveaway.creator_id, t("winner_dm.host", lang, id=giveaway.creator_id))
    )
    key = "winner_dm.body_claim" if self_service else "winner_dm.body"
    body = t(
        key, lang, title=giveaway.title, tier=winner.tier_name, creator=creator, id=giveaway.id
    ).strip()
    lines = [body, "", claim_window_notice(giveaway.prize_mode, lang)]
    if self_service:
        lines.append(claim_deadline_notice(deadline, lang))

    async with get_sessionmaker()() as session:
        if not await begin_winner_notification(session, winner.id, only_unattempted=only_unattempted):
            return False
        await session.commit()
    error = None
    try:
        await _send_with_retry(
            bot,
            winner.user_id,
            "\n".join(lines),
            reply_markup=_claim_keyboard(giveaway, winner.tier_name, lang),
            request_timeout=8,
        )
    except Exception as exc:
        # A rejected send or failed outbound membership check cannot have
        # delivered the DM. Other network errors can have an unknown outcome.
        lookup_failed = isinstance(exc, (TelegramNetworkError, TelegramServerError)) and isinstance(
            exc.method, GetChatMember
        )
        if isinstance(exc, (TelegramRetryAfter, MemberLookupTimeout)) or lookup_failed:
            delay = max(1, exc.retry_after) if isinstance(exc, TelegramRetryAfter) else 60
            async with get_sessionmaker().begin() as session:
                await session.execute(update(WinnerLog).where(WinnerLog.id == winner.id).values(
                    notified_at=None, notify_error=None,
                    notify_retry_at=datetime.now(UTC) + timedelta(seconds=delay),
                ))
            return False
        error = f"{type(exc).__name__}: {exc}"
        log.warning("winner DM failed for %d: %s", winner.user_id, error)
    async with get_sessionmaker()() as session:
        await mark_winner_notified(session, winner.id, ok=error is None, error=error)
        await session.commit()
    return error is None


async def _notify_rows(bot, giveaway, rows, creator_username, *, only_unattempted: bool) -> int:
    """Bound concurrent Telegram sends; keep unscheduled rows untouched on shutdown."""
    pending = iter(rows)
    lang = get_settings().default_lang

    async def worker():
        sent = 0
        for row in pending:
            sent += await _notify_winner(
                bot, giveaway, row, lang, creator_username, only_unattempted=only_unattempted,
            )
        return sent

    async with asyncio.TaskGroup() as group:
        workers = [group.create_task(worker()) for _ in range(min(len(rows), _DM_WORKERS))]
    return sum(task.result() for task in workers)


async def publish_winners(
    bot: Bot,
    giveaway: GiveawayView,
    winners: Sequence[tuple[int, str]],
) -> None:
    """Announce and notify a committed draw while holding its delivery lock.

    ``giveaway`` is a frozen :class:`GiveawayView`, not a live ORM row —
    the caller has already left its session, and relying on
    ``expire_on_commit=False`` to keep a detached instance readable was an
    invisible contract that breaks the moment someone aligns the
    sessionmaker with the SQLAlchemy default.

    Every DM outcome is now persisted (``notified_ok`` / ``notify_error`` /
    ``notified_at``) via ``mark_winner_notified``; previously the result was
    logged and forgotten, so a failed delivery left no trace and no way to
    retry selectively.
    """
    if giveaway.status != GiveawayStatus.finished:
        return
    drawn = set(winners)
    async with get_sessionmaker()() as session:
        creator = await session.get(User, giveaway.creator_id)
        creator_username = creator.username if creator else None
        current = await list_winners(session, giveaway.id) if drawn else ()
        rows = [
            row for row in current if (row.user_id, row.tier_name) in drawn
        ]

    from bot.services.publication import cancel_post_count_sync

    cancel_post_count_sync(giveaway.id)
    await _notify_rows(bot, giveaway, rows, creator_username, only_unattempted=True)
    try:
        await _publish_announcements(bot, giveaway.id)
    except Exception:
        log.exception("抽奖 %s 公告发布失败，未完成的位置将重试", giveaway.id)

    # Telegram may throttle edits of the old registration post. Deliver the
    # official result and the winner DMs before waiting to update that post.
    await _refresh_finished_post(bot, giveaway.id)


async def retry_pending(bot: Bot, giveaway_id: int, *, only_unattempted: bool = False) -> int:
    """Re-send DMs for winners whose delivery was never confirmed.

    Includes both unattempted and failed current winners. Returns the
    number of messages actually sent; superseded winners are never retried.
    """
    async with winner_delivery_lock(giveaway_id):
        return await _retry_pending(bot, giveaway_id, only_unattempted=only_unattempted)


async def _retry_pending(bot: Bot, giveaway_id: int, *, only_unattempted: bool, one_page: bool = False) -> int:
    async with get_sessionmaker()() as session:
        giveaway = await get_giveaway_view(session, giveaway_id)
        if giveaway is None or giveaway.status != GiveawayStatus.finished:
            return 0
        creator = await session.get(User, giveaway.creator_id)
        creator_username = creator.username if creator else None

    sent = 0
    after_id = 0
    while True:
        async with get_sessionmaker()() as session:
            rows = await pending_notifications(
                session, giveaway_id, only_unattempted=only_unattempted, after_id=after_id, limit=64,
            )
        sent += await _notify_rows(bot, giveaway, rows, creator_username, only_unattempted=only_unattempted)
        if one_page or len(rows) < 64:
            return sent
        after_id = rows[-1].id


async def notify_guarantees(bot: Bot):
    # Lease a small batch. A restart resumes pending DMs; failed sends never
    # affect entitlements. /result and /claim work as soon as the draw commits.
    now = datetime.now(UTC)
    eligible = select(PointsAccount).join(Giveaway).where(
        Giveaway.status == GiveawayStatus.finished, Giveaway.publishing.is_(False),
        Giveaway.draw_time_reached(now),
        PointsAccount.user_id.not_in(select(Blacklist.user_id)),
        PointsAccount.claimed_at.is_(None),
    )
    due = (
        eligible.where(PointsAccount.notify_after <= now, PointsAccount.deadline > now,
                       PointsAccount.deadline <= now + CLAIM_WINDOW)
        .order_by(PointsAccount.notify_after, PointsAccount.id)
        .limit(20)
    )
    async with get_sessionmaker()() as session:
        if not await session.scalar(due):
            return
    async with write() as session:
        items = []
        for item, giveaway in await session.execute(due.add_columns(Giveaway)):
            if giveaway.draw_time_reached(item.deadline - CLAIM_WINDOW):
                item.notify_after = now + timedelta(minutes=15)
                items.append(item)
            else:
                # A legacy entitlement created before a timed draw cannot be collected.
                item.notify_after = None
    for item in items:
        gid, uid = item.giveaway_id, item.user_id
        # A preceding send may have waited for Telegram's rate limit.
        async with get_sessionmaker()() as session:
            current = await session.scalar(eligible.with_only_columns(PointsAccount.id).where(
                PointsAccount.id == item.id, PointsAccount.receipt == item.receipt,
                PointsAccount.deadline == item.deadline, PointsAccount.deadline > datetime.now(UTC),
            ))
        if current is None:
            continue
        try:
            await bot.send_message(uid,
                f"🎁 抽奖 #{gid} 已开奖，你的 {guarantee_terms(item)[1]} 个保底账户可以领取了。\n"
                + claim_deadline_notice(item.deadline) + f"\n也可以发送 /claim {gid} 一次领取本场奖品。",
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text="🎁 领取本场奖品", callback_data=ClaimCb(giveaway_id=gid, tier_index=-1).pack()
                )]]))
        except TelegramRetryAfter as exc:
            async with write() as session:
                await session.execute(update(PointsAccount).where(
                    PointsAccount.id == item.id, PointsAccount.receipt == item.receipt,
                    PointsAccount.notify_after.is_not(None), PointsAccount.claimed_at.is_(None),
                ).values(notify_after=datetime.now(UTC) + timedelta(seconds=max(1, exc.retry_after))))
            continue
        except (TelegramAPIError, TimeoutError):
            log.info("保底通知待重试，抽奖 %s 用户 %s", gid, uid)
            continue
        async with write() as session:
            row = await session.get(PointsAccount, item.id)
            if row and row.receipt == item.receipt:
                row.notify_after = None
