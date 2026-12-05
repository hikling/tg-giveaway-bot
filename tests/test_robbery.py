import asyncio
from datetime import UTC, datetime, timedelta
from itertools import cycle
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import (
    DeleteMessage,
    EditMessageCaption,
    EditMessageText,
    GetChatMember,
    SendMessage,
    SendPhoto,
)
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import func, select

from bot.db.models import PointsEntry, RobberyResult, ScheduledGroupDeletion
from bot.db.repo import ban_user
from bot.i18n import t
from bot.main import build_dispatcher
from bot.service_scope import GROUP_ID
from bot.services import points, robbery
from bot.services.scheduler import GiveawayScheduler

ACTOR = User(id=11, first_name="阿<甲", is_bot=False)
TARGET = User(id=22, first_name="乙&乙", is_bot=False)
GROUP = Chat(id=GROUP_ID, type="supergroup")


async def fund(actor_units=200, target_units=200):
    async with points.write() as s:
        await points.change(s, ACTOR.id, actor_units, "seed-a", "测试初始积分")
        await points.change(s, TARGET.id, target_units, "seed-b", "测试初始积分")


def play(command_id, **kwargs):
    return robbery.play(GROUP_ID, command_id, ACTOR.id, TARGET.id, **kwargs)


def rolls(monkeypatch, outcome, base_index, bonus):
    draws = cycle([(100, outcome), (4, base_index), (100, bonus)])

    def draw(limit):
        expected, value = next(draws)
        assert expected == limit and 0 <= value < limit
        return value

    monkeypatch.setattr(robbery.secrets, "randbelow", draw)


@pytest.mark.parametrize(
    ("outcome", "base_index", "bonus", "success", "double", "amount"),
    [(0, 0, 99, True, False, 10), (64, 1, 4, True, True, 40),
     (64, 3, 5, True, False, 40), (0, 3, 0, True, True, 80),
     (65, 3, 4, False, True, 80), (65, 1, 5, False, False, 20),
     (99, 0, 99, False, False, 10)],
)
async def test_outcome_and_double_boundaries(sessionmaker, monkeypatch, outcome, base_index, bonus, success,
                                             double, amount):
    await fund()
    rolls(monkeypatch, outcome, base_index, bonus)
    result = await play(1, receipt_id=100, actor_name=ACTOR.full_name, target_name=TARGET.full_name)
    assert (result.success, result.doubled, result.units) == (success, double, amount)
    assert "阿&lt;甲" in result.receipt_text and "乙&amp;乙" in result.receipt_text
    assert f"{amount // 10} 积分" in result.receipt_text
    async with sessionmaker() as s:
        sign = 1 if success else -1
        assert await points.balance(s, ACTOR.id) == 200 + sign * amount
        assert await points.balance(s, TARGET.id) == 200 - sign * amount
        assert await s.scalar(select(func.count()).select_from(PointsEntry)) == 4


@pytest.mark.parametrize(("outcome", "actor_units", "target_units", "expected_actor", "expected_target"),
                         [(0, 200, 29, 220, 9), (99, 29, 200, 9, 220)])
async def test_only_available_whole_points_can_be_transferred(sessionmaker, monkeypatch, outcome, actor_units,
                                                               target_units, expected_actor, expected_target):
    await fund(actor_units, target_units)
    rolls(monkeypatch, outcome, 3, 0)
    result = await play(1)
    assert result.doubled and result.units == 20
    async with sessionmaker() as s:
        assert await points.balance(s, ACTOR.id) == expected_actor
        assert await points.balance(s, TARGET.id) == expected_target


@pytest.mark.parametrize(("actor_units", "target_units"), [(9, 200), (200, 9)])
async def test_insufficient_balance_does_not_spend_an_attempt(sessionmaker, actor_units, target_units):
    await fund(actor_units, target_units)
    with pytest.raises(points.RuleError, match="1 积分"):
        await play(1)
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(RobberyResult)) == 0
        assert await points.balance(s, ACTOR.id) == actor_units
        assert await points.balance(s, TARGET.id) == target_units


