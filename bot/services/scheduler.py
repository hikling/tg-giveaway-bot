from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from weakref import WeakValueDictionary

from aiogram import Bot
from aiogram.methods import SendMessage
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from bot.db.base import get_sessionmaker
from bot.db.models import Giveaway, GiveawayStatus, PendingGroupDeletion, ScheduledGroupDeletion
from bot.db.repo import list_running_giveaways, unattempted_notification_giveaways

log = logging.getLogger("bot.services.scheduler")
_GROUP_MESSAGE_LIFETIME = timedelta(seconds=15)
_DELETE_BATCH_SIZE = 100  # Telegram deleteMessages limit
_DELETE_RETRY_WINDOW = timedelta(hours=48) - _GROUP_MESSAGE_LIFETIME
_PERMISSION_RETRY_DELAY = timedelta(minutes=5)
_RESTORE_RETRY_SECONDS = 30
_message_locks: WeakValueDictionary[tuple[int, int], asyncio.Lock] = WeakValueDictionary()


def group_message_lock(chat_id: int, message_id: int) -> asyncio.Lock:
    """Serialize editing a temporary message with its deadline expiring."""
    return _message_locks.setdefault((chat_id, message_id), asyncio.Lock())


def _may_regain_delete_permission(exc: TelegramAPIError) -> bool:
    reason = exc.message.lower()
    return any(marker in reason for marker in (
        "not enough rights", "chat_admin_required", "administrator rights",
        "message can't be deleted", "message cannot be deleted",
    ))


async def _deletion_watermark(session) -> datetime | None:
    queue = PendingGroupDeletion
    backoff = await session.scalar(select(func.max(queue.retry_at)).where(queue.permission_retry.is_(False)))
    if backoff is not None:
        return backoff
    # Permission failures apply to individual messages. Keep the worker awake
    # without stopping Telegram from deleting other users' or the bot's messages.
    if await session.scalar(select(queue.message_id).limit(1)) is not None:
        return datetime.now(UTC)
    return None


def _as_utc(value: datetime, giveaway_id: int) -> datetime:
    """Accept a naive datetime and treat it as UTC instead of crashing.

    SQLite hands back naive datetimes even for ``DateTime(timezone=True)``,
    so ``max(end_at, now)`` used to raise
    ``TypeError: can't compare offset-naive and offset-aware datetimes``
    and killed every restart that had a giveaway pending.  The models now use
    ``UTCDateTime`` (which always returns aware values), but the scheduler is
    the last line of defence for rows written by older builds.
    """
    if value.tzinfo is None:
        log.warning(
            "giveaway %s has a naive end_at (%s); assuming UTC",
            giveaway_id,
            value.isoformat(),
        )
        return value.replace(tzinfo=UTC)
    return value


