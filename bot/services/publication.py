"""向选定位置发布同一场抽奖，并置顶机器人在群内发出的原帖。"""

from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from sqlalchemy import delete, func, select, update

from bot.db.base import get_sessionmaker
from bot.db.models import Giveaway, GiveawayFinalPost, GiveawayPost, GiveawayStatus
from bot.db.repo import (
    claim_giveaway,
    count_participants,
    giveaway_post_locations,
    queue_final_posts,
)
from bot.keyboards.participate import participate_keyboard
from bot.prize_policy import CLAIM_WINDOW_HOURS
from bot.service_scope import OutsideServiceChat
from bot.services.channels import linked_requirement
from bot.services.giveaway_pins import (
    pending_unpin_groups,
    record_channel_post,
    retry_discussion_unpins,
)
from bot.settings import get_settings
from bot.utils.render import render
from bot.utils.timeparse import format_draw_condition

log = logging.getLogger(__name__)
# 项目按单实例部署；串行发布/补发避免重复发送同一处待发消息。
_publish_locks: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_post_edit_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = weakref.WeakValueDictionary()
# 记录已展示的报名人数和抽奖状态，避免重复编辑帖子。
_last_displayed_states: OrderedDict[tuple[str, int, int, int], tuple[int, GiveawayStatus]] = OrderedDict()
_SYNC_MIN_INTERVAL = 2.0
_SYNC_CACHE_SIZE = 4096
_MAX_SYNC_TASKS = 16
_SCAN_PAGE_SIZE = 64
_last_sync_at: OrderedDict[int, float] = OrderedDict()
_pending_sync_tasks: dict[int, asyncio.Task[None]] = {}
_sync_dirty: set[int] = set()
_bulk_sync_task: asyncio.Task[None] | None = None
_bulk_sync_dirty = False


def _remember_recent(cache: OrderedDict, key, value) -> None:
    cache[key] = value
    cache.move_to_end(key)
    if len(cache) > _SYNC_CACHE_SIZE:
        cache.popitem(last=False)


@dataclass(frozen=True)
class PublicationResult:
    giveaway_id: int
    sent: int
    failed: tuple[str, ...]
    canceled: bool = False
    pin_pending: tuple[str, ...] = ()
    discussion_pending: tuple[str, ...] = ()


def _expired(gw: Giveaway) -> bool:
    return gw.draw_mode != "count" and gw.end_at <= datetime.now(UTC)


def render_running_post(gw: Giveaway, count: int) -> str:
    return render(
        "giveaway_running",
        "zh",
        id=gw.id,
        title=gw.title,
        description=gw.description,
        prizes=gw.prize_tiers,
        prize_mode=gw.prize_mode,
        claim_hours=CLAIM_WINDOW_HOURS,
        finished=gw.status == GiveawayStatus.finished,
        canceled=gw.status == GiveawayStatus.canceled,
        channels=[linked_requirement(x) for x in gw.required_channels or ()],
        groups=[linked_requirement(x) for x in gw.required_groups or ()],
        ends_at=format_draw_condition(
            gw.end_at, gw.draw_mode, gw.target_participants, get_settings().tz
        ),
        count=count,
        commit=gw.draw_commit,
    )


async def post_locations(
    gid: int, legacy_chat: int | None = None, legacy_message: int | None = None
) -> list[tuple[int, int]]:
    async with get_sessionmaker()() as session:
        return await giveaway_post_locations(session, gid, legacy_chat, legacy_message)


async def _pin_group_posts(bot: Bot, gid: int) -> None:
    async with get_sessionmaker()() as session:
        rows = (await session.execute(
            select(GiveawayPost.chat_id, GiveawayPost.message_id)
            .join(Giveaway)
            .where(GiveawayPost.giveaway_id == gid, GiveawayPost.pin_pending.is_(True),
                   GiveawayPost.message_id.is_not(None), Giveaway.status == GiveawayStatus.running)
        )).all()
    for chat_id, mid in rows:
        try:
            await bot.pin_chat_message(chat_id=chat_id, message_id=mid, disable_notification=True)
        except (TelegramAPIError, TimeoutError) as exc:
            log.warning("抽奖 %s 在群 %s 置顶失败（%s）", gid, chat_id, type(exc).__name__)
            continue
        async with get_sessionmaker()() as session:
            row = await session.get(GiveawayPost, (gid, chat_id))
            row.pin_pending = False
            await session.commit()