async def test_self_and_blacklisted_member_do_not_start_a_game(sessionmaker):
    await fund()
    with pytest.raises(points.RuleError):
        await robbery.play(GROUP_ID, 1, ACTOR.id, ACTOR.id)
    async with points.write() as s:
        await ban_user(s, TARGET.id)
    with pytest.raises(points.RuleError):
        await play(2)
    with pytest.raises(points.RuleError):
        await robbery.play(GROUP_ID, 3, TARGET.id, ACTOR.id)
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(RobberyResult)) == 0


async def test_simultaneous_replay_only_moves_points_once(sessionmaker, monkeypatch):
    await fund()
    rolls(monkeypatch, 64, 3, 5)
    results = await asyncio.gather(*(play(1) for _ in range(12)))
    assert sum(row is None for row in results) == 11
    async with sessionmaker() as s:
        assert await points.balance(s, ACTOR.id) == 240
        assert await points.balance(s, TARGET.id) == 160
        assert await s.scalar(select(func.count()).select_from(RobberyResult)) == 1


@pytest.mark.parametrize("outcome", [64, 65])
async def test_ten_completed_attempts_per_actor_and_beijing_midnight(sessionmaker, monkeypatch, outcome):
    await fund(1000, 1000)
    rolls(monkeypatch, outcome, 0, 99)
    before = datetime(2026, 12, 4, 15, 59, 59, 999999, tzinfo=UTC)
    after = before + timedelta(microseconds=1)
    for i in range(1, 11):
        assert await play(i, now=before - timedelta(seconds=45 * (11 - i)))
    with pytest.raises(points.RuleError, match="10 次"):
        await play(11, now=before)
    assert await robbery.play(GROUP_ID, 22, TARGET.id, ACTOR.id, now=before)
    assert await play(23, now=after)
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(RobberyResult)) == 12
        assert await points.balance(s, ACTOR.id) + await points.balance(s, TARGET.id) == 2000


@pytest.mark.parametrize("outcome", [64, 65])
async def test_target_daily_limit_is_shared_by_attackers_and_resets_at_beijing_midnight(sessionmaker, monkeypatch, outcome):
    await fund(1000, 1000)
    other = 33
    async with points.write() as s:
        await points.change(s, other, 1000, "seed-other", "测试")
    rolls(monkeypatch, outcome, 0, 99)
    midnight = datetime(2026, 12, 4, 16, tzinfo=UTC)
    for i in range(10):
        actor = ACTOR.id if i % 2 else other
        await robbery.play(GROUP_ID, i + 1, actor, TARGET.id, now=midnight - timedelta(minutes=10 - i))
    before = midnight - timedelta(microseconds=1)
    with pytest.raises(points.RuleError, match="对方.*10 次"):
        await play(11, now=before)
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(RobberyResult)) == 10
        assert await s.scalar(select(func.count()).select_from(PointsEntry)) == 23
        assert await points.balance(s, TARGET.id) == (900 if outcome == 64 else 1100)
    # A rejected attempt consumes neither role's cooldown and targeting never consumes the actor quota.
    assert await robbery.play(GROUP_ID, 12, TARGET.id, ACTOR.id, now=before)
    assert await play(13, now=midnight)


async def test_concurrent_attackers_share_the_targets_last_daily_slot(sessionmaker, monkeypatch):
    await fund(1000, 1000)
    challengers = range(40, 46)
    async with points.write() as s:
        for uid in challengers:
            await points.change(s, uid, 100, f"seed-{uid}", "测试")
    rolls(monkeypatch, 64, 0, 99)
    now = datetime(2026, 12, 4, 6, tzinfo=UTC)
    for i in range(9):
        await play(i + 1, now=now - timedelta(minutes=9 - i))
    attempts = await asyncio.gather(*(
        robbery.play(GROUP_ID, 100 + uid, uid, TARGET.id, now=now) for uid in challengers
    ), return_exceptions=True)
    assert sum(isinstance(row, RobberyResult) for row in attempts) == 1
    assert sum(isinstance(exc, points.RuleError) and "10 次" in str(exc) for exc in attempts) == 5
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(RobberyResult)) == 10
        assert await points.balance(s, TARGET.id) == 900


