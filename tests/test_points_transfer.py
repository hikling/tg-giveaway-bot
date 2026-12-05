import asyncio
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageText,
    GetChatMember,
    SendMessage,
    SendPhoto,
)
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy import select

from bot.db.base import get_engine, get_sessionmaker, init_db
from bot.db.models import PendingTipReceipt, PointsEntry, ScheduledGroupDeletion
from bot.db.repo import add_admin
from bot.main import build_dispatcher
from bot.service_scope import GROUP_ID
from bot.services import points, tip_receipts
from bot.services.scheduler import GiveawayScheduler

_GROUP = Chat(id=GROUP_ID, type="supergroup")
_ADMIN = User(id=72801, is_bot=False, first_name="值班管理员")
_RECIPIENT = User(id=72802, is_bot=False, first_name="群友小河")
_OTHER_ADMIN = User(id=72803, is_bot=False, first_name="另一位管理员")


@pytest_asyncio.fixture
async def transfer_bot(sessionmaker):
    async with points.write() as session:
        await points.change(session, _ADMIN.id, 100, "opening-balance", "初始积分")

    async with Bot("777000:fake-token") as bot:
        scheduler = GiveawayScheduler(bot)
        dispatcher = build_dispatcher(bot)
        dispatcher["scheduler"] = scheduler
        message_ids = count(100)
        posts = {}
        bot_user = User(id=bot.id, is_bot=True, first_name="测试机器人")
        target = Message(message_id=7, date=datetime.now(UTC), chat=_GROUP, from_user=_RECIPIENT, text="消息")

        async def feed(update, actor, role, fail_dm, recipient_role="member"):
            async def telegram(_bot, method, timeout=None):
                if isinstance(method, GetChatMember):
                    assert method.chat_id == _GROUP.id
                    return SimpleNamespace(status=role if method.user_id == actor.id else recipient_role)
                if isinstance(method, (AnswerCallbackQuery, DeleteMessage, EditMessageText)):
                    return True
                assert isinstance(method, (SendMessage, SendPhoto))
                if method.chat_id == _RECIPIENT.id:
                    if fail_dm:
                        raise TelegramForbiddenError(method, "Forbidden: bot was blocked by the user")
                    chat = Chat(id=_RECIPIENT.id, type="private")
                else:
                    assert method.chat_id == _GROUP.id
                    chat = _GROUP
                post = Message(message_id=next(message_ids), date=datetime.now(UTC), chat=chat,
                               from_user=bot_user, reply_markup=method.reply_markup,
                               text=method.text if isinstance(method, SendMessage) else None,
                               caption=method.caption if isinstance(method, SendPhoto) else None)
                if method.reply_markup is not None:
                    posts[id(method)] = post
                return post

            bot.session.make_request = requests = AsyncMock(side_effect=telegram)
            await dispatcher.feed_update(bot, update)
            assert scheduler._scheduler.get_jobs() == []
            return [call.args[1] for call in requests.await_args_list]

        async def send(*, role="administrator", text="转账 2.5", message_id=8, update_id=1,
                       fail_dm=False, recipient_role="member", topic=None):
            message = Message(message_id=message_id, date=datetime.now(UTC), chat=_GROUP, from_user=_ADMIN,
                              text=text, reply_to_message=target, message_thread_id=topic, is_topic_message=bool(topic))
            return await feed(Update(update_id=update_id, message=message), _ADMIN, role, fail_dm, recipient_role)

        async def press(prompt, label, *, actor=_ADMIN, role="administrator", fail_dm=False):
            button = next(b for row in prompt.reply_markup.inline_keyboard for b in row if b.text == label)
            query_id = next(message_ids)
            callback = CallbackQuery(id=str(query_id), from_user=actor, chat_instance="test-group",
                                     data=button.callback_data, message=posts[id(prompt)])
            return await feed(Update(update_id=query_id, callback_query=callback), actor, role, fail_dm)

        send.press = press
        send.feed = feed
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


@pytest.mark.parametrize("chat,anonymous", [
    (Chat(id=_ADMIN.id, type="private"), False),
    (Chat(id=-987654, type="supergroup"), False),
    (_GROUP, True),
])
async def test_transfer_requires_personal_command_in_service_group(sessionmaker, transfer_bot, chat, anonymous):
    now = datetime.now(UTC)
    original = Message(message_id=7, date=now, chat=chat, from_user=_RECIPIENT, text="消息")
    command = Message(message_id=8, date=now, chat=chat, from_user=_ADMIN, text="转账 2.5",
                      reply_to_message=original, sender_chat=chat if anonymous else None)
    calls = await transfer_bot.feed(Update(update_id=1, message=command), _ADMIN, "administrator", False)
    assert not any(isinstance(call, SendMessage) for call in calls)
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (_ADMIN.id, _RECIPIENT.id)] == [100, 0]