async def publish_all(bot: Bot, gid: int) -> PublicationResult:
    """已成功记录的位置不会重发；全部失败则取消抽奖，部分失败可显式补发。"""
    loop = asyncio.get_running_loop()
    lock = _publish_locks.setdefault(loop, asyncio.Lock())
    async with lock:
        async with get_sessionmaker()() as session:
            gw = await claim_giveaway(session, gid, GiveawayStatus.running)
            if gw is None:
                raise ValueError("抽奖已结束、取消或不存在，不能补发抽奖帖")
            rows = (
                (
                    await session.execute(
                        select(GiveawayPost)
                        .where(GiveawayPost.giveaway_id == gid)
                        .order_by(GiveawayPost.chat_id)
                    )
                )
                .scalars()
                .all()
            )
            if not rows:
                raise ValueError("该抽奖没有需要补发的自动发布记录")
            pending = [(p.chat_id, p.label) for p in rows if p.message_id is None]
            if pending:
                gw.publishing = True
            await session.commit()
        for chat_id, _ in pending:
            async with get_sessionmaker()() as session:
                gw = await session.get(Giveaway, gid)
                if gw.status != GiveawayStatus.running or _expired(gw):
                    break
                count = await count_participants(session, gid, exclude_blacklisted=True)
                text = render_running_post(gw, count)
            try:
                sent = await bot.send_message(
                    chat_id,
                    text,
                    reply_markup=participate_keyboard(gid, "zh", guarantee=gw.prize_mode == "unique"),
                    link_preview_options={"is_disabled": True},
                )
            except (TelegramAPIError, TimeoutError) as exc:
                async with get_sessionmaker()() as session:
                    row = await session.get(GiveawayPost, (gid, chat_id))
                    row.send_error = type(exc).__name__
                    await session.commit()
                log.warning("抽奖%s发布失败，目标%s：%s", gid, chat_id, type(exc).__name__)
                continue
            async with get_sessionmaker()() as session:
                row = await session.get(GiveawayPost, (gid, chat_id))
                row.message_id = sent.message_id
                row.pin_pending = getattr(sent.chat, "type", None) in {"group", "supergroup"}
                row.send_error = None
                gw = await session.get(Giveaway, gid)
                if gw.chat_id is None:
                    # 保留旧版单目标字段，兼容旧公告与数据备份。
                    gw.chat_id, gw.message_id = chat_id, sent.message_id
                commit_key = gw.draw_commit or ""
                if gw.status != GiveawayStatus.running:
                    # The host canceled while Telegram was sending this location.
                    await queue_final_posts(session, gw)
                await session.commit()
            _remember_recent(
                _last_displayed_states, (commit_key, gid, chat_id, sent.message_id), (count, GiveawayStatus.running),
            )
            if getattr(sent.chat, "type", None) == "channel":
                await record_channel_post(bot, gid, chat_id, sent.message_id)
        await _pin_group_posts(bot, gid)
        async with get_sessionmaker()() as session:
            gw = await claim_giveaway(session, gid, GiveawayStatus.running)
            rows = (
                (await session.execute(select(GiveawayPost).where(GiveawayPost.giveaway_id == gid)))
                .scalars()
                .all()
            )
            count = sum(p.message_id is not None for p in rows)
            failed = tuple(p.label for p in rows if p.message_id is None)
            pin_pending = tuple(p.label for p in rows if p.pin_pending)
            unpins = await pending_unpin_groups(session, gid)
            if gw is None:
                status = await session.scalar(select(Giveaway.status).where(Giveaway.id == gid))
                canceled = status == GiveawayStatus.canceled
                overdue = False
            else:
                gw.publishing = False
                canceled = count == 0
                if canceled:
                    gw.status = GiveawayStatus.canceled
                overdue = _expired(gw)
                await session.commit()
        if count and canceled:
            await refresh_canceled_posts(bot, gid)
        elif count and overdue:
            from bot.services.giveaway import finalize_and_publish

            await finalize_and_publish(gid, bot)
        return PublicationResult(
            gid, count, failed, canceled=canceled, pin_pending=pin_pending,
            discussion_pending=tuple(p.label for p in rows if p.chat_id in unpins),
        )


async def publish_created(bot: Bot, giveaway: Giveaway) -> PublicationResult:
    if giveaway.status == GiveawayStatus.running and giveaway.publishing:
        return await publish_all(bot, giveaway.id)
    async with get_sessionmaker()() as session:
        posts = (
            await session.scalars(select(GiveawayPost).where(GiveawayPost.giveaway_id == giveaway.id))
        ).all()
        unpins = await pending_unpin_groups(session, giveaway.id)
    return PublicationResult(
        giveaway.id,
        sum(post.message_id is not None for post in posts),
        tuple(post.label for post in posts if post.message_id is None),
        canceled=giveaway.status == GiveawayStatus.canceled,
        pin_pending=tuple(p.label for p in posts if p.pin_pending and giveaway.status == GiveawayStatus.running),
        discussion_pending=tuple(p.label for p in posts if p.chat_id in unpins),
    )


