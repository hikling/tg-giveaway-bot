import asyncio
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetChatMember, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy import select

from bot.db.models import BeggingDecline, BeggingRequest, KeywordReply, PointsEntry
from bot.db.repo import ban_user
from bot.main import build_dispatcher
from bot.service_scope import GROUP_ID
from bot.services import begging, points
from bot.services.scheduler import GiveawayScheduler

REQUESTER = User(id=11, first_name="小禾", is_bot=False)
DONOR = User(id=22, first_name="甲<&", is_bot=False)
GROUP = Chat(id=GROUP_ID, type="supergroup")


async def fund(uid, units):
    async with points.write() as session:
        await points.change(session, uid, units, f"seed:{uid}", "初始积分")


def click(row, uid, give=True, *, panel_id=80, reply_to_id=1):
    return begging.respond(row.id, GROUP_ID, panel_id, row.requester_id, uid, f"群友{uid}",
                           give=give, callback_id=f"test:{uid}", reply_to_id=reply_to_id)


@pytest.mark.parametrize(("units", "eligible"), [(0, True), (19, True), (20, False), (25, False)])
async def test_strict_opening_balance(sessionmaker, units, eligible):
    await fund(11, units)
    if eligible:
        row = await begging.open_request(GROUP_ID, 1, 11, "甲")
        assert row.requester_id == 11
        assert await begging.bind_panel(row.id, 80)
        assert await begging.open_request(GROUP_ID, 1, 11, "甲") is None
    else:
        with pytest.raises(points.RuleError, match="低于 2"):
            await begging.open_request(GROUP_ID, 1, 11, "甲")
        async with sessionmaker() as s:
            assert await s.scalar(select(BeggingRequest.id)) is None


@pytest.mark.parametrize(("wallet", "draw", "expected"), [(10, 0, 10), (29, 1, 20), (39, 2, 30),
                                                         (999, 3, 40), (999, 0, 10)])