async def test_transfer_still_posts_to_group_if_private_notice_is_blocked(sessionmaker, transfer_bot):
    calls = await transfer_bot(fail_dm=True)
    notices = [call for call in calls if isinstance(call, SendMessage)]
    assert [notice.chat_id for notice in notices] == [_RECIPIENT.id, _GROUP.id]
    assert "转账" in notices[-1].text and "/redeem" in notices[-1].text
    async with sessionmaker() as session:
        assert await points.balance(session, _ADMIN.id) == 75
        assert await points.balance(session, _RECIPIENT.id) == 25


def _prompt(calls, completed):
    prompt, = [m for m in calls if isinstance(m, SendMessage) and m.reply_markup is not None]
    assert prompt.chat_id == _GROUP.id
    assert f"今天已给该用户转账{completed}次，是否再次转账" in prompt.text.replace(" ", "")
    assert [b.text for row in prompt.reply_markup.inline_keyboard for b in row] == ["确认", "取消"]
    return prompt


async def test_repeat_transfer_requires_owner_and_counts_only_successful_payments(sessionmaker, transfer_bot):
    direct = await transfer_bot()
    assert not any(m.reply_markup for m in direct if isinstance(m, SendMessage))
    pending = _prompt(await transfer_bot(message_id=9), 1)
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (_ADMIN.id, _RECIPIENT.id)] == [75, 25]
    for actor, role in ((_RECIPIENT, "member"), (_OTHER_ADMIN, "administrator")):
        for action in ("确认", "取消"):
            calls = await transfer_bot.press(pending, action, actor=actor, role=role)
            assert any(isinstance(call, AnswerCallbackQuery) for call in calls)
            assert not any(isinstance(call, (EditMessageText, DeleteMessage, SendMessage)) for call in calls)
    approved = await transfer_bot.press(pending, "确认", fail_dm=True)
    assert any(isinstance(call, SendMessage) and call.chat_id == _RECIPIENT.id for call in approved)
    assert any(isinstance(call, EditMessageText) and not call.reply_markup and "/redeem" in call.text
               for call in approved)
    duplicate = await transfer_bot.press(pending, "确认")
    assert not any(isinstance(call, SendMessage) and call.chat_id == _RECIPIENT.id for call in duplicate)
    third = _prompt(await transfer_bot(message_id=10), 2)
    canceled = await transfer_bot.press(third, "取消")
    assert any(isinstance(call, EditMessageText) and "取消" in call.text and not call.reply_markup for call in canceled)
    await transfer_bot.press(third, "确认")
    next_payment = _prompt(await transfer_bot(message_id=11), 2)
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (_ADMIN.id, _RECIPIENT.id)] == [50, 50]
    await transfer_bot.press(next_payment, "确认")
    fourth = _prompt(await transfer_bot(message_id=12), 3)
    await transfer_bot.press(fourth, "确认")
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (_ADMIN.id, _RECIPIENT.id)] == [0, 100]


async def test_confirm_rechecks_current_admin_role_and_balance(sessionmaker, transfer_bot):
    await transfer_bot()
    second = _prompt(await transfer_bot(message_id=9), 1)
    for label in ("确认", "取消"):
        denied = await transfer_bot.press(second, label, role="member")
        assert any(isinstance(call, AnswerCallbackQuery) and "当前不是本群管理员" in call.text for call in denied)
        assert not any(isinstance(call, (SendMessage, EditMessageText)) for call in denied)
    third = _prompt(await transfer_bot(message_id=10), 1)
    async with points.write() as session:
        assert await points.balance(session, _RECIPIENT.id) == 25
        await points.change(session, _ADMIN.id, -75, "spent", "测试")
    await transfer_bot.press(third, "确认")
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (_ADMIN.id, _RECIPIENT.id)] == [0, 25]