@pytest.mark.parametrize("outcome", [64, 65])
async def test_cooldowns_are_independent_and_survive_midnight(sessionmaker, monkeypatch, outcome):
    await fund()
    async with points.write() as s:
        await points.change(s, 33, 200, "seed-33", "测试")
    rolls(monkeypatch, outcome, 0, 99)
    start = datetime(2026, 12, 4, 15, 59, 58, tzinfo=UTC)
    assert await play(1, now=start)
    # The target can still start a game, and its former attacker can still be targeted.
    assert await robbery.play(GROUP_ID, 2, TARGET.id, ACTOR.id, now=start)
    before_expiry = start + timedelta(seconds=45, microseconds=-1)
    for actor_id, target_id in ((ACTOR.id, 33), (33, TARGET.id)):
        with pytest.raises(points.RuleError, match="1 秒"):
            await robbery.play(GROUP_ID, 3, actor_id, target_id, now=before_expiry)
    assert await play(4, now=start + timedelta(seconds=45))
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(RobberyResult)) == 3
        assert await points.balance(s, 33) == 200


@pytest.mark.parametrize("shared_role", ["actor", "target"])
async def test_concurrent_distinct_commands_cannot_bypass_either_cooldown(sessionmaker, monkeypatch, shared_role):
    await fund()
    others = range(100, 112)
    async with points.write() as s:
        for uid in others:
            await points.change(s, uid, 100, f"seed-{uid}", "测试")
    rolls(monkeypatch, 65, 0, 99)
    now = datetime.now(UTC)
    pairs = [(ACTOR.id, uid) if shared_role == "actor" else (uid, TARGET.id) for uid in others]
    attempts = await asyncio.gather(*(robbery.play(GROUP_ID, 50 + i, a, b, now=now)
                                      for i, (a, b) in enumerate(pairs)), return_exceptions=True)
    assert sum(isinstance(r, RobberyResult) for r in attempts) == 1
    assert sum(isinstance(r, points.RuleError) and "45 秒" in str(r) for r in attempts) == 11
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(RobberyResult)) == 1
        assert await s.scalar(select(func.count()).select_from(PointsEntry).where(PointsEntry.key.like("rob:%"))) == 2


async def test_failed_credit_rolls_back_debit_and_attempt(sessionmaker, monkeypatch):
    await fund()
    rolls(monkeypatch, 1, 0, 90)
    real_change = points.change

    async def interrupt_credit(s, uid, units, *args, **kwargs):
        if units > 0:
            raise RuntimeError("interrupted credit")
        return await real_change(s, uid, units, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(points, "change", interrupt_credit)
        with pytest.raises(RuntimeError, match="interrupted"):
            await play(1)
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(RobberyResult)) == 0
        assert await points.balance(s, ACTOR.id) == await points.balance(s, TARGET.id) == 200
    assert (await play(1)).units == 10


async def test_edit_retry_reuses_the_receipt_without_rerolling(sessionmaker, monkeypatch):
    await fund()
    rolls(monkeypatch, 99, 3, 0)
    row = await play(7, receipt_id=70, actor_name="甲", target_name="乙")
    limited = TelegramRetryAfter(EditMessageText(chat_id=GROUP_ID, message_id=70, text="结果"), "busy", 60)
    bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=[limited, True]))
    scheduler = SimpleNamespace(delete_group_message=AsyncMock(), expire_group_message=AsyncMock())
    await robbery.publish_receipt(bot, row, scheduler)
    await robbery.retry_receipts(bot, scheduler)
    assert bot.edit_message_text.await_count == 1
    async with points.write() as s:
        saved = await s.get(RobberyResult, (GROUP_ID, 7))
        assert saved.receipt_due >= datetime.now(UTC) + timedelta(seconds=55)
        saved.receipt_due = datetime.now(UTC) - timedelta(seconds=1)
    await robbery.retry_receipts(bot, scheduler)
    await robbery.retry_receipts(bot, scheduler)
    first, second = bot.edit_message_text.await_args_list
    assert first.kwargs == second.kwargs and second.kwargs["message_id"] == 70
    assert "8 积分" in second.kwargs["text"]
    scheduler.delete_group_message.assert_awaited_once_with(GROUP_ID, 7)
    scheduler.expire_group_message.assert_awaited_once_with(GROUP_ID, 70, delay=timedelta(seconds=30))
    assert await play(7) is None
    async with sessionmaker() as s:
        assert await points.balance(s, ACTOR.id) == 120
        assert await points.balance(s, TARGET.id) == 280