async def test_gift_is_whole_points_and_limited_by_donor_balance(sessionmaker, monkeypatch, wallet, draw, expected):
    row = await begging.open_request(GROUP_ID, 1, 11, "甲")
    await fund(22, wallet)

    def choose(limit):
        assert limit == min(4, wallet // 10)
        return draw

    monkeypatch.setattr(begging.secrets, "randbelow", choose)
    result, applied = await click(row, 22)
    assert applied and result.units == expected
    assert await begging.bind_panel(row.id, 80)  # A callback preceded the send response.
    assert not await begging.bind_panel(row.id, 81)
    async with sessionmaker() as s:
        assert await points.balance(s, 11) == expected
        assert await points.balance(s, 22) == wallet - expected


async def test_twenty_concurrent_donors_and_replays_only_pay_once(sessionmaker):
    row = await begging.open_request(GROUP_ID, 1, 11, "甲")
    await begging.bind_panel(row.id, 80)
    donors = list(range(20, 40))
    async with points.write() as s:
        for uid in donors:
            await points.change(s, uid, 100, f"seed:{uid}", "初始积分")
    results = await asyncio.gather(*(click(row, uid) for uid in donors + donors))
    paid, = [r for r, applied in results if applied]
    assert paid.units in (10, 20, 30, 40)
    async with sessionmaker() as s:
        entries = (await s.scalars(select(PointsEntry).where(PointsEntry.key.like("beg:%")))).all()
        assert {(e.user_id, e.units) for e in entries} == {(11, paid.units), (paid.donor_id, -paid.units)}
        assert sum([await points.balance(s, uid) for uid in donors]) + await points.balance(s, 11) == 2000


async def test_no_debit_on_self_insufficient_blacklist_or_wrong_panel(sessionmaker):
    row = await begging.open_request(GROUP_ID, 1, 11, "甲")
    await fund(22, 9)
    with pytest.raises(points.RuleError, match="原乞求"):
        await click(row, 22, panel_id=79, reply_to_id=99)
    await begging.bind_panel(row.id, 80)
    for uid, message in ((11, "自己的"), (22, "至少需要 1")):
        with pytest.raises(points.RuleError, match=message):
            await click(row, uid)
    with pytest.raises(points.RuleError, match="原乞求"):
        await click(row, 22, panel_id=81)
    async with points.write() as s:
        await ban_user(s, 22)
    with pytest.raises(points.RuleError, match="无法参与"):
        await click(row, 22, give=False)
    with pytest.raises(points.RuleError, match="无法发起"):
        await begging.open_request(GROUP_ID, 2, 22, "乙")
    async with sessionmaker() as s:
        assert (await s.get(BeggingRequest, row.id)).donor_id is None
        assert await points.balance(s, 22) == 9
        assert await s.scalar(select(PointsEntry.key).where(PointsEntry.key.like("beg:%"))) is None


async def test_failed_credit_rolls_back_and_old_panel_can_still_be_used(sessionmaker, monkeypatch):
    row = await begging.open_request(GROUP_ID, 1, 11, "甲")
    await fund(22, 10)
    real_change = points.change

    async def fail_credit(s, uid, units, key, reason):
        if units > 0:
            raise RuntimeError("interrupted credit")
        return await real_change(s, uid, units, key, reason)

    with monkeypatch.context() as temporary:
        temporary.setattr(points, "change", fail_credit)
        with pytest.raises(RuntimeError):
            await click(row, 22)
    _, applied = await click(row, 22)
    assert applied
    async with sessionmaker() as s:
        assert await points.balance(s, 11) == 10 and await points.balance(s, 22) == 0


async def test_one_donor_cannot_overdraw_across_two_requests(sessionmaker):
    await fund(22, 10)
    requests = [await begging.open_request(GROUP_ID, uid, uid, str(uid)) for uid in (11, 12)]
    results = await asyncio.gather(*(click(row, 22, panel_id=80 + i, reply_to_id=row.command_id)
                                     for i, row in enumerate(requests)), return_exceptions=True)
    assert sum(isinstance(result, points.RuleError) for result in results) == 1
    async with sessionmaker() as s:
        assert await points.balance(s, 22) == 0
        assert await points.balance(s, 11) + await points.balance(s, 12) == 10
        assert len((await s.scalars(select(BeggingRequest.id).where(BeggingRequest.donor_id == 22))).all()) == 1


async def test_retry_receipt_updates_original_panel_without_charging_again(sessionmaker):
    row = await begging.open_request(GROUP_ID, 1, 11, "小禾")
    await fund(22, 10)
    row, _ = await click(row, 22)
    edit = EditMessageText(chat_id=GROUP_ID, message_id=80, text="测试")
    bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=[TelegramRetryAfter(edit, "busy", 60), True]))
    await begging.retry_receipts(bot)
    await begging.retry_receipts(bot)
    assert bot.edit_message_text.await_count == 1
    async with points.write() as s:
        saved = await s.get(BeggingRequest, row.id)
        assert saved.receipt_due > datetime.now(UTC) + timedelta(seconds=55)
        saved.receipt_due = datetime.now(UTC) - timedelta(seconds=1)
    await begging.retry_receipts(bot)
    assert bot.edit_message_text.await_count == 2
    assert bot.edit_message_text.await_args.kwargs["message_id"] == 80
    async with sessionmaker() as s:
        assert (await s.get(BeggingRequest, row.id)).receipt_due is None
        assert await points.balance(s, 22) == 0 and await points.balance(s, 11) == 10