async def retry_publication(bot: Bot, gid: int) -> PublicationResult:
    """Retry known failed discussion unpins, even after a results announcement."""
    async with get_sessionmaker()() as session:
        gw = await session.get(Giveaway, gid)
        if gw is None:
            raise ValueError("找不到这场抽奖。")
        pending = await pending_unpin_groups(session, gid)
        if gw.status != GiveawayStatus.running and not pending:
            raise ValueError("抽奖已结束或取消，没有待处理的转发置顶。")
    if pending:
        await retry_discussion_unpins(bot, gid)
    if gw.status == GiveawayStatus.running:
        return await publish_all(bot, gid)
    return await publish_created(bot, gw)


async def _edit_post_count(
    bot: Bot,
    *,
    gid: int,
    chat_id: int,
    message_id: int,
    text: str,
    markup,
    cache_key: tuple[str, int, int, int],
    state: tuple[int, GiveawayStatus],
) -> bool:
    final = state[1] != GiveawayStatus.running
    retry = None
    edited = False
    for attempt in range(2):
        try:
            await bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=markup,
                link_preview_options={"is_disabled": True},
            )
            _remember_recent(_last_displayed_states, cache_key, state)
            edited = True
            break
        except TelegramRetryAfter as exc:
            if final:
                retry = max(1, exc.retry_after)
                break
            if attempt == 0:
                await asyncio.sleep(exc.retry_after)
                continue
            log.warning("刷新抽奖%s人数失败（TelegramRetryAfter）", gid)
        except OutsideServiceChat:
            break
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                _remember_recent(_last_displayed_states, cache_key, state)
            else:
                log.warning("刷新抽奖%s人数失败：%s", gid, exc)
                reason = str(exc).lower()
                if "message to edit not found" not in reason and "message can't be edited" not in reason:
                    retry = 300
            break
        except (TelegramAPIError, TimeoutError) as exc:
            log.warning("刷新抽奖%s人数失败（%s）", gid, type(exc).__name__)
            retry = 300
            break
    if final:
        key = (GiveawayFinalPost.giveaway_id == gid, GiveawayFinalPost.chat_id == chat_id,
               GiveawayFinalPost.message_id == message_id)
        async with get_sessionmaker().begin() as session:
            if retry is None:
                await session.execute(delete(GiveawayFinalPost).where(*key))
            else:
                await session.execute(update(GiveawayFinalPost).where(*key).values(
                    retry_at=datetime.now(UTC) + timedelta(seconds=retry),
                ))
    return edited


async def refresh_canceled_posts(bot: Bot, gid: int) -> None:
    try:
        await refresh_giveaway_post_count(bot, gid, status=GiveawayStatus.canceled)
    except Exception:
        log.exception("抽奖 %s 的取消状态未能同步到原帖", gid)


async def refresh_giveaway_post_count(
    bot: Bot, gid: int, *, status: GiveawayStatus = GiveawayStatus.running,
) -> int:
    """刷新已发帖子的报名人数或结束状态。"""
    if not hasattr(bot, "edit_message_text"):
        return 0
    # A pending count edit must not overwrite the final canceled/finished card.
    async with _post_edit_locks.setdefault(gid, asyncio.Lock()):
        return await _refresh_posts(bot, gid, status)


async def _refresh_posts(bot: Bot, gid: int, status: GiveawayStatus) -> int:
    async with get_sessionmaker()() as session:
        gw = await session.get(Giveaway, gid)
        if gw is None or gw.publishing or gw.status != status:
            return 0
        if status == GiveawayStatus.finished and not gw.draw_time_reached(datetime.now(UTC)):
            return 0
        if status == GiveawayStatus.running and _expired(gw):
            return 0
        count = await count_participants(session, gid, exclude_blacklisted=True)
        text = render_running_post(gw, count)
        commit_key = gw.draw_commit or ""
        state = (count, status)
        if status == GiveawayStatus.running:
            locations = await giveaway_post_locations(session, gid, gw.chat_id, gw.message_id)
            targets = [
                (chat_id, message_id) for chat_id, message_id in locations
                if _last_displayed_states.get((commit_key, gid, chat_id, message_id)) != state
            ]
        else:
            targets = (await session.execute(select(GiveawayFinalPost.chat_id, GiveawayFinalPost.message_id).where(
                GiveawayFinalPost.giveaway_id == gid, GiveawayFinalPost.retry_at <= datetime.now(UTC),
            ))).all()

    if not targets:
        return 0

    markup = (
        participate_keyboard(gid, "zh", guarantee=gw.prize_mode == "unique")
        if status == GiveawayStatus.running else None
    )
    updated = 0
    for chat_id, message_id in targets:
        if await _edit_post_count(
            bot,
            gid=gid,
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            markup=markup,
            cache_key=(commit_key, gid, chat_id, message_id),
            state=state,
        ):
            updated += 1
    return updated


