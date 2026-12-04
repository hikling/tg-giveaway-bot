import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import DeleteMessages, GetChat, GetChatMember, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from bot.db.models import GroupSpeech, KeywordReply, PointsGroup
from bot.main import build_dispatcher
from bot.service_scope import CHANNEL_ID, GROUP_ID, OutsideServiceChat, member_access, permits_chat
from bot.services.scheduler import GiveawayScheduler


async def test_production_dispatcher_accepts_only_home_chats_and_private_messages(sessionmaker):
    now = datetime.now(UTC)
    user = User(id=411, is_bot=False, first_name="测试")
    async with Bot("777000:fake-token") as bot:
        dp = build_dispatcher(bot)
        dp["scheduler"] = GiveawayScheduler(bot)
        bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
        calls = bot.session.make_request = AsyncMock()
        for index, (cid, kind) in enumerate([(-11, "supergroup"), (-12, "channel"),
                                             (GROUP_ID, "supergroup"), (CHANNEL_ID, "channel"),
                                             (user.id, "private")], 1):
            chat = Chat(id=cid, type=kind)
            msg = Message(message_id=index, chat=chat, date=now, text="/points", from_user=user)
            calls.return_value = msg
            update = Update(update_id=index, **{"channel_post" if kind == "channel" else "message": msg})
            assert permits_chat(chat) == (cid in {GROUP_ID, CHANNEL_ID, user.id})
            await dp.feed_update(bot, update)
            if cid in {GROUP_ID, user.id}:
                assert any("积分" in str(call.args[1]) for call in calls.await_args_list)
            elif cid in {-11, -12}:
                calls.assert_not_awaited()
                query = CallbackQuery(id="q", from_user=user, chat_instance="g", data="baodi2:1", message=msg)
                await dp.feed_update(bot, Update(update_id=index + 10, callback_query=query))
                calls.assert_not_awaited()
            calls.reset_mock()


async def test_outbound_guard_covers_aliases_stored_destinations_and_private_delivery():
    async with Bot("777000:fake-token") as bot:
        build_dispatcher(bot)

        async def transport(_bot, method, **kwargs):
            if isinstance(method, GetChatMember):
                return SimpleNamespace(status="member")
            if isinstance(method, GetChat):
                cid = CHANNEL_ID if method.chat_id == "@home" else -17
                return SimpleNamespace(id=cid, type="channel")
            return True

        calls = bot.session.make_request = AsyncMock(side_effect=transport)
        with pytest.raises(OutsideServiceChat):
            await bot.send_message(-17, "公告")
        calls.assert_not_awaited()
        with pytest.raises(OutsideServiceChat):
            await bot.send_message("@other", "公告")
        assert isinstance(calls.await_args.args[1], GetChat)
        await bot.send_message("@home", "公告")
        assert calls.await_args.args[1].chat_id == CHANNEL_ID
        await bot.send_message(GROUP_ID, "群公告")
        await bot.send_message(411, "领奖")
        assert calls.await_args.args[1].chat_id == 411


async def test_departed_members_cannot_use_private_commands_buttons_or_receive_notifications(sessionmaker):
    user = User(id=411, is_bot=False, first_name="测试")
    now = datetime.now(UTC)
    async with Bot("777000:fake-token") as bot:
        dp = build_dispatcher(bot)
        dp["scheduler"] = GiveawayScheduler(bot)
        calls = bot.session.make_request = AsyncMock()
        member = SimpleNamespace(status="restricted", is_member=True)
        bot.get_chat_member = AsyncMock(return_value=member)
        private = Chat(id=user.id, type="private")
        msg = Message(chat=private, message_id=3, date=now, text="/help", from_user=user)
        calls.return_value = msg
        await dp.feed_update(bot, Update(update_id=1, message=msg))
        assert any(isinstance(call.args[1], SendMessage) for call in calls.await_args_list)
        member.is_member = False
        calls.reset_mock()
        for i, cmd in enumerate(("/start", "/points", "/redeem"), 2):
            await dp.feed_update(bot, Update(update_id=i, message=msg.model_copy(update={"text": cmd})))
        for cid, kind in ((user.id, "private"), (CHANNEL_ID, "channel"), (GROUP_ID, "supergroup")):
            chat = Chat(id=cid, type=kind)
            old = msg.model_copy(update={"chat": chat})
            callback = CallbackQuery(id="q", from_user=user, chat_instance="g", data="pts:wallet", message=old)
            await dp.feed_update(bot, Update(update_id=6, callback_query=callback))
        with pytest.raises(OutsideServiceChat):
            await bot.send_message(user.id, "延迟发送的通知")
        calls.assert_not_awaited()
        bot.get_chat_member.side_effect = TimeoutError
        await dp.feed_update(bot, Update(update_id=7, message=msg))
        calls.assert_not_awaited()


