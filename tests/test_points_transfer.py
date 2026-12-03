import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import DeleteMessage, GetChatMember, SendMessage
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import select

from bot.db.models import PointsEntry
from bot.db.repo import add_admin
from bot.handlers import build_router
from bot.services import points
from bot.services.scheduler import GiveawayScheduler

_GROUP = Chat(id=-100284001, type="supergroup")
_ADMIN = User(id=72801, is_bot=False, first_name="值班管理员")
_RECIPIENT = User(id=72802, is_bot=False, first_name="群友小河")


@pytest_asyncio.fixture
async def transfer_bot(sessionmaker):
    async with points.write() as session:
        await points.change(session, _ADMIN.id, 100, "opening-balance", "初始积分")

    async with Bot("777000:fake-token") as bot:
        scheduler = GiveawayScheduler(bot)
        dispatcher = Dispatcher(scheduler=scheduler)
        dispatcher.include_router(build_router())

        async def send(*, role="administrator", text="转账 2.5", message_id=8, update_id=1, fail_dm=False):
            now = datetime.now(UTC)
            target = Message(message_id=7, date=now, chat=_GROUP, from_user=_RECIPIENT, text="消息")
            message = Message(
                message_id=message_id, date=now, chat=_GROUP, from_user=_ADMIN,
                text=text, reply_to_message=target,
            )

            async def telegram(_bot, method, timeout=None):
                if isinstance(method, GetChatMember):
                    assert method.chat_id == _GROUP.id
                    return SimpleNamespace(status=role if method.user_id == _ADMIN.id else "member")
                if isinstance(method, DeleteMessage):
                    assert method.chat_id == _GROUP.id
                    return True
                assert isinstance(method, SendMessage)
                if method.chat_id == _RECIPIENT.id:
                    if fail_dm:
                        raise TelegramForbiddenError(method, "Forbidden: bot was blocked by the user")
                    chat = Chat(id=_RECIPIENT.id, type="private")
                else:
                    assert method.chat_id == _GROUP.id
                    chat = _GROUP
                return Message(message_id=9, date=now, chat=chat)

            bot.session.make_request = requests = AsyncMock(side_effect=telegram)
            await dispatcher.feed_update(bot, Update(update_id=update_id, message=message))
            assert scheduler._scheduler.get_jobs() == []
            return [call.args[1] for call in requests.await_args_list]

        yield send


@pytest.mark.parametrize("role", ["administrator", "creator"])
async def test_reply_deduction_requires_group_admin_and_only_debits_once(sessionmaker, transfer_bot, role):
    await transfer_bot(text="转账 5", message_id=10)
    for text, actor in (("扣除 1", "member"), ("扣除 6", role), ("扣除 -1", role)):
        await transfer_bot(text=text, role=actor, message_id=11)
    calls = await transfer_bot(text="扣除 2.5 积分", role=role, message_id=12)
    assert any(isinstance(m, SendMessage) and "剩余 2.5 分" in m.text for m in calls)
    await transfer_bot(text="扣除 2.5 积分", role=role, message_id=12, update_id=2)
    async with sessionmaker() as session:
        assert await points.balance(session, _ADMIN.id) == 50
        assert await points.balance(session, _RECIPIENT.id) == 25
        entry = await session.get(PointsEntry, f"deduct:{_GROUP.id}:12")
        assert entry.units == -25 and str(_ADMIN.id) in entry.reason


@pytest.mark.parametrize("role", ["administrator", "creator"])
async def test_group_admin_transfer_only_once_and_sends_persistent_notices(sessionmaker, transfer_bot, role):
    calls = await transfer_bot(role=role)
    assert any(isinstance(call, GetChatMember) and call.user_id == _ADMIN.id for call in calls)
    notices = {call.chat_id: call for call in calls if isinstance(call, SendMessage)}
    assert sum(isinstance(call, SendMessage) for call in calls) == len(notices) == 2
    assert notices.keys() == {_GROUP.id, _RECIPIENT.id}
    for notice in notices.values():
        assert all(part in notice.text for part in (_ADMIN.first_name, "转账", "2.5", "/redeem", "谷歌账户"))
    assert notices[_GROUP.id].reply_parameters.message_id == 7
    assert notices[_GROUP.id].reply_parameters.allow_sending_without_reply is True
    assert any(
        isinstance(call, DeleteMessage) and (call.chat_id, call.message_id) == (_GROUP.id, 8)
        for call in calls
    )

    duplicate = await transfer_bot(role=role, update_id=2)
    assert not any(isinstance(call, SendMessage) for call in duplicate)
    async with sessionmaker() as session:
        assert await points.balance(session, _ADMIN.id) == 75
        assert await points.balance(session, _RECIPIENT.id) == 25
        entries = (await session.scalars(select(PointsEntry).order_by(PointsEntry.units))).all()
        assert [(entry.user_id, entry.units) for entry in entries] == [
            (_ADMIN.id, -25), (_RECIPIENT.id, 25), (_ADMIN.id, 100),
        ]