async def refresh_running_post_counts(bot: Bot) -> int:
    """更新报名人数并恢复开奖或取消时未能关闭的原帖。"""
    if not hasattr(bot, "edit_message_text"):
        return 0
    async with get_sessionmaker()() as session:
        terminal = (await session.execute(select(Giveaway.id, Giveaway.status).join(GiveawayFinalPost)
            .where(GiveawayFinalPost.retry_at <= datetime.now(UTC),
                   (Giveaway.status == GiveawayStatus.canceled) | Giveaway.draw_time_reached(datetime.now(UTC)))
            .group_by(Giveaway.id)
            .order_by(func.min(GiveawayFinalPost.retry_at)).limit(_SCAN_PAGE_SIZE))).all()
    updated = 0
    for gid, status in terminal:
        updated += await refresh_giveaway_post_count(bot, gid, status=status)
    after_id = 0
    while True:
        async with get_sessionmaker()() as session:
            ids = (await session.scalars(select(Giveaway.id).where(
                Giveaway.status == GiveawayStatus.running, Giveaway.publishing.is_(False), Giveaway.id > after_id,
            ).order_by(Giveaway.id).limit(_SCAN_PAGE_SIZE))).all()
        for gid in ids:
            updated += await refresh_giveaway_post_count(bot, gid)
        if len(ids) < _SCAN_PAGE_SIZE:
            return updated
        after_id = ids[-1]


async def _sync_worker(bot: Bot, gid: int) -> None:
    try:
        while gid in _sync_dirty:
            _sync_dirty.discard(gid)
            elapsed = time.monotonic() - _last_sync_at.get(gid, 0.0)
            if elapsed < _SYNC_MIN_INTERVAL:
                await asyncio.sleep(_SYNC_MIN_INTERVAL - elapsed)
                _sync_dirty.discard(gid)
            _remember_recent(_last_sync_at, gid, time.monotonic())
            await refresh_giveaway_post_count(bot, gid)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("实时刷新抽奖%s人数失败", gid)
    finally:
        current = asyncio.current_task()
        if _pending_sync_tasks.get(gid) is current:
            _pending_sync_tasks.pop(gid, None)


def schedule_post_count_sync(bot: Bot, gid: int) -> None:
    """报名人数变化后节流触发实时刷新，兼顾即时更新与防限流。"""
    if not hasattr(bot, "edit_message_text"):
        return
    existing = _pending_sync_tasks.get(gid)
    if existing is not None and not existing.done():
        _sync_dirty.add(gid)
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if len(_pending_sync_tasks) >= _MAX_SYNC_TASKS:
        _schedule_bulk_sync(bot)
        return
    _sync_dirty.add(gid)
    _pending_sync_tasks[gid] = loop.create_task(_sync_worker(bot, gid))


async def _bulk_sync_worker(bot: Bot) -> None:
    global _bulk_sync_dirty, _bulk_sync_task
    try:
        while _bulk_sync_dirty:
            _bulk_sync_dirty = False
            await refresh_running_post_counts(bot)
    except Exception:
        log.exception("批量刷新抽奖报名人数失败")
    finally:
        _bulk_sync_task = None


def _schedule_bulk_sync(bot: Bot) -> None:
    global _bulk_sync_dirty, _bulk_sync_task
    _bulk_sync_dirty = True
    if _bulk_sync_task is None:
        _bulk_sync_task = asyncio.create_task(_bulk_sync_worker(bot))


async def schedule_running_post_counts_sync(bot: Bot) -> None:
    if hasattr(bot, "edit_message_text"):
        _schedule_bulk_sync(bot)


def cancel_post_count_sync(gid: int) -> None:
    _sync_dirty.discard(gid)
    task = _pending_sync_tasks.pop(gid, None)
    if task is not None and not task.done():
        task.cancel()


async def flush_post_count_sync(gid: int | None = None) -> None:
    tasks = (
        [_pending_sync_tasks[gid]]
        if gid is not None and gid in _pending_sync_tasks
        else list(_pending_sync_tasks.values())
    )
    if _bulk_sync_task is not None:
        tasks.append(_bulk_sync_task)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