async def test_group_panel_decline_then_give_via_dispatcher(sessionmaker):
    await fund(DONOR.id, 10)
    async with sessionmaker.begin() as s:
        s.add(KeywordReply(keyword="求求大佬施舍", reply="关键词回复"))
    now = datetime.now(UTC)
    request = Message(message_id=7, date=now, chat=GROUP, from_user=REQUESTER, text="求求大佬施舍")
    numbered = count(100)
    panels = []
    roles = {}
    fail_next = set()
    async with Bot("777000:fake-token") as bot:
        bot_user = User(id=bot.id, first_name="机器人", is_bot=True)
        dp = build_dispatcher(bot)
        dp["scheduler"] = GiveawayScheduler(bot)

        async def transport(_bot, method, timeout=None):
            if isinstance(method, GetChatMember):
                assert method.chat_id == GROUP_ID
                return SimpleNamespace(status=roles.get(method.user_id, "member"))
            if isinstance(method, SendMessage):
                kind = "panel" if method.reply_markup else "reply"
                if kind in fail_next:
                    fail_next.remove(kind)
                    raise TimeoutError
                msg = Message(message_id=next(numbered), chat=GROUP, date=now, from_user=bot_user,
                              text=method.text, reply_to_message=request, reply_markup=method.reply_markup)
                if method.reply_markup:
                    panels.append(msg)
                return msg
            assert isinstance(method, (AnswerCallbackQuery, EditMessageText))
            return True

        bot.session.make_request = calls = AsyncMock(side_effect=transport)
        fail_next.add("panel")
        await dp.feed_update(bot, Update(update_id=1, message=request))
        assert not panels
        await dp.feed_update(bot, Update(update_id=2, message=request))
        await dp.feed_update(bot, Update(update_id=3, message=request))
        panel, = panels
        give, decline = panel.reply_markup.inline_keyboard[0]
        assert [give.text, decline.text] == ["施舍", "不施舍"]
        assert "从你的余额" in panel.text
        assert dp["scheduler"]._scheduler.get_jobs() == []

        async def press(button, *, actor=DONOR, msg=panel, callback_id=None):
            number = next(numbered)
            callback = CallbackQuery(id=callback_id or str(number), from_user=actor, chat_instance="group", message=msg,
                                     data=button.callback_data)
            calls.reset_mock()
            await dp.feed_update(bot, Update(update_id=number, callback_query=callback))
            return [c.args[1] for c in calls.await_args_list]

        fail_next.add("reply")
        failed = await press(decline, callback_id="decline-a")
        assert any(isinstance(m, AnswerCallbackQuery) and "重试" in m.text for m in failed)
        refusal = await press(decline, callback_id="decline-a")
        public, = [m for m in refusal if isinstance(m, SendMessage)]
        assert public.text == f'<a href="tg://user?id={DONOR.id}">甲&lt;&amp;</a>路过发现个乞丐然后一脚踹开，并说哪来的野狗。'
        assert public.reply_parameters.message_id == panel.message_id
        duplicate = await press(decline, callback_id="decline-a")
        assert not any(isinstance(m, SendMessage) for m in duplicate)
        another = await press(decline, callback_id="decline-b")
        assert any(isinstance(m, SendMessage) and m.text == public.text for m in another)
        assert not any(isinstance(m, EditMessageText) for m in await press(give, actor=REQUESTER))
        roles[DONOR.id] = "left"
        assert not any(isinstance(m, (SendMessage, EditMessageText)) for m in await press(give))
        roles.clear()
        roles[REQUESTER.id] = "left"
        assert not any(isinstance(m, (SendMessage, EditMessageText)) for m in await press(give))
        roles.clear()
        assert not any(isinstance(m, EditMessageText) for m in await press(give, msg=panel.model_copy(
            update={"message_id": panel.message_id + 1})))
        async with sessionmaker() as s:
            assert await points.balance(s, DONOR.id) == 10
        success = await press(give)
        finished, = [m for m in success if isinstance(m, EditMessageText)]
        assert finished.message_id == panel.message_id and finished.reply_markup is None
        assert "1 积分，已到账" in finished.text and "本次乞求已结束" in finished.text
        late = await press(decline)
        assert any(isinstance(m, AnswerCallbackQuery) and "结束" in m.text for m in late)
        assert not any(isinstance(m, (SendMessage, EditMessageText)) for m in late)
        async with sessionmaker() as s:
            assert await points.balance(s, REQUESTER.id) == 10 and await points.balance(s, DONOR.id) == 0
            assert await s.scalar(select(BeggingDecline.callback_id)) is None