async def test_retry_after_progress_notice_was_deleted_expires_replacement(sessionmaker, monkeypatch):
    await fund()
    rolls(monkeypatch, 64, 2, 99)
    row = await play(7, receipt_id=70, receipt_photo=True, message_thread_id=6)
    missing = TelegramBadRequest(EditMessageCaption(chat_id=GROUP_ID, message_id=70, caption="结果"), "message to edit not found")
    bot = SimpleNamespace(id=701, edit_message_caption=AsyncMock(side_effect=missing),
                          send_photo=AsyncMock(return_value=SimpleNamespace(message_id=71, photo=[])))
    scheduler = SimpleNamespace(delete_group_message=AsyncMock(), expire_group_message=AsyncMock())
    await robbery.retry_receipts(bot, scheduler)
    await robbery.retry_receipts(bot, scheduler)
    bot.send_photo.assert_awaited_once()
    assert bot.send_photo.await_args.kwargs["message_thread_id"] == 6
    scheduler.expire_group_message.assert_awaited_once_with(GROUP_ID, 71, delay=timedelta(seconds=30))
    async with sessionmaker() as s:
        replacement = await s.get(RobberyResult, (GROUP_ID, 7))
        assert replacement.receipt_due is None and replacement.receipt_id == 71 and replacement.receipt_photo
        assert replacement.receipt_text == row.receipt_text
        assert await points.balance(s, ACTOR.id) == 230 and await points.balance(s, TARGET.id) == 170