async def test_group_keywords_reply_once_as_plain_text_and_skip_ineligible_messages(sessionmaker):
    async with sessionmaker.begin() as s:
        s.add_all([KeywordReply(keyword="vip", reply="短"),
                   KeywordReply(keyword="vip攻略", reply="<b>长 & 内容</b>")])
    now = datetime.now(UTC)
    actor = User(id=411, is_bot=False, first_name="群友")
    group = Chat(id=GROUP_ID, type="supergroup")
    async with Bot("777000:fake-token") as bot:
        dp = build_dispatcher(bot)
        scheduler = GiveawayScheduler(bot)
        dp["scheduler"] = scheduler
        role = SimpleNamespace(status="member")
        bot.get_chat_member = AsyncMock(return_value=role)
        transport = bot.session.make_request = AsyncMock()

        async def send(i, **fields):
            transport.reset_mock()
            msg = Message(chat=group, date=now, message_id=i, from_user=actor, **fields)
            transport.return_value = msg.model_copy(update={"message_id": i + 100})
            await dp.feed_update(bot, Update(update_id=i, message=msg))
            return [c.args[1] for c in transport.await_args_list if isinstance(c.args[1], SendMessage)]

        for i, fields in enumerate(({"text": "想看VIP攻略"}, {"caption": "图上是vIp攻略"}), 1):
            before = datetime.now(UTC) + timedelta(seconds=15)
            reply, = await send(i, **fields)
            after = datetime.now(UTC) + timedelta(seconds=15)
            assert reply.text == "<b>长 & 内容</b>" and reply.parse_mode is None
            assert reply.reply_parameters.message_id == i
            jobs = scheduler._scheduler.get_jobs()
            assert {job.kwargs["message_id"] for job in jobs} == {i, i + 100}
            assert all(before <= job.trigger.run_date <= after for job in jobs)
            transport.reset_mock()
            await asyncio.gather(*(job.func(**job.kwargs) for job in jobs))
            transport.assert_awaited_once()
            deletion = transport.await_args.args[1]
            assert isinstance(deletion, DeleteMessages) and deletion.chat_id == GROUP_ID
            assert set(deletion.message_ids) == {i, i + 100}
            scheduler._scheduler.remove_all_jobs()
        bot.get_chat_member.reset_mock()
        assert await send(3, text="普通群消息") == []
        bot.get_chat_member.assert_not_awaited()
        assert await send(4, text="转账 VIP攻略") == []
        role.status = "left"
        assert await send(5, text="VIP攻略") == []
        async with sessionmaker.begin() as s:
            s.add(PointsGroup(chat_id=GROUP_ID, enabled_at=now - timedelta(days=1)))
        assert await send(6, text="活跃记录") == []
        async with sessionmaker() as s:
            assert await s.get(GroupSpeech, (GROUP_ID, actor.id)) is None
        role.status = "member"
        assert await send(7, text="正常活动") == []
        bot.get_chat_member.reset_mock()
        assert await send(8, text="连续发言") == []
        bot.get_chat_member.assert_not_awaited()
        transport.side_effect = TimeoutError
        await send(9, text="VIP攻略")
        assert scheduler._scheduler.get_jobs() == []
        async with sessionmaker() as s:
            assert await s.get(GroupSpeech, (GROUP_ID, actor.id)) is not None


async def test_membership_shares_pending_checks_and_honors_telegram_retry_after(monkeypatch):
    now = 100.0
    monkeypatch.setattr("bot.service_scope.monotonic", lambda: now)
    started, finish = asyncio.Event(), asyncio.Event()
    async with Bot("777000:fake-token") as bot:
        async def delayed(chat, uid):
            started.set()
            await finish.wait()
            return SimpleNamespace(status="member")

        bot.get_chat_member = AsyncMock(side_effect=delayed)
        first = asyncio.create_task(member_access(bot, 41))
        await asyncio.wait_for(started.wait(), 2)
        others = [asyncio.create_task(member_access(bot, 41)) for _ in range(4)]
        await asyncio.sleep(0)
        finish.set()
        assert all(await asyncio.gather(first, *others))
        bot.get_chat_member.assert_awaited_once_with(GROUP_ID, 41)
        method = GetChatMember(chat_id=GROUP_ID, user_id=41)
        bot.get_chat_member.side_effect = [TelegramRetryAfter(method, "slow down", 10), SimpleNamespace(status="left")]
        assert not await member_access(bot, 41)
        assert not await member_access(bot, 42)
        assert bot.get_chat_member.await_count == 2
        now += 10
        assert not await member_access(bot, 42)
        assert bot.get_chat_member.await_count == 3


async def test_membership_failure_does_not_consume_wallet_cooldown(sessionmaker):
    actor = User(id=45, is_bot=False, first_name="群友")
    group = Chat(id=GROUP_ID, type="supergroup")
    msg = Message(chat=group, message_id=1, date=datetime.now(UTC), from_user=actor, text="积分")
    async with Bot("777000:fake-token") as bot:
        dp = build_dispatcher(bot)
        dp["scheduler"] = GiveawayScheduler(bot)
        bot.get_chat_member = AsyncMock(side_effect=[TimeoutError, SimpleNamespace(status="member")])
        transport = bot.session.make_request = AsyncMock(return_value=msg)
        for i in (1, 2, 3):
            await dp.feed_update(bot, Update(update_id=i, message=msg.model_copy(update={"message_id": i})))
        assert bot.get_chat_member.await_count == 2
        sent, = [c.args[1] for c in transport.await_args_list if isinstance(c.args[1], SendMessage)]
        assert sent.reply_parameters.message_id == 2 and "当前可用积分" in sent.text