class GiveawayScheduler:
    def __init__(self, bot: Bot, tz: str = "UTC") -> None:
        self._bot = bot
        self._tz = tz
        self._scheduler = AsyncIOScheduler(timezone=tz)
        self._shutdown_requested = False
        self._recovery_task: asyncio.Task | None = None
        self._delete_after: datetime | None = None
        self._delete_generation = 0
        self._due_deletions: dict[int, tuple[list[int], asyncio.Task]] = {}

    def start(self) -> None:
        from bot.services.poetry import expire_due_questions
        from bot.services.publication import refresh_running_post_counts

        self._scheduler.add_job(
            expire_due_questions,
            "interval",
            seconds=1,
            id="poetry-timeouts",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            kwargs={"bot": self._bot},
        )
        self._scheduler.add_job(
            refresh_running_post_counts,
            "interval",
            minutes=5,
            id="giveaway-participant-counts",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            kwargs={"bot": self._bot},
        )
        self._scheduler.add_job(
            self.retry_group_deletions, "interval", seconds=5, id="group-deletion-retries",
            replace_existing=True, coalesce=True, max_instances=1,
        )
        self._scheduler.add_job(
            self.finalize_overdue,
            "interval",
            minutes=1,
            id="giveaway-overdue-draws",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
        )
        from bot.services.cards import announce_pending, settle_due
        from bot.services.join_members import sweep_unverified_members
        from bot.services.notifier import notify_guarantees, retry_announcements
        from bot.services.points import expire_reservations
        from bot.services.red_packets import sweep
        from bot.services.robbery import retry_receipts as retry_robbery_receipts
        from bot.services.tip_receipts import retry_due as retry_tip_receipts
        self._scheduler.add_job(
            retry_announcements, "interval", seconds=15, kwargs={"bot": self._bot},
            max_instances=1, coalesce=True, id="giveaway-announcements",
        )
        self._scheduler.add_job(notify_guarantees, "interval", seconds=5, kwargs={"bot": self._bot},
                                max_instances=1, coalesce=True, id="points-notices")
        self._scheduler.add_job(settle_due, "interval", seconds=1,
                                max_instances=1, coalesce=True, id="card-tables")
        self._scheduler.add_job(announce_pending, "interval", seconds=1,
                                kwargs={"bot": self._bot, "scheduler": self},
                                max_instances=1, coalesce=True, id="card-announcements")
        self._scheduler.add_job(expire_reservations, "interval", seconds=30,
                                max_instances=1, coalesce=True, id="points-expiry")
        self._scheduler.add_job(sweep, "interval", seconds=2, kwargs={"bot": self._bot},
                                max_instances=1, coalesce=True, id="red-packet-expiry")
        self._scheduler.add_job(retry_robbery_receipts, "interval", seconds=15, kwargs={"bot": self._bot, "scheduler": self},
                                max_instances=1, coalesce=True, id="robbery-receipts")
        self._scheduler.add_job(retry_tip_receipts, "interval", seconds=15, kwargs={"bot": self._bot, "scheduler": self},
                                max_instances=1, coalesce=True, id="tip-receipts")
        self._scheduler.add_job(
            sweep_unverified_members,
            "interval",
            seconds=5,
            kwargs={"bot": self._bot, "scheduler": self},
            max_instances=1,
            coalesce=True,
            id="join-gate-verifications",
        )
        self._shutdown_requested = False
        self._scheduler.start()
        log.info("scheduler started (tz=%s)", self._tz)

    def shutdown(self) -> None:
        if self._shutdown_requested or not self._scheduler.running:
            return
        self._shutdown_requested = True
        try:
            self._scheduler.shutdown(wait=False)
        except Exception:
            log.exception("scheduler shutdown failed")

    async def restore_from_db(self, *, background: bool = False) -> None:
        from bot.services.cards import settle_due

        # Resolve interrupted tables before admitting updates. Published black/white
        # rounds keep their deadline. Telegram retries below never restart a table.
        await settle_due(restart=True)
        async with get_sessionmaker()() as session:
            self._delete_after = await _deletion_watermark(session)
            expiries = list(await session.scalars(select(ScheduledGroupDeletion)))
            running = await list_running_giveaways(session)
            unfinished_notices = set(await unattempted_notification_giveaways(session))
        for item in expiries:
            self._schedule_expiry(item.chat_id, item.message_id, item.delete_at)
        log.info("restoring %d running giveaway(s)", len(running))
        for gw in running:
            self.schedule(gw.id, gw.end_at, gw.draw_mode)
        pending = [gw.id for gw in running if gw.publishing or gw.draw_mode in {"count", "either"}]
        pending.extend(sorted(unfinished_notices))
        if background:
            self._recovery_task = asyncio.create_task(
                self._restore_giveaways(pending, unfinished_notices, retry=True)
            )
        else:
            await self._restore_giveaways(pending, unfinished_notices, retry=False)

    async def _restore_giveaways(self, pending: list[int], unfinished_notices: set[int], *, retry: bool) -> None:
        from bot.services.giveaway import restore_count_draw
        from bot.services.join_members import sweep_unverified_members
        from bot.services.notifier import retry_pending
        from bot.services.poetry import expire_due_questions
        from bot.services.points import expire_reservations
        from bot.services.publication import publish_all, refresh_running_post_counts

        while pending:
            failed = []
            for gid in pending:
                try:
                    if gid in unfinished_notices:
                        await retry_pending(self._bot, gid, only_unattempted=True)
                        continue
                    async with get_sessionmaker()() as session:
                        gw = await session.get(Giveaway, gid)
                    if not gw or gw.status != GiveawayStatus.running:
                        continue
                    if gw.publishing:
                        await publish_all(self._bot, gid)
                    if gw.draw_mode in {"count", "either"}:
                        await restore_count_draw(gid, self._bot)
                except Exception:
                    if not retry:
                        raise
                    log.exception("恢复抽奖 %s 失败，将重试", gid)
                    failed.append(gid)
            pending = failed
            if pending:
                await asyncio.sleep(_RESTORE_RETRY_SECONDS)
        # These tasks also have regular jobs, so a failed early run is retried.
        for task, args, kwargs in (
            (expire_reservations, (), {}),
            (expire_due_questions, (self._bot,), {}),
            (refresh_running_post_counts, (self._bot,), {}),
            (sweep_unverified_members, (self._bot,), {"scheduler": self, "startup": True}),
        ):
            try:
                await task(*args, **kwargs)
            except Exception:
                if not retry:
                    raise
                log.exception("恢复任务 %s 失败，将由定时任务重试", task.__name__)

    async def stop_recovery(self) -> None:
        if self._recovery_task is not None:
            self._recovery_task.cancel()
            await asyncio.gather(self._recovery_task, return_exceptions=True)
            self._recovery_task = None

    async def finalize_overdue(self) -> None:
        """Retry due time draws that a failed or missed one-off job left open."""
        from bot.services.giveaway import finalize_and_publish

        async with get_sessionmaker()() as session:
            overdue = (
                await session.scalars(
                    select(Giveaway.id).where(
                        Giveaway.status == GiveawayStatus.running,
                        Giveaway.publishing.is_(False),
                        Giveaway.draw_mode.in_(("time", "either")),
                        Giveaway.end_at <= datetime.now(UTC),
                    )
                )
            ).all()
        for gid in overdue:
            try:
                await finalize_and_publish(gid, self._bot)
            except Exception:
                log.exception("retrying overdue draw %s failed", gid)

    def schedule(self, giveaway_id: int, end_at: datetime, draw_mode: str = "time") -> None:
        from bot.services import giveaway as gw_service

        if draw_mode == "count":
            return
        run_at = _as_utc(end_at, giveaway_id)
        if run_at <= datetime.now(UTC):
            # A giveaway restored from the DB whose deadline already passed
            # must fire immediately rather than being scheduled for the past
            # (APScheduler would refuse it outright).
            run_at = datetime.now(UTC)
        job_id = f"giveaway-{giveaway_id}"
        self._scheduler.add_job(
            gw_service.finalize_and_publish,
            trigger=DateTrigger(run_date=run_at, timezone=self._tz),
            id=job_id,
            replace_existing=True,
            misfire_grace_time=None,
            kwargs={"giveaway_id": giveaway_id, "bot": self._bot},
        )
        log.info("scheduled %s at %s", job_id, run_at.isoformat())

    async def send_balance_reply(self, message: SendMessage, *, retry: bool = True) -> None:
        try:
            sent = await self._bot(message, request_timeout=5)
        except TelegramRetryAfter as exc:
            if retry:
                snapshot = message.model_copy(update={"text": message.text + "\n以上是查询当时的余额，消息延后送达。"})
                self._scheduler.add_job(
                    self.send_balance_reply, "date",
                    run_date=datetime.now(UTC) + timedelta(seconds=max(1, exc.retry_after)),
                    kwargs={"message": snapshot, "retry": False},
                    misfire_grace_time=15,
                )
            return
        self.schedule_group_message_deletion(sent.chat.id, sent.message_id)

    def schedule_group_message_deletion(
        self, chat_id: int, message_id: int, delay: timedelta | None = None
    ) -> None:
        self._scheduler.add_job(
            self.delete_group_message,
            "date",
            run_date=datetime.now(UTC) + (_GROUP_MESSAGE_LIFETIME if delay is None else delay),
            id=f"group-message:{chat_id}:{message_id}",
            replace_existing=True,
            misfire_grace_time=None,
            kwargs={"chat_id": chat_id, "message_id": message_id},
        )

    async def expire_group_message(
        self, chat_id: int, message_id: int, *, delay: timedelta = _GROUP_MESSAGE_LIFETIME,
    ) -> None:
        delete_at = datetime.now(UTC) + delay
        table = ScheduledGroupDeletion
        entry = sqlite_insert(table).values(chat_id=chat_id, message_id=message_id, delete_at=delete_at)
        async with get_sessionmaker().begin() as session:
            await session.execute(delete(PendingGroupDeletion).where(
                PendingGroupDeletion.chat_id == chat_id, PendingGroupDeletion.message_id == message_id,
            ))
            await session.execute(entry.on_conflict_do_update(
                index_elements=[table.chat_id, table.message_id], set_={"delete_at": entry.excluded.delete_at},
            ))
        self._schedule_expiry(chat_id, message_id, delete_at)

    def _schedule_expiry(self, chat_id: int, message_id: int, delete_at: datetime) -> None:
        self._scheduler.add_job(
            self.delete_due_group_message, "date", run_date=delete_at, id=f"expiry:{chat_id}:{message_id}",
            replace_existing=True, misfire_grace_time=None, kwargs={"chat_id": chat_id, "message_id": message_id},
        )

    async def delete_due_group_message(self, chat_id: int, message_id: int) -> None:
        table = ScheduledGroupDeletion
        async with group_message_lock(chat_id, message_id):
            async with get_sessionmaker()() as session:
                item = await session.get(table, (chat_id, message_id))
            if item is None or item.delete_at > datetime.now(UTC):
                return
            await self.delete_group_message(chat_id, message_id)
            async with get_sessionmaker().begin() as session:
                await session.execute(delete(table).where(
                    table.chat_id == chat_id, table.message_id == message_id, table.delete_at == item.delete_at,
                ))

    def _defer_deletions(self, retry_after: int) -> datetime:
        until = datetime.now(UTC) + timedelta(seconds=retry_after)
        self._delete_after = max(self._delete_after or until, until)
        return self._delete_after

    async def delete_group_message(self, chat_id: int, message_id: int) -> None:
        batch = self._due_deletions.get(chat_id)
        if batch is not None and len(batch[0]) < _DELETE_BATCH_SIZE:
            ids, task = batch
            ids.append(message_id)
        else:
            ids = [message_id]
            task = asyncio.create_task(self._flush_deletions(chat_id, ids))
            self._due_deletions[chat_id] = (ids, task)
        # Each durable expiry must survive until its batch was deleted or queued for retry.
        await asyncio.shield(task)

    async def _flush_deletions(self, chat_id: int, ids: list[int]) -> None:
        try:
            await asyncio.sleep(0.05)
        finally:
            batch = self._due_deletions.get(chat_id)
            if batch is not None and batch[0] is ids:
                del self._due_deletions[chat_id]
        now = datetime.now(UTC)
        until = self._delete_after
        permission_retry = False
        if until is None or until <= now:
            try:
                async with asyncio.timeout(5):
                    if len(ids) == 1:
                        await self._bot.delete_message(chat_id=chat_id, message_id=ids[0])
                    else:
                        await self._bot.delete_messages(chat_id=chat_id, message_ids=ids)
                return
            except TelegramRetryAfter as exc:
                until = self._defer_deletions(exc.retry_after)
            except (TelegramBadRequest, TelegramNotFound, TelegramForbiddenError) as exc:
                if len(ids) == 1:
                    if not _may_regain_delete_permission(exc):
                        return
                    permission_retry = True
                    until = now + _PERMISSION_RETRY_DELAY
                elif isinstance(exc, TelegramForbiddenError) and not _may_regain_delete_permission(exc):
                    return
                else:
                    # Check separately: the bot may still delete its own replies.
                    until = now
            except (TelegramAPIError, TimeoutError):
                until = self._defer_deletions(30)

        row = sqlite_insert(PendingGroupDeletion).values([
            dict(chat_id=chat_id, message_id=mid, retry_at=until, expires_at=now + _DELETE_RETRY_WINDOW,
                 permission_retry=permission_retry)
            for mid in dict.fromkeys(ids)
        ])
        async with get_sessionmaker().begin() as session:
            await session.execute(row.on_conflict_do_update(
                index_elements=[PendingGroupDeletion.chat_id, PendingGroupDeletion.message_id],
                set_={"retry_at": row.excluded.retry_at, "permission_retry": row.excluded.permission_retry},
                where=PendingGroupDeletion.retry_at < row.excluded.retry_at,
            ))
        # Publish the wakeup *after* commit so an idle scan cannot miss a new row.
        self._delete_generation += 1
        wake_at = now if permission_retry else until
        self._delete_after = max(self._delete_after or wake_at, wake_at)

    async def retry_group_deletions(self) -> None:
        if self._delete_after is None:
            return
        generation = self._delete_generation
        now = datetime.now(UTC)
        queue = PendingGroupDeletion
        async with get_sessionmaker()() as session:
            if await session.scalar(select(queue.message_id).where(queue.expires_at <= now).limit(1)) is not None:
                await session.execute(delete(queue).where(queue.expires_at <= now))
                await session.commit()
            if self._delete_after > now:
                return
            due = (await session.execute(
                select(queue.chat_id, queue.message_id).where(queue.retry_at <= now)
                .order_by(queue.retry_at, queue.message_id).limit(_DELETE_BATCH_SIZE)
            )).all()
            if not due:
                latest = await _deletion_watermark(session)
                if self._delete_generation == generation:
                    self._delete_after = latest
                return
        chat_id = due[0].chat_id
        ids = [row.message_id for row in due if row.chat_id == chat_id]
        async with AsyncExitStack() as locks:
            for mid in sorted(ids):
                await locks.enter_async_context(group_message_lock(chat_id, mid))
            # An edit can renew the 30-second lifetime after we selected a pending deletion.
            async with get_sessionmaker()() as session:
                still_due = set(await session.scalars(select(queue.message_id).where(
                    queue.chat_id == chat_id, queue.message_id.in_(ids), queue.retry_at <= now,
                )))
            ids = [mid for mid in ids if mid in still_due]
            if ids:
                await self._retry_delete_batch(chat_id, ids)

    async def _retry_delete_batch(self, chat_id: int, ids: list[int]) -> None:
        queue = PendingGroupDeletion
        batch = (queue.chat_id == chat_id) & queue.message_id.in_(ids)
        try:
            async with asyncio.timeout(5):
                await self._bot.delete_messages(chat_id=chat_id, message_ids=ids)
        except (TelegramBadRequest, TelegramNotFound, TelegramForbiddenError) as exc:
            recoverable = _may_regain_delete_permission(exc)
            if len(ids) == 1 and recoverable:
                async with get_sessionmaker().begin() as session:
                    await session.execute(update(queue).where(batch).values(
                        retry_at=datetime.now(UTC) + _PERMISSION_RETRY_DELAY, permission_retry=True,
                    ))
                return
            if len(ids) > 1 and (recoverable or not isinstance(exc, TelegramForbiddenError)):
                # One undeletable message must not discard its batchmates.
                for mid in ids:
                    if self._delete_after and self._delete_after > datetime.now(UTC):
                        break
                    await self._retry_delete_batch(chat_id, [mid])
                return
        except (TelegramAPIError, TimeoutError) as exc:
            until = self._defer_deletions(exc.retry_after if isinstance(exc, TelegramRetryAfter) else 30)
            async with get_sessionmaker().begin() as session:
                await session.execute(update(queue).where(batch, queue.retry_at < until).values(
                    retry_at=until, permission_retry=False,
                ))
            return
        async with get_sessionmaker().begin() as session:
            await session.execute(delete(queue).where(batch))

    async def _expire_join_verification(self, chat_id: int, user_id: int) -> None:
        from bot.services.join_members import expire_unverified_member

        await expire_unverified_member(self._bot, chat_id, user_id, scheduler=self)

    def schedule_join_verification(self, chat_id: int, user_id: int, run_at: datetime) -> None:
        target = _as_utc(run_at, user_id)
        if target <= datetime.now(UTC):
            target = datetime.now(UTC)
        self._scheduler.add_job(
            self._expire_join_verification,
            trigger=DateTrigger(run_date=target, timezone=self._tz),
            id=f"join-verify:{chat_id}:{user_id}",
            replace_existing=True,
            misfire_grace_time=None,
            kwargs={"chat_id": chat_id, "user_id": user_id},
        )

    def cancel_join_verification(self, chat_id: int, user_id: int) -> None:
        job_id = f"join-verify:{chat_id}:{user_id}"
        try:
            self._scheduler.remove_job(job_id)
        except Exception:
            log.debug("no job to cancel: %s", job_id)

    def cancel(self, giveaway_id: int) -> None:
        job_id = f"giveaway-{giveaway_id}"
        try:
            self._scheduler.remove_job(job_id)
            log.info("canceled %s", job_id)
        except Exception:
            log.debug("no job to cancel: %s", job_id)