@pytest.mark.parametrize("case", [
    "valid", "failed", "no-media", "funds", "target-funds", "day-limit", "target-day-limit", "actor-cooldown", "target-cooldown",
    "blacklisted", "self", "target-left", "lookup-error", "bot-target", "no-reply", "actor-left", "private",
])
async def test_dispatcher_settles_only_a_valid_group_reply_and_cleans_command(sessionmaker, monkeypatch, case):
    await fund(9 if case == "funds" else 200, 9 if case == "target-funds" else 200)
    rolls(monkeypatch, 65 if case == "failed" else 64, 1, 4)
    now = datetime.now(UTC)
    if case in {"day-limit", "target-day-limit", "actor-cooldown", "target-cooldown"}:
        targets_player = case in {"target-day-limit", "target-cooldown"}
        async with points.write() as s:
            for i in range(10 if case.endswith("day-limit") else 1):
                s.add(RobberyResult(chat_id=GROUP_ID, command_id=200 + i,
                                    actor_id=33 if targets_player else ACTOR.id,
                                    target_id=TARGET.id if targets_player else 33,
                                    settled_at=now, success=True, doubled=False, units=10))
    if case == "blacklisted":
        async with points.write() as s:
            await ban_user(s, TARGET.id)
    chat = Chat(id=ACTOR.id, type="private") if case == "private" else GROUP
    target = TARGET.model_copy(update={"is_bot": True}) if case == "bot-target" else TARGET
    if case == "self":
        target = ACTOR
    original = Message(message_id=12, date=now, chat=chat, from_user=target, text="群聊内容")
    request = Message(message_id=13, date=now, chat=chat, from_user=ACTOR, text="抢劫",
                      reply_to_message=None if case == "no-reply" else original, message_thread_id=6, is_topic_message=True)
    left = {"actor-left": ACTOR.id, "target-left": TARGET.id}.get(case)
    settled = case in {"valid", "failed", "no-media"}
    silent = case in {"actor-left", "private"}
    sent, edited, deleted = [], [], []
    async with Bot("777000:fake-token") as bot:
        dp = build_dispatcher(bot)
        dp["scheduler"] = scheduler = GiveawayScheduler(bot)
        bot_user = User(id=bot.id, is_bot=True, first_name="群机器人")

        async def transport(_bot, method, timeout=None):
            if isinstance(method, GetChatMember):
                if case == "lookup-error" and method.user_id == TARGET.id:
                    raise TimeoutError
                return SimpleNamespace(status="left" if method.user_id == left else "member")
            if isinstance(method, SendPhoto):
                assert method.message_thread_id == 6 and method.reply_parameters.message_id == 12
                if case == "no-media":
                    raise TelegramBadRequest(method, "CHAT_SEND_PHOTOS_FORBIDDEN")
                sent.append(method)
                return Message(message_id=100 + len(sent), date=now, chat=chat, from_user=bot_user, caption=method.caption)
            if isinstance(method, SendMessage):
                sent.append(method)
                return Message(message_id=100 + len(sent), date=now, chat=chat, from_user=bot_user, text=method.text)
            if isinstance(method, (EditMessageCaption, EditMessageText)):
                edited.append(method)
                return True
            assert isinstance(method, DeleteMessage)
            deleted.append(method.message_id)
            return True

        bot.session.make_request = AsyncMock(side_effect=transport)
        started = datetime.now(UTC)
        await dp.feed_update(bot, Update(update_id=10, message=request))
        finished = datetime.now(UTC)
        if settled:
            assert len(sent) == len(edited) == 1
            assert edited[0].message_id == 101
            if case == "no-media":
                assert isinstance(edited[0], EditMessageText) and "4 积分" in edited[0].text
            else:
                assert isinstance(edited[0], EditMessageCaption) and "4 积分" in edited[0].caption
            assert deleted == [request.message_id]
            await dp.feed_update(bot, Update(update_id=11, message=request))
            assert len(sent) == len(edited) == 1 and set(deleted) == {request.message_id}
        if silent:
            assert not sent and not edited and not deleted
        else:
            assert len(sent) == 1 and set(deleted) == {request.message_id}
            notice = (edited or sent)[-1]
            text = notice.caption if isinstance(notice, (EditMessageCaption, SendPhoto)) else notice.text
            if case == "day-limit":
                assert "10 次" in text
            if case == "target-day-limit":
                assert "对方" in text and "10 次" in text
            if case in {"funds", "target-funds"}:
                assert "1 积分" in text
            if case in {"actor-cooldown", "target-cooldown"}:
                assert "秒" in text
            async with sessionmaker() as s:
                expiry, = (await s.scalars(select(ScheduledGroupDeletion))).all()
                assert expiry.chat_id == GROUP_ID and expiry.message_id == 101
                assert started + timedelta(seconds=30) <= expiry.delete_at <= finished + timedelta(seconds=30)
            await scheduler.delete_due_group_message(GROUP_ID, 101)  # An early wakeup should leave the result visible.
            assert 101 not in deleted
            async with sessionmaker.begin() as s:
                expiry = await s.get(ScheduledGroupDeletion, (GROUP_ID, 101))
                expiry.delete_at = started
            await scheduler.delete_due_group_message(GROUP_ID, 101)
            assert deleted[-1] == 101
            assert original.message_id not in deleted
    async with sessionmaker() as s:
        assert await s.scalar(select(ScheduledGroupDeletion.message_id)) is None
        result = await s.get(RobberyResult, (GROUP_ID, request.message_id))
        assert (result is not None) == settled
        if settled:
            assert result.success == (case != "failed")
            assert result.receipt_photo == (case != "no-media")
            assert await points.balance(s, ACTOR.id) == (240 if result.success else 160)
            assert await points.balance(s, TARGET.id) == (160 if result.success else 240)


@pytest.mark.parametrize("kind", ["success", "failure", "lucky", "unlucky"])
def test_each_outcome_has_distinct_group_stories(kind):
    stories = t(f"robbery.{kind}").splitlines()
    assert len(set(stories)) >= 4
    for story in stories:
        rendered = story.format(actor="甲", target="乙")
        assert "甲" in rendered and "乙" in rendered