async def test_bot_admin_without_telegram_group_permission_cannot_transfer(sessionmaker, transfer_bot):
    async with sessionmaker.begin() as session:
        await add_admin(session, _ADMIN.id)

    calls = await transfer_bot(role="member")
    assert not any(isinstance(call, SendMessage) and call.chat_id == _RECIPIENT.id for call in calls)
    async with sessionmaker() as session:
        assert await points.balance(session, _ADMIN.id) == 100
        assert await points.balance(session, _RECIPIENT.id) == 0
        assert len((await session.scalars(select(PointsEntry))).all()) == 1


async def test_transfer_rejects_amount_exceeding_balance_without_partial_posting(sessionmaker, transfer_bot):
    calls = await transfer_bot(text="转账 10.1")
    assert not any(isinstance(call, SendMessage) and call.chat_id == _RECIPIENT.id for call in calls)
    async with sessionmaker() as session:
        assert await points.balance(session, _ADMIN.id) == 100
        assert await points.balance(session, _RECIPIENT.id) == 0
        assert len((await session.scalars(select(PointsEntry))).all()) == 1
    valid = await transfer_bot(text="转账 5", message_id=10, update_id=2)
    assert any(isinstance(call, SendMessage) and call.chat_id == _RECIPIENT.id for call in valid)


async def test_transfer_still_posts_to_group_if_private_notice_is_blocked(sessionmaker, transfer_bot):
    calls = await transfer_bot(fail_dm=True)
    notices = [call for call in calls if isinstance(call, SendMessage)]
    assert [notice.chat_id for notice in notices] == [_RECIPIENT.id, _GROUP.id]
    assert "转账" in notices[-1].text and "/redeem" in notices[-1].text
    async with sessionmaker() as session:
        assert await points.balance(session, _ADMIN.id) == 75
        assert await points.balance(session, _RECIPIENT.id) == 25


async def test_three_admins_can_pay_the_same_user_once_each(sessionmaker):
    admins = (11, 12, 13)
    async with points.write() as session:
        for uid in admins:
            await points.change(session, uid, 50, f"opening:{uid}", "测试")
    assert all(await asyncio.gather(*(points.transfer(-1, uid, uid, 25, 10) for uid in admins)))
    with pytest.raises(points.RuleError, match="今天已经给这位用户转过账"):
        await points.transfer(-1, 40, 11, 25, 5)
    assert await points.transfer(-1, 11, 11, 25, 10) is False
    assert await points.transfer(-1, 41, 11, 26, 10) is True
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (*admins, 25, 26)] == [30, 40, 40, 30, 10]


async def test_simultaneous_commands_from_one_admin_only_debit_once(sessionmaker):
    async with points.write() as session:
        await points.change(session, 11, 50, "opening:11", "测试")
    outcomes = await asyncio.gather(
        points.transfer(-1, 1, 11, 25, 10), points.transfer(-1, 2, 11, 25, 10), return_exceptions=True,
    )
    assert outcomes.count(True) == 1 and sum(isinstance(r, points.RuleError) for r in outcomes) == 1
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (11, 25)] == [40, 10]


async def test_replay_of_existing_incoming_receipt_cannot_debit_again(sessionmaker):
    async with points.write() as session:
        await points.change(session, 11, 50, "opening:11", "测试")
        await points.change(session, 25, 10, "transfer:-1:7:in", "积分转入")
    assert await points.transfer(-1, 7, 11, 25, 10) is False
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (11, 25)] == [50, 10]


async def test_existing_receipts_count_for_the_original_admin_until_beijing_midnight(sessionmaker, monkeypatch):
    now = datetime(2026, 12, 2, 15, 59, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(points, "datetime", Clock)
    async with points.write() as session:
        for sender in (11, 12):
            await points.change(session, sender, 50, f"opening:{sender}", "测试")
        await points.change(session, 11, -10, "transfer:-1:333:out", "积分转出", created_at=now)
        await points.change(session, 25, 10, "transfer:-1:333:in", "积分转入", created_at=now)
    with pytest.raises(points.RuleError, match="今天已经给这位用户转过账"):
        await points.transfer(-1, 334, 11, 25, 10)
    assert await points.transfer(-1, 335, 12, 25, 10)
    now += timedelta(minutes=1)
    assert await points.transfer(-1, 333, 11, 25, 10) is False  # yesterday's command replayed
    assert await points.transfer(-1, 336, 11, 25, 10)
    assert await points.transfer(-1, 337, 12, 25, 10)
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (11, 12, 25)] == [30, 30, 40]