async def test_delivered_button_can_recover_if_its_binding_was_interrupted(transfer_bot, sessionmaker, monkeypatch):
    await transfer_bot()
    with monkeypatch.context() as patch:
        patch.setattr(points, "bind_transfer_prompt", AsyncMock(return_value=True))
        prompt = _prompt(await transfer_bot(message_id=9), 1)
    with pytest.raises(points.RuleError, match="原确认消息"):
        await points.decide_transfer(GROUP_ID, 9, _ADMIN.id, 999, confirmed=True)
    approved = await transfer_bot.press(prompt, "确认")
    receipt, = [m for m in approved if isinstance(m, EditMessageText)]
    assert await points.bind_transfer_prompt(GROUP_ID, 9, receipt.message_id)
    assert not await points.bind_transfer_prompt(GROUP_ID, 9, 999)
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (_ADMIN.id, _RECIPIENT.id)] == [50, 50]


async def test_ordinary_member_can_tip_only_within_current_balance(transfer_bot, sessionmaker):
    calls = await transfer_bot(text="打赏 1", role="member", topic=6)
    assert [m.user_id for m in calls if isinstance(m, GetChatMember)] == [_ADMIN.id, _RECIPIENT.id]
    receipt, = [m for m in calls if isinstance(m, (SendPhoto, SendMessage))]
    assert isinstance(receipt, SendPhoto) and receipt.message_thread_id == 6
    assert receipt.chat_id == GROUP_ID and "1 积分，已到账" in receipt.caption
    assert receipt.reply_parameters.message_id == 7 and receipt.reply_parameters.allow_sending_without_reply
    assert [(m.chat_id, m.message_id) for m in calls if isinstance(m, DeleteMessage)] == [(GROUP_ID, 8)]
    assert next(i for i, call in enumerate(calls) if isinstance(call, DeleteMessage)) < calls.index(receipt)
    replay = await transfer_bot(text="打赏 1", role="member", update_id=2)
    assert not any(isinstance(m, (SendMessage, SendPhoto)) for m in replay)
    refused = await transfer_bot(text="打赏 2", role="member", message_id=9)
    assert any(isinstance(m, SendMessage) and "0.9 分" in m.text for m in refused)
    absent = await transfer_bot(text="打赏 0.5", role="left", message_id=10)
    assert not any(isinstance(m, SendMessage) for m in absent)
    departed = await transfer_bot(text="打赏 0.5", role="member", recipient_role="left", message_id=11)
    assert any(isinstance(m, SendMessage) and "仍在群里" in m.text for m in departed)
    async with sessionmaker() as s:
        assert [await points.balance(s, uid) for uid in (_ADMIN.id, _RECIPIENT.id)] == [90, 10]


@pytest.mark.parametrize("admin_role", ["creator", "administrator"])
async def test_tip_command_uses_current_group_roles(transfer_bot, sessionmaker, admin_role):
    for mid, sender_role, recipient_role, amount in (
        (8, admin_role, "member", "2"),
        (9, "member", "member", "0.1"),
        (10, "member", "member", "0.1"),
        (11, admin_role, "member", "2"),
        (12, "member", admin_role, "0.1"),
    ):
        calls = await transfer_bot(text=f"打赏 {amount}", role=sender_role,
                                   recipient_role=recipient_role, message_id=mid, update_id=mid)
        assert any(isinstance(call, SendPhoto) and "已到账" in call.caption for call in calls)
    refused = await transfer_bot(text="打赏 0.1", role="member", message_id=13, update_id=13)
    assert any(isinstance(call, SendMessage) and "2 次" in call.text for call in refused)
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (_ADMIN.id, _RECIPIENT.id)] == [57, 43]


async def test_paid_tip_survives_rate_limit_and_concurrent_delivery_retry(sessionmaker):
    key = (GROUP_ID, 8)
    async with points.write() as session:
        await points.change(session, _ADMIN.id, 100, "initial", "测试")
    receipt = PendingTipReceipt(chat_id=GROUP_ID, command_id=8, reply_to_id=7, message_thread_id=6, caption="到账")
    assert await points.tip(*key, _ADMIN.id, _RECIPIENT.id, 20, receipt=receipt, sender_is_admin=True)
    async with sessionmaker() as session:
        assert await session.get(ScheduledGroupDeletion, key) is not None
    limited = TelegramRetryAfter(SendPhoto(chat_id=GROUP_ID, photo="photo"), "busy", 60)
    bot = SimpleNamespace(id=73, send_photo=AsyncMock(side_effect=[limited, SimpleNamespace(photo=[])]),
                          delete_message=AsyncMock())
    scheduler = GiveawayScheduler(bot)
    await tip_receipts.deliver(bot, scheduler, *key)
    await tip_receipts.retry_due(bot, scheduler)
    bot.send_photo.assert_awaited_once()
    bot.delete_message.assert_awaited_once_with(chat_id=GROUP_ID, message_id=8)
    async with sessionmaker.begin() as session:
        pending = await session.get(PendingTipReceipt, key)
        assert pending.retry_at >= datetime.now(UTC) + timedelta(seconds=55)
        pending.retry_at = datetime.now(UTC) - timedelta(seconds=1)
    await asyncio.gather(tip_receipts.retry_due(bot, scheduler), tip_receipts.retry_due(bot, scheduler))
    assert bot.send_photo.await_count == 2
    bot.delete_message.assert_awaited_once_with(chat_id=GROUP_ID, message_id=8)
    assert not await points.tip(*key, _ADMIN.id, _RECIPIENT.id, 20)
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (_ADMIN.id, _RECIPIENT.id)] == [80, 20]
        assert await session.get(PendingTipReceipt, key) is None
        assert await session.get(ScheduledGroupDeletion, key) is None


