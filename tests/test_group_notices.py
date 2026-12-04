from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import DeleteMessage, DeleteMessages, PinChatMessage, SendMessage
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import select

from bot.db.models import (
    Giveaway,
    GiveawayPost,
    GiveawayStatus,
    PendingGroupDeletion,
    PointsGroup,
    ScheduledGroupDeletion,
)
from bot.db.repo import add_admin, ban_user, log_winners
from bot.filters import admin as admin_filter
from bot.handlers import build_router
from bot.handlers import start as start_handler
from bot.main import build_dispatcher
from bot.service_scope import GROUP_ID
from bot.services import points
from bot.services import prize as prize_service
from bot.services import scheduler as scheduler_module
from bot.services.scheduler import GiveawayScheduler

_USER = User(id=1001, is_bot=False, first_name="Alice")
_GROUP = Chat(id=-1001234, type=ChatType.SUPERGROUP)


async def test_checkin_expires_inputs_and_receipts_after_restart_even_when_ineligible(sessionmaker, monkeypatch):
    now = datetime.now(UTC)
    chat = Chat(id=GROUP_ID, type=ChatType.SUPERGROUP)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(scheduler_module, "datetime", Clock)
    replies = []
    deleted = set()

    async with Bot("777000:fake-token") as bot:
        dp = build_dispatcher(bot)
        dp["scheduler"] = GiveawayScheduler(bot)
        bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))

        async def transport(_bot, method, **kwargs):
            if isinstance(method, SendMessage):
                mid = method.reply_parameters.message_id
                assert method.reply_parameters.allow_sending_without_reply
                replies.append((mid, method.text))
                return Message(chat=chat, message_id=100 + mid, date=now)
            if isinstance(method, DeleteMessage):
                deleted.add(method.message_id)
            else:
                assert isinstance(method, DeleteMessages)
                deleted.update(method.message_ids)
            return True

        bot.session.make_request = transport

        async def signin(mid, uid=8, **kwargs):
            msg = Message(message_id=mid, chat=chat, date=now, from_user=User(id=uid, is_bot=False, first_name="群友"),
                          text="签到", **kwargs)
            await dp.feed_update(bot, Update(update_id=mid, message=msg))

        await signin(1)  # Inactive group
        async with sessionmaker.begin() as s:
            s.add(PointsGroup(chat_id=GROUP_ID, enabled_at=now - timedelta(seconds=1)))
            await ban_user(s, 9)
        await signin(2, uid=9)
        bot.get_chat_member.side_effect = TimeoutError
        await signin(3, uid=10)
        bot.get_chat_member.side_effect = None
        await signin(4)
        await signin(5)
        await signin(6, forward_origin={"type": "hidden_user", "sender_user_name": "转发", "date": 1})
        assert [mid for mid, _ in replies] == [4, 5]
        assert "+0.5 分" in replies[0][1] and "已经签到过了" in replies[1][1]
        async with sessionmaker() as s:
            assert await points.balance(s, 8) == points.CHECKIN_REWARD_UNITS
            assert await points.balance(s, 9) == await points.balance(s, 10) == 0
        expected = {1, 2, 3, 4, 5, 104, 105}
        restarted = GiveawayScheduler(bot)
        await restarted.restore_from_db()
        jobs = restarted._scheduler.get_jobs()
        assert {job.kwargs["message_id"] for job in jobs} == expected
        assert all(job.trigger.run_date == now + timedelta(seconds=15) for job in jobs)
        now += timedelta(seconds=15)
        await asyncio.gather(*(job.func(**job.kwargs) for job in jobs))
        assert deleted == expected
        async with sessionmaker() as s:
            assert list(await s.scalars(select(ScheduledGroupDeletion))) == []


async def test_concurrent_cleanup_batches_messages_and_persists_failed_batch(sessionmaker):
    method = DeleteMessage(chat_id=_GROUP.id, message_id=1)
    bot = SimpleNamespace(delete_message=AsyncMock(), delete_messages=AsyncMock(
        side_effect=TelegramRetryAfter(method, "Busy", retry_after=45)))
    scheduler = GiveawayScheduler(bot)
    await asyncio.gather(*(scheduler.delete_group_message(_GROUP.id, mid) for mid in range(1, 41)))
    bot.delete_message.assert_not_called()
    bot.delete_messages.assert_awaited_once_with(chat_id=_GROUP.id, message_ids=list(range(1, 41)))
    async with sessionmaker() as session:
        rows = (await session.scalars(select(PendingGroupDeletion))).all()
        assert {row.message_id for row in rows} == set(range(1, 41))
        assert len({row.retry_at for row in rows}) == 1


