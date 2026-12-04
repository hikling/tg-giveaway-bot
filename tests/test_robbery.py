import asyncio
from datetime import UTC, datetime, timedelta
from itertools import cycle
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import DeleteMessage, EditMessageText, GetChatMember, SendMessage
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import func, select

from bot.db.models import PointsEntry, RobberyResult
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
    results = await asyncio.gather(*(play(i, now=before) for i in range(1, 22)), return_exceptions=True)
    assert sum(isinstance(r, RobberyResult) for r in results) == 10
    assert sum(isinstance(r, points.RuleError) and "10 次" in str(r) for r in results) == 11
    assert await robbery.play(GROUP_ID, 22, TARGET.id, ACTOR.id, now=before)
    assert await play(23, now=after)
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(RobberyResult)) == 12
        assert await points.balance(s, ACTOR.id) + await points.balance(s, TARGET.id) == 2000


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
    scheduler = SimpleNamespace(delete_group_message=AsyncMock())
    await robbery.publish_receipt(bot, row)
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
    assert await play(7) is None
    async with sessionmaker() as s:
        assert await points.balance(s, ACTOR.id) == 120
        assert await points.balance(s, TARGET.id) == 280


@pytest.mark.parametrize("case", ["valid", "target-left", "actor-left", "bot-target", "no-reply", "private"])
async def test_dispatcher_settles_only_a_valid_group_reply_and_cleans_command(sessionmaker, monkeypatch, case):
    await fund()
    rolls(monkeypatch, 64, 1, 4)
    now = datetime.now(UTC)
    chat = Chat(id=ACTOR.id, type="private") if case == "private" else GROUP
    target = TARGET.model_copy(update={"is_bot": True}) if case == "bot-target" else TARGET
    original = Message(message_id=12, date=now, chat=chat, from_user=target, text="群聊内容")
    request = Message(message_id=13, date=now, chat=chat, from_user=ACTOR, text="抢劫",
                      reply_to_message=None if case == "no-reply" else original)
    left = {"actor-left": ACTOR.id, "target-left": TARGET.id}.get(case)
    sent, edited, deleted = [], [], []
    async with Bot("777000:fake-token") as bot:
        dp = build_dispatcher(bot)
        dp["scheduler"] = GiveawayScheduler(bot)
        bot_user = User(id=bot.id, is_bot=True, first_name="群机器人")

        async def transport(_bot, method, timeout=None):
            if isinstance(method, GetChatMember):
                return SimpleNamespace(status="left" if method.user_id == left else "member")
            if isinstance(method, SendMessage):
                sent.append(method)
                return Message(message_id=100 + len(sent), date=now, chat=chat, from_user=bot_user, text=method.text)
            if isinstance(method, EditMessageText):
                edited.append(method)
                return True
            assert isinstance(method, DeleteMessage)
            deleted.append(method.message_id)
            return True

        bot.session.make_request = AsyncMock(side_effect=transport)
        await dp.feed_update(bot, Update(update_id=10, message=request))
        if case == "valid":
            assert len(sent) == len(edited) == 1
            assert edited[0].message_id == 101 and "4 积分" in edited[0].text
            assert deleted == [request.message_id]
            await dp.feed_update(bot, Update(update_id=11, message=request))
            assert len(sent) == len(edited) == 1 and set(deleted) == {request.message_id}
        assert original.message_id not in deleted
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(RobberyResult)) == (1 if case == "valid" else 0)
        assert await points.balance(s, ACTOR.id) == (240 if case == "valid" else 200)
        assert await points.balance(s, TARGET.id) == (160 if case == "valid" else 200)


@pytest.mark.parametrize("kind", ["success", "failure", "lucky", "unlucky"])
def test_each_outcome_has_distinct_group_stories(kind):
    stories = t(f"robbery.{kind}").splitlines()
    assert len(set(stories)) >= 4
    for story in stories:
        rendered = story.format(actor="甲", target="乙")
        assert "甲" in rendered and "乙" in rendered