@pytest.mark.parametrize("reason", ["kicked", "missing", "late"])
async def test_tip_receipt_stops_for_unreachable_chat_or_after_deadline(sessionmaker, reason):
    key = (GROUP_ID, 8)
    async with points.write() as session:
        await points.change(session, _ADMIN.id, 100, "initial", "测试")
    receipt = PendingTipReceipt(chat_id=GROUP_ID, command_id=8, reply_to_id=7, caption="已到账")
    await points.tip(*key, _ADMIN.id, _RECIPIENT.id, 20, receipt=receipt, sender_is_admin=True)
    method = SendPhoto(chat_id=GROUP_ID, photo="photo")
    error = {
        "kicked": TelegramForbiddenError(method, "Forbidden: bot was kicked from the supergroup chat"),
        "missing": TelegramBadRequest(method, "Bad Request: chat not found"),
        "late": TelegramRetryAfter(method, "busy", 3 * 86400),
    }[reason]
    bot = SimpleNamespace(id=73, send_photo=AsyncMock(side_effect=error), delete_message=AsyncMock())
    scheduler = GiveawayScheduler(bot)
    await tip_receipts.retry_due(bot, scheduler)
    bot.delete_message.assert_awaited_once_with(chat_id=GROUP_ID, message_id=8)
    if reason == "late":
        async with sessionmaker.begin() as session:
            pending = await session.get(PendingTipReceipt, key)
            entry = await session.get(PointsEntry, f"tip:{GROUP_ID}:8:out")
            assert pending.retry_at == entry.created_at + timedelta(hours=48)
            entry.created_at -= timedelta(days=3)
            pending.retry_at = datetime.now(UTC) - timedelta(seconds=1)
    await tip_receipts.retry_due(bot, scheduler)
    bot.send_photo.assert_awaited_once()
    async with sessionmaker() as session:
        assert await session.get(PendingTipReceipt, key) is None
        assert [await points.balance(session, uid) for uid in (_ADMIN.id, _RECIPIENT.id)] == [80, 20]


async def test_concurrent_tips_count_receipts_across_senders_and_reset_at_beijing_midnight(sessionmaker, monkeypatch):
    before = datetime(2026, 12, 3, 15, 59, tzinfo=UTC)
    clock = before

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz)

    monkeypatch.setattr(points, "datetime", Clock)
    async with points.write() as s:
        for uid in range(20, 40):
            await points.change(s, uid, 53, f"seed:{uid}", "初始积分")
    with pytest.raises(points.RuleError, match="10%"):
        await points.tip(GROUP_ID, 1, 20, 99, 6)
    with pytest.raises(points.RuleError, match="其他"):
        await points.tip(GROUP_ID, 1, 20, 20, 10)
    results = await asyncio.gather(*(points.tip(GROUP_ID, uid, uid, 99, 5) for uid in range(20, 40)),
                                   return_exceptions=True)
    assert results.count(True) == 2
    assert sum(isinstance(r, points.RuleError) and "2 次" in str(r) for r in results) == 18
    first = 20 + results.index(True)
    assert await points.tip(GROUP_ID, first, first, 99, 5) is False
    async with sessionmaker() as s:
        assert await points.balance(s, 99) == 10
        assert sum([await points.balance(s, uid) for uid in range(20, 40)]) == 1050
    clock = before + timedelta(minutes=1)
    assert await points.tip(GROUP_ID, 100, first, 99, 4)
    assert await points.tip(GROUP_ID, first, first, 99, 5) is False