async def test_deleted_after_group_rights_restored_without_delaying_receipts(sessionmaker, bot, monkeypatch):
    now = datetime.now(UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(scheduler_module, "datetime", Clock)
    method = DeleteMessage(chat_id=_GROUP.id, message_id=8)
    no_rights = TelegramBadRequest(method, "message can't be deleted")
    bot.delete_message = AsyncMock(side_effect=[no_rights, True])
    scheduler = GiveawayScheduler(bot)
    await scheduler.delete_group_message(_GROUP.id, 8)
    restarted = GiveawayScheduler(bot)
    await restarted.restore_from_db()
    # The bot may delete its own receipt even without rights to delete the command.
    await restarted.delete_group_message(_GROUP.id, 9)
    assert bot.delete_message.await_args.kwargs["message_id"] == 9
    bot.delete_messages = AsyncMock(side_effect=[no_rights, True])
    await restarted.retry_group_deletions()
    bot.delete_messages.assert_not_awaited()
    now += scheduler_module._PERMISSION_RETRY_DELAY
    await restarted.retry_group_deletions()
    async with sessionmaker() as session:
        row = await session.get(PendingGroupDeletion, (_GROUP.id, 8))
        assert row.permission_retry and row.retry_at == now + scheduler_module._PERMISSION_RETRY_DELAY
    now += scheduler_module._PERMISSION_RETRY_DELAY
    await restarted.retry_group_deletions()
    async with sessionmaker() as session:
        assert await session.get(PendingGroupDeletion, (_GROUP.id, 8)) is None
    assert bot.delete_messages.await_count == 2


async def _feed_message(bot: Bot, scheduler: GiveawayScheduler, chat: Chat, text: str) -> None:
    dispatcher = Dispatcher(scheduler=scheduler)
    dispatcher.include_router(build_router())
    incoming = Message(message_id=8, date=datetime.now(UTC), chat=chat, from_user=_USER, text=text)
    await dispatcher.feed_update(bot, Update(update_id=1, message=incoming))


@pytest.mark.parametrize(
    ("chat_type", "command", "notice"),
    [
        (ChatType.GROUP, "/start", "用户命令列表"),
        (ChatType.SUPERGROUP, "/start", "答题抽奖"),
        (ChatType.SUPERGROUP, "/help", "命令列表"),
        (ChatType.SUPERGROUP, "/lang", "仅支持中文"),
        (ChatType.SUPERGROUP, "/me", "参与过"),
        (ChatType.SUPERGROUP, "/points", "当前可用积分"),
        (ChatType.SUPERGROUP, "积分", "当前可用积分：0 分"),
        (ChatType.PRIVATE, "积分", "当前可用积分：0 分"),
        (ChatType.SUPERGROUP, "/claim", "用法"),
        (ChatType.SUPERGROUP, "/myprizes", "私聊"),
        (ChatType.SUPERGROUP, "/list", "没有进行中的抽奖"),
        (ChatType.SUPERGROUP, "/prizestatus", "用法"),
        (ChatType.PRIVATE, "/start", "欢迎使用"),
        (ChatType.PRIVATE, "/help", "命令列表"),
    ],
)
async def test_command_and_reply_expire_after_fifteen_seconds_in_groups(
    sessionmaker, chat_type, command, notice
):
    if command in {"/list", "/prizestatus"}:
        async with sessionmaker() as session:
            await add_admin(session, _USER.id)
            await session.commit()

    chat_id = _USER.id if chat_type == ChatType.PRIVATE else _GROUP.id
    chat = Chat(id=chat_id, type=chat_type)
    reply = Message(message_id=9, date=datetime.now(UTC), chat=chat)

    async with Bot("777000:fake-token") as bot:
        requests = AsyncMock(side_effect=[reply, True, True])
        bot.session.make_request = requests
        scheduler = GiveawayScheduler(bot)

        before = datetime.now(UTC) + timedelta(seconds=15)
        await _feed_message(bot, scheduler, chat, command)
        after = datetime.now(UTC) + timedelta(seconds=15)

        requests.assert_awaited_once()
        sent = requests.await_args.args[1]
        assert isinstance(sent, SendMessage)
        assert sent.chat_id == chat_id
        assert notice in sent.text

        jobs = scheduler._scheduler.get_jobs()
        if chat_type == ChatType.PRIVATE:
            assert jobs == []
            return

        assert len(jobs) == 2
        for job in jobs:
            assert before <= job.trigger.run_date <= after
            await job.func(**job.kwargs)
        assert [call.args[1] for call in requests.await_args_list[1:]] == [
            DeleteMessage(chat_id=chat_id, message_id=8),
            DeleteMessage(chat_id=chat_id, message_id=9),
        ]


@pytest.mark.parametrize("command", ["/start", "/help"])
@pytest.mark.parametrize("role", ["player", "configured", "database"])
async def test_guide_matches_bot_administrator_role(sessionmaker, monkeypatch, command, role):
    settings = SimpleNamespace(admin_ids=[_USER.id] if role == "configured" else [], mini_app_base_url="")
    monkeypatch.setattr(start_handler, "get_settings", lambda: settings)
    if role == "database":
        async with sessionmaker.begin() as session:
            await add_admin(session, _USER.id)

    async with Bot("777000:fake-token") as bot:
        requests = AsyncMock()
        bot.session.make_request = requests
        private = Chat(id=_USER.id, type=ChatType.PRIVATE)
        await _feed_message(bot, GiveawayScheduler(bot), private, command)
        requests.assert_awaited_once()
        body = requests.await_args.args[1].text
    if role == "player":
        assert all(text in body for text in ("用户命令列表", "签到", "斗牛", "/claim", "/redeem"))
        assert all(text not in body for text in ("炸金花", "/addadmin", "/points7d", "/newgiveaway"))
    else:
        assert all(text in body for text in ("管理员命令列表", "/addadmin", "/points7d", "/publish", "入群验证"))
        assert "用户命令列表" not in body


@pytest.mark.parametrize("text", ["普通聊天", "积分怎么用", "炸金花 2", "@someone 你好", "a/b"])
async def test_group_ignores_messages_that_match_no_handler(sessionmaker, monkeypatch, text):
    monkeypatch.setattr(admin_filter, "get_settings", lambda: SimpleNamespace(admin_ids=[]))
    async with Bot("777000:fake-token") as bot:
        bot.me = AsyncMock(
            return_value=User(id=bot.id, is_bot=True, first_name="Test", username="test_bot")
        )
        bot.session.make_request = AsyncMock()
        scheduler = GiveawayScheduler(bot)

        await _feed_message(bot, scheduler, _GROUP, text)

        assert scheduler._scheduler.get_jobs() == []
        bot.session.make_request.assert_not_awaited()


@pytest.mark.parametrize(
    "text",
    [
        "/unknown",
        "/unknown@test_bot",
        "/help@another_bot",
        "@test_bot /foo",
        "@other_bot /help",
        "/list",
        "/redeem",
    ],
)
async def test_group_deletes_unmatched_commands_immediately(sessionmaker, monkeypatch, text):
    monkeypatch.setattr(admin_filter, "get_settings", lambda: SimpleNamespace(admin_ids=[]))
    async with Bot("777000:fake-token") as bot:
        bot.me = AsyncMock(
            return_value=User(id=bot.id, is_bot=True, first_name="Test", username="test_bot")
        )
        bot.session.make_request = requests = AsyncMock(return_value=True)
        scheduler = GiveawayScheduler(bot)

        await _feed_message(bot, scheduler, _GROUP, text)

        assert scheduler._scheduler.get_jobs() == []
        requests.assert_awaited_once()
        deleted = requests.await_args.args[1]
        assert isinstance(deleted, DeleteMessage)
        assert (deleted.chat_id, deleted.message_id) == (_GROUP.id, 8)


async def test_group_command_with_bot_mention_executes_and_deletes_after_15s(sessionmaker):
    reply = Message(message_id=9, date=datetime.now(UTC), chat=_GROUP)
    async with Bot("777000:fake-token") as bot:
        bot.me = AsyncMock(
            return_value=User(id=bot.id, is_bot=True, first_name="Test", username="test_bot")
        )
        bot.session.make_request = requests = AsyncMock(side_effect=[reply, True, True])
        scheduler = GiveawayScheduler(bot)

        await _feed_message(bot, scheduler, _GROUP, "/help@test_bot")

        requests.assert_awaited_once()
        sent = requests.await_args.args[1]
        assert isinstance(sent, SendMessage) and "命令列表" in sent.text
        jobs = scheduler._scheduler.get_jobs()
        assert [job.kwargs["message_id"] for job in jobs] == [8, 9]


async def test_group_claim_only_deletes_command_and_sends_private_terms(
    sessionmaker, due_giveaway
):
    gid = await due_giveaway(prize_mode="unique")
    async with sessionmaker() as session:
        giveaway = await session.get(Giveaway, gid)
        giveaway.status = GiveawayStatus.finished
        await log_winners(session, gid, [(_USER.id, "Steam card")])
        await session.commit()
    await prize_service.add_codes(gid, "Steam card", ["WINNER-CODE"])
    private = Chat(id=_USER.id, type=ChatType.PRIVATE)

    async with Bot("777000:fake-token") as bot:
        requests = AsyncMock(
            return_value=Message(message_id=9, date=datetime.now(UTC), chat=private)
        )
        bot.session.make_request = requests
        scheduler = GiveawayScheduler(bot)

        await _feed_message(bot, scheduler, _GROUP, f"/claim {gid}")

        requests.assert_awaited_once()
        sent = requests.await_args.args[1]
        assert isinstance(sent, SendMessage)
        assert sent.chat_id == private.id and "WINNER-CODE" not in sent.text
        assert "无售后也无保证首登" in sent.text
        assert [row[0].text for row in sent.reply_markup.inline_keyboard] == [
            "我已了解并知晓", "我不能接受"
        ]
        assert (await prize_service.stock(gid))["Steam card"].remaining == 1
        (job,) = scheduler._scheduler.get_jobs()
        assert job.kwargs == {"chat_id": _GROUP.id, "message_id": 8}


async def test_group_reply_is_deleted_even_when_bot_cannot_delete_commands(sessionmaker):
    command_delete = DeleteMessage(chat_id=_GROUP.id, message_id=8)
    reply = Message(message_id=9, date=datetime.now(UTC), chat=_GROUP)

    async with Bot("777000:fake-token") as bot:
        requests = AsyncMock(
            side_effect=[
                reply,
                TelegramBadRequest(method=command_delete, message="message can't be deleted"),
                True,
            ]
        )
        bot.session.make_request = requests
        scheduler = GiveawayScheduler(bot)

        await _feed_message(bot, scheduler, _GROUP, "/help")
        for job in scheduler._scheduler.get_jobs():
            await job.func(**job.kwargs)

        assert [call.args[1] for call in requests.await_args_list[1:]] == [
            command_delete,
            DeleteMessage(chat_id=_GROUP.id, message_id=9),
        ]


async def test_group_republish_keeps_the_giveaway_post(sessionmaker, new_giveaway):
    gid = await new_giveaway()
    async with sessionmaker() as session:
        await add_admin(session, _USER.id)
        session.add(GiveawayPost(giveaway_id=gid, chat_id=_GROUP.id, label="测试群"))
        await session.commit()
    now = datetime.now(UTC)
    post = Message(message_id=9, date=now, chat=_GROUP)
    reply = Message(message_id=10, date=now, chat=_GROUP)

    async with Bot("777000:fake-token") as bot:
        requests = AsyncMock(side_effect=[post, True, reply])
        bot.session.make_request = requests
        scheduler = GiveawayScheduler(bot)

        await _feed_message(bot, scheduler, _GROUP, f"/republish {gid}")

        publish, pin, notice = [call.args[1] for call in requests.await_args_list]
        assert isinstance(publish, SendMessage) and publish.reply_markup is not None
        assert pin == PinChatMessage(chat_id=_GROUP.id, message_id=post.message_id, disable_notification=True)
        assert isinstance(notice, SendMessage) and notice.chat_id == _GROUP.id
        assert [job.kwargs["message_id"] for job in scheduler._scheduler.get_jobs()] == [8, 10]


async def test_scheduled_notice_delete_handles_throttling_and_already_deleted_messages(sessionmaker):
    method = DeleteMessage(chat_id=-1001234, message_id=9)
    bot = SimpleNamespace(
        delete_message=AsyncMock(side_effect=TelegramRetryAfter(method=method, message="Busy", retry_after=0)),
        delete_messages=AsyncMock(side_effect=TelegramBadRequest(method=method, message="message not found")),
    )
    scheduler = GiveawayScheduler(bot)
    await asyncio.wait_for(
        scheduler.delete_group_message(method.chat_id, method.message_id), timeout=1
    )
    await scheduler.retry_group_deletions()
    await scheduler.retry_group_deletions()
    bot.delete_message.assert_awaited_once_with(chat_id=method.chat_id, message_id=method.message_id)
    bot.delete_messages.assert_awaited_once_with(chat_id=method.chat_id, message_ids=[method.message_id])
    async with sessionmaker() as session:
        assert (await session.scalars(select(PendingGroupDeletion))).all() == []


async def test_delete_backlog_survives_restart_and_obeys_new_flood_wait(sessionmaker, bot, monkeypatch):
    now = datetime.now(UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(scheduler_module, "datetime", Clock)
    monkeypatch.setattr(scheduler_module, "_DELETE_BATCH_SIZE", 2)
    method = DeleteMessage(chat_id=_GROUP.id, message_id=1)
    bot.delete_message = AsyncMock(side_effect=TelegramRetryAfter(method, "Busy", retry_after=90))
    bot.delete_messages = AsyncMock(side_effect=[TelegramRetryAfter(method, "Busy", retry_after=30), True, True])
    scheduler = GiveawayScheduler(bot)
    for mid in (1, 2, 2, 3):
        await asyncio.wait_for(scheduler.delete_group_message(_GROUP.id, mid), timeout=2)
    bot.delete_message.assert_awaited_once()
    assert scheduler._scheduler.get_jobs() == []

    scheduler = GiveawayScheduler(bot)
    await scheduler.restore_from_db()
    await scheduler.retry_group_deletions()
    bot.delete_messages.assert_not_awaited()
    now += timedelta(seconds=90)
    await scheduler.retry_group_deletions()
    assert bot.delete_messages.await_count == 1

    scheduler = GiveawayScheduler(bot)
    await scheduler.restore_from_db()
    now += timedelta(seconds=29)
    await scheduler.retry_group_deletions()
    assert bot.delete_messages.await_count == 1
    now += timedelta(seconds=1)
    for _ in range(3):
        await scheduler.retry_group_deletions()
    assert bot.delete_messages.await_count == 3
    batches = [call.kwargs["message_ids"] for call in bot.delete_messages.await_args_list]
    assert batches[0] == [1, 2] and sorted(batches[1] + batches[2]) == [1, 2, 3]
    assert all(len(batch) <= 2 for batch in batches)


async def test_expired_deletion_is_discarded_during_flood_wait(sessionmaker, bot):
    now = datetime.now(UTC)
    async with sessionmaker.begin() as session:
        session.add(PendingGroupDeletion(chat_id=_GROUP.id, message_id=7,
                                         retry_at=now + timedelta(hours=2), expires_at=now))
    scheduler = GiveawayScheduler(bot)
    await scheduler.restore_from_db()
    await scheduler.retry_group_deletions()
    async with sessionmaker() as session:
        assert (await session.scalars(select(PendingGroupDeletion))).all() == []


async def test_bad_message_does_not_discard_its_neighbors_and_network_errors_retry(sessionmaker, bot):
    now = datetime.now(UTC)
    async with sessionmaker.begin() as session:
        session.add_all([PendingGroupDeletion(chat_id=_GROUP.id, message_id=mid, retry_at=now,
                                              expires_at=now + timedelta(hours=2)) for mid in (1, 2, 3)])
    method = DeleteMessage(chat_id=_GROUP.id, message_id=2)
    bad = TelegramBadRequest(method=method, message="message to delete not found")
    bot.delete_messages = AsyncMock(side_effect=[bad, True, bad, TimeoutError()])
    scheduler = GiveawayScheduler(bot)
    await scheduler.restore_from_db()
    await scheduler.retry_group_deletions()
    assert [c.kwargs["message_ids"] for c in bot.delete_messages.await_args_list] == [[1, 2, 3], [1], [2], [3]]
    async with sessionmaker() as session:
        remaining, = (await session.scalars(select(PendingGroupDeletion))).all()
        assert remaining.message_id == 3 and remaining.retry_at >= now + timedelta(seconds=30)
        remaining.retry_at = now
        await session.commit()

    bot.delete_messages = AsyncMock(return_value=True)
    scheduler = GiveawayScheduler(bot)
    await scheduler.restore_from_db()
    await scheduler.retry_group_deletions()
    bot.delete_messages.assert_awaited_once_with(chat_id=_GROUP.id, message_ids=[3])
    await scheduler.retry_group_deletions()
    assert scheduler._delete_after is None


async def test_new_retry_wakes_worker_as_empty_scan_finishes(sessionmaker, bot, monkeypatch):
    scheduler = GiveawayScheduler(bot)
    scheduler._delete_after = datetime.now(UTC)
    queried, resume = asyncio.Event(), asyncio.Event()
    real_scalar = sessionmaker.class_.scalar

    async def pause_after_watermark(session, statement, *args, **kwargs):
        result = await real_scalar(session, statement, *args, **kwargs)
        if "max(pending_group_deletions.retry_at)" in str(statement):
            queried.set()
            await resume.wait()
        return result

    monkeypatch.setattr(sessionmaker.class_, "scalar", pause_after_watermark)
    worker = asyncio.create_task(scheduler.retry_group_deletions())
    try:
        await asyncio.wait_for(queried.wait(), timeout=2)
        method = DeleteMessage(chat_id=_GROUP.id, message_id=7)
        bot.delete_message = AsyncMock(side_effect=TelegramRetryAfter(method, "Busy", retry_after=0))
        await scheduler.delete_group_message(_GROUP.id, 7)
    finally:
        resume.set()
        await worker
    bot.delete_messages = AsyncMock(return_value=True)
    await scheduler.retry_group_deletions()
    bot.delete_messages.assert_awaited_once_with(chat_id=_GROUP.id, message_ids=[7])


async def test_edited_notice_expires_30_seconds_after_display_even_after_restart(sessionmaker, bot, monkeypatch):
    now = datetime.now(UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(scheduler_module, "datetime", Clock)
    scheduler = GiveawayScheduler(bot)
    bot.delete_message = AsyncMock()
    chat_id, message_id = _GROUP.id, 27
    await scheduler.expire_group_message(chat_id, message_id, delay=timedelta(seconds=30))
    now += timedelta(seconds=12)
    await scheduler.expire_group_message(chat_id, message_id, delay=timedelta(seconds=30))
    restarted = GiveawayScheduler(bot)
    await restarted.restore_from_db()
    job, = restarted._scheduler.get_jobs()
    assert job.trigger.run_date == now + timedelta(seconds=30)
    now += timedelta(seconds=29, milliseconds=999)
    await job.func(**job.kwargs)
    bot.delete_message.assert_not_awaited()
    now += timedelta(milliseconds=1)
    await job.func(**job.kwargs)
    bot.delete_message.assert_awaited_once_with(chat_id=chat_id, message_id=message_id)
    async with sessionmaker() as s:
        assert await s.get(ScheduledGroupDeletion, (chat_id, message_id)) is None


async def test_delete_retry_selected_before_result_edit_honors_new_expiry(sessionmaker, bot, monkeypatch):
    now = datetime.now(UTC)
    chat_id, mid = _GROUP.id, 31
    scheduler = GiveawayScheduler(bot)
    scheduler._delete_after = now
    bot.delete_messages = AsyncMock()
    async with sessionmaker.begin() as s:
        s.add(PendingGroupDeletion(chat_id=chat_id, message_id=mid, retry_at=now, expires_at=now + timedelta(hours=1)))
    lock = scheduler_module.group_message_lock(chat_id, mid)
    selected = asyncio.Event()

    def lock_for_retry(*_):
        selected.set()
        return lock

    monkeypatch.setattr(scheduler_module, "group_message_lock", lock_for_retry)
    async with lock:  # Final receipt is being edited while its old placeholder is queued for deletion.
        worker = asyncio.create_task(scheduler.retry_group_deletions())
        await asyncio.wait_for(selected.wait(), timeout=3)
        await scheduler.expire_group_message(chat_id, mid, delay=timedelta(seconds=30))
    await worker
    bot.delete_messages.assert_not_awaited()
    async with sessionmaker() as s:
        assert await s.get(PendingGroupDeletion, (chat_id, mid)) is None
        assert await s.get(ScheduledGroupDeletion, (chat_id, mid)) is not None
