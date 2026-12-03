import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from bot.handlers.points import build_points_router
from bot.handlers.wallet_queries import WalletQueries
from bot.services import points
from bot.services.scheduler import GiveawayScheduler


async def test_balance_limit_is_shared_by_chat_command_text_button_and_shop(sessionmaker, monkeypatch):
    now = 100.0
    monkeypatch.setattr("bot.handlers.wallet_queries.monotonic", lambda: now)
    reader = AsyncMock(wraps=points.wallet_summaries)
    monkeypatch.setattr(points, "wallet_summaries", reader)
    shop_balance = AsyncMock(wraps=points.balance)
    monkeypatch.setattr(points, "balance", shop_balance)
    user = User(id=711, first_name="甲", is_bot=False)
    other = User(id=712, first_name="乙", is_bot=False)
    group = Chat(id=-50000, type="supergroup")
    private = Chat(id=user.id, type="private")
    async with Bot("777000:fake-token") as bot:
        dp = Dispatcher(scheduler=GiveawayScheduler(bot))
        dp.include_router(build_points_router())
        post = Message(chat=private, date=datetime.now(UTC), message_id=33)
        bot.session.make_request = calls = AsyncMock(return_value=post)

        async def message(i, text, chat, actor=user):
            msg = Message(chat=chat, from_user=actor, date=post.date, message_id=i, text=text)
            await dp.feed_update(bot, Update(update_id=i, message=msg))

        async def tap(i, data):
            cq = CallbackQuery(id=str(i), data=data, from_user=user, chat_instance="test", message=post)
            await dp.feed_update(bot, Update(update_id=i, callback_query=cq))

        await message(1, "积分", group)
        await asyncio.gather(message(2, "/points", private), message(3, "积分", private),
                             tap(4, "pts:wallet"), message(5, "积分", group, other))
        assert reader.await_count == 2
        methods = [c.args[1] for c in calls.await_args_list]
        assert sum(isinstance(m, SendMessage) and "秒后再" in m.text for m in methods) == 1
        assert any(isinstance(m, AnswerCallbackQuery) and "45 秒" in m.text for m in methods)
        await message(6, "/redeem", private)
        preview = calls.await_args.args[1]
        assert preview.reply_markup and "可用积分" not in preview.text
        sent_count = calls.await_count
        await message(11, "/redeem", private)
        assert calls.await_count == sent_count
        shop_balance.assert_not_awaited()
        now = 144.999
        await tap(7, "pts:wallet")
        assert "1 秒" in calls.await_args.args[1].text and reader.await_count == 2
        now = 145.0
        await tap(8, "pts:wallet")
        assert "今日签到" in calls.await_args.args[1].text and reader.await_count == 3
        now += 45
        await tap(9, "pts:shop")
        shop_balance.assert_awaited_once()
        await message(10, "/points", private)
        assert "45 秒" in calls.await_args.args[1].text and reader.await_count == 3


async def test_group_queries_batch_by_topic_and_only_report_public_balances(sessionmaker, monkeypatch):
    queries = WalletQueries()
    reader = AsyncMock(wraps=points.wallet_summaries)
    monkeypatch.setattr(points, "wallet_summaries", reader)
    group = Chat(id=-50000, type="supergroup", is_forum=True)
    async with Bot("777000:fake-token") as bot:
        base = Message(chat=group, date=datetime.now(UTC), message_id=1)
        bot.session.make_request = calls = AsyncMock(return_value=base)
        scheduler = GiveawayScheduler(bot)
        requests = []
        for uid in range(1, 37):
            topic = 100 if uid <= 32 else 200
            user = User(id=uid, first_name=f"<昵称{uid}>", is_bot=False)
            msg = base.model_copy(update=dict(from_user=user, message_id=uid + 200,
                                              is_topic_message=True, message_thread_id=topic)).as_(bot)
            requests.append(queries.reply_in_group(msg, scheduler))
        await asyncio.gather(*requests)
        assert calls.await_count == reader.await_count == 3
        posts = [c.args[1] for c in calls.await_args_list]
        for uid in range(1, 37):
            (post,) = [m for m in posts if f"&lt;昵称{uid}&gt;" in m.text]
            assert post.message_thread_id == (100 if uid <= 32 else 200)
        assert sum(m.text.count("当前可用积分") for m in posts) == 36
        assert all("今日签到" not in m.text for m in posts)


async def test_waiting_writers_leave_database_connections_for_queries(sessionmaker):
    started = asyncio.Event()
    queued = 0

    async def writer():
        nonlocal queued
        queued += 1
        if queued == 25:
            started.set()
        async with points.write():
            pass

    tasks = []
    try:
        async with points.write() as session:
            await points.change(session, 444, 100, "uncommitted", "测试")
            tasks = [asyncio.create_task(writer()) for _ in range(25)]
            await asyncio.wait_for(started.wait(), 2)
            async with asyncio.timeout(2), sessionmaker() as reader:
                assert await points.balance(reader, 444) == 0
        await asyncio.wait_for(asyncio.gather(*tasks), 5)
        async with sessionmaker() as session:
            assert await points.balance(session, 444) == 100
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_delayed_group_balance_is_delivered_without_a_second_wallet_read(sessionmaker, monkeypatch):
    group = Chat(id=-50000, type="supergroup")
    reader = AsyncMock(wraps=points.wallet_summaries)
    monkeypatch.setattr(points, "wallet_summaries", reader)
    async with Bot("777000:fake-token") as bot:
        msg = Message(chat=group, date=datetime.now(UTC), message_id=7,
                      from_user=User(id=100, is_bot=False, first_name="群友")).as_(bot)
        bot.session.make_request = calls = AsyncMock(side_effect=[
            TelegramRetryAfter(SendMessage(chat_id=group.id, text="余额"), "Busy", retry_after=3),
            msg.model_copy(update={"message_id": 17}),
        ])
        scheduler = GiveawayScheduler(bot)
        await WalletQueries().reply_in_group(msg, scheduler)
        retry, = scheduler._scheduler.get_jobs()
        await retry.func(**retry.kwargs)
        reader.assert_awaited_once()
        sent = calls.await_args.args[1]
        assert "延后送达" in sent.text and sent.reply_parameters.allow_sending_without_reply
        assert any(job.id == f"group-message:{group.id}:17" for job in scheduler._scheduler.get_jobs())