async def test_same_sender_concurrent_tips_recheck_balance_and_large_tips(sessionmaker):
    units = points.parse_units("20000", for_tip=True)
    assert units == 200000
    async with points.write() as s:
        await points.change(s, 11, 10 * units, "seed", "初始积分")
    results = await asyncio.gather(points.tip(GROUP_ID, 1, 11, 21, units),
                                   points.tip(GROUP_ID, 2, 11, 22, units), return_exceptions=True)
    assert results.count(True) == 1
    assert sum(isinstance(r, points.RuleError) for r in results) == 1
    async with sessionmaker() as s:
        assert await points.balance(s, 11) == 9 * units
        assert await points.balance(s, 21) + await points.balance(s, 22) == units


async def test_concurrent_confirm_and_cancel_commit_only_one_decision(sessionmaker):
    async with points.write() as session:
        await points.change(session, 11, 50, "funds", "测试")
    assert await points.transfer(-1, 1, 11, 25, 10) is True
    await points.transfer(-1, 2, 11, 25, 10)
    assert await points.bind_transfer_prompt(-1, 2, 100)
    approved, canceled = await asyncio.gather(
        points.decide_transfer(-1, 2, 11, 100, confirmed=True),
        points.decide_transfer(-1, 2, 11, 100, confirmed=False),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, points.RuleError) for outcome in (approved, canceled)) == 1
    posted = isinstance(approved, points.TransferPrompt)
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (11, 25)] == ([30, 20] if posted else [40, 10])
        for side in ("in", "out"):
            entry = await session.get(PointsEntry, f"transfer:-1:2:{side}")
            assert (entry is not None) == posted


async def test_each_admin_and_recipient_has_a_separate_first_payment(sessionmaker):
    admins = (11, 12, 13)
    async with points.write() as session:
        for uid in admins:
            await points.change(session, uid, 50, f"opening:{uid}", "测试")
    assert await asyncio.gather(*(points.transfer(-1, uid, uid, 25, 10) for uid in admins)) == [True] * 3
    pending = await points.transfer(-1, 40, 11, 25, 5)
    assert isinstance(pending, points.TransferPrompt) and pending.completed_today == 1
    assert await points.transfer(-1, 11, 11, 25, 10) is False
    assert await points.transfer(-1, 41, 11, 26, 10) is True
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (*admins, 25, 26)] == [30, 40, 40, 30, 10]


async def test_simultaneous_first_commands_and_replayed_confirmation_after_restart(sessionmaker):
    async with points.write() as session:
        await points.change(session, 11, 50, "opening:11", "测试")
    outcomes = await asyncio.gather(
        points.transfer(-1, 1, 11, 25, 10), points.transfer(-1, 2, 11, 25, 10), return_exceptions=True,
    )
    assert outcomes.count(True) == 1
    pending, = [r for r in outcomes if isinstance(r, points.TransferPrompt)]
    assert pending.completed_today == 1
    assert await points.bind_transfer_prompt(-1, pending.command_id, 100)
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (11, 25)] == [40, 10]
    db_url = get_engine().url.render_as_string()
    await get_engine().dispose()
    await init_db(db_url)
    for chat, actor, prompt_id in ((-2, 11, 100), (-1, 12, 100), (-1, 11, 101)):
        with pytest.raises(points.RuleError):
            await points.decide_transfer(chat, pending.command_id, actor, prompt_id, confirmed=True)
    outcomes = await asyncio.gather(*(
        points.decide_transfer(-1, pending.command_id, 11, 100, confirmed=True) for _ in range(4)
    ), return_exceptions=True)
    assert sum(isinstance(r, points.TransferPrompt) for r in outcomes) == 1
    async with get_sessionmaker()() as session:
        assert [await points.balance(session, uid) for uid in (11, 25)] == [30, 20]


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
    pending = await points.transfer(-1, 334, 11, 25, 10)
    assert pending.completed_today == 1
    assert await points.bind_transfer_prompt(-1, 334, 100)
    assert await points.transfer(-1, 335, 12, 25, 10)
    now += timedelta(minutes=1)
    assert await points.transfer(-1, 333, 11, 25, 10) is False  # yesterday's command replayed
    assert await points.transfer(-1, 336, 11, 25, 10) is True
    assert await points.transfer(-1, 337, 12, 25, 10) is True
    await points.decide_transfer(-1, 334, 11, 100, confirmed=True)
    with pytest.raises(points.RuleError):
        await points.decide_transfer(-1, 334, 11, 100, confirmed=True)
    assert (await points.transfer(-1, 338, 11, 25, 10)).completed_today == 2
    async with sessionmaker() as session:
        assert [await points.balance(session, uid) for uid in (11, 12, 25)] == [20, 30, 50]
