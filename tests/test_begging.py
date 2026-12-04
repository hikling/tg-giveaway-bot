import asyncio
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import (
    AnswerCallbackQuery,
    DeleteMessage,
    EditMessageText,
    GetChatMember,
    SendMessage,
)
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy import func, select

from bot.db.base import _apply_lightweight_migrations, get_engine
from bot.db.models import BeggingDecline, BeggingRequest, KeywordReply, PointsEntry
from bot.db.repo import ban_user
from bot.i18n import t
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


def click(row, uid, give=True, *, panel_id=80, reply_to_id=1, callback_id=None):
    return begging.respond(row.id, GROUP_ID, panel_id, row.requester_id, uid, f"群友{uid}",
                           give=give, callback_id=callback_id or f"test:{uid}", reply_to_id=reply_to_id)


@pytest.fixture
def clock(monkeypatch):
    # Ten seconds before Beijing midnight.
    clock = SimpleNamespace(now=datetime(2026, 5, 1, 15, 59, 50, tzinfo=UTC))
    monkeypatch.setattr(begging, "datetime", SimpleNamespace(now=lambda _tz: clock.now))
    return clock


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


async def test_inflight_first_refusal_cannot_overwrite_settled_panel(sessionmaker, clock):
    row = await begging.open_request(GROUP_ID, 1, 11, "甲")
    first, _ = await click(row, 21, give=False)
    entered, release = asyncio.Event(), asyncio.Event()
    edits = []

    async def delayed_edit(**kwargs):
        if kwargs["reply_markup"] is not None:
            entered.set()
            await release.wait()
        edits.append(kwargs)

    bot = SimpleNamespace(edit_message_text=delayed_edit)
    async with asyncio.timeout(10):
        initial_edit = asyncio.create_task(begging.publish_receipt(bot, first))
        await entered.wait()
        try:
            final, _ = await click(row, 22, give=False)
            final_edit = asyncio.create_task(begging.publish_receipt(bot, final))
        finally:
            release.set()
        await asyncio.gather(initial_edit, final_edit)
    await begging.publish_receipt(bot, first)
    await begging.retry_receipts(bot)
    assert [e["message_id"] for e in edits] == [80, 80]
    assert "1/2" in edits[0]["text"] and edits[0]["reply_markup"] is not None
    assert "2/2" in edits[-1]["text"] and edits[-1]["reply_markup"] is None
    assert all(f"群友{uid}" in edits[-1]["text"] for uid in (21, 22))


async def test_rate_limited_first_refusal_retries_same_text_on_same_panel(sessionmaker):
    row = await begging.open_request(GROUP_ID, 1, 11, "小禾")
    await click(row, 31, give=False)
    edit = EditMessageText(chat_id=GROUP_ID, message_id=80, text="测试")
    bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=[TelegramRetryAfter(edit, "busy", 30), True]))
    await begging.retry_receipts(bot)
    async with points.write() as s:
        saved = await s.get(BeggingRequest, row.id)
        assert saved.receipt_due > datetime.now(UTC)
        saved.receipt_due = datetime.now(UTC) - timedelta(seconds=1)
    await begging.retry_receipts(bot)
    first, retry = bot.edit_message_text.await_args_list
    assert first.kwargs == retry.kwargs
    assert retry.kwargs["message_id"] == 80 and "1/2" in retry.kwargs["text"]
    assert retry.kwargs["reply_markup"] is not None


@pytest.mark.parametrize("donated", [True, False], ids=["donation", "second-refusal"])
async def test_group_panel_buttons_via_dispatcher(sessionmaker, monkeypatch, donated):
    monkeypatch.setattr(begging.secrets, "choice", lambda lines: lines[0])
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
                              text=method.text, reply_to_message=request if method.reply_parameters else None,
                              reply_markup=method.reply_markup)
                if method.reply_markup:
                    panels.append(msg)
                return msg
            assert isinstance(method, (AnswerCallbackQuery, DeleteMessage, EditMessageText))
            return True

        bot.session.make_request = calls = AsyncMock(side_effect=transport)
        fail_next.add("panel")
        await dp.feed_update(bot, Update(update_id=1, message=request))
        assert not panels and not any(isinstance(c.args[1], DeleteMessage) for c in calls.await_args_list)
        calls.reset_mock()
        await dp.feed_update(bot, Update(update_id=2, message=request))
        await dp.feed_update(bot, Update(update_id=3, message=request))
        public_actions = [c.args[1] for c in calls.await_args_list if isinstance(c.args[1], (SendMessage, DeleteMessage))]
        assert [type(action) for action in public_actions] == [SendMessage, DeleteMessage]
        assert public_actions[1].chat_id == GROUP_ID and public_actions[1].message_id == request.message_id
        panel, = panels
        assert panel.reply_to_message is None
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
            methods = [c.args[1] for c in calls.await_args_list]
            assert not any(isinstance(method, SendMessage) for method in methods)
            return methods

        # An already published old button still routes; its first edit installs the new keyboard.
        if donated:
            old_buttons = []
            for button in (give, decline):
                data = begging.PanelButton.unpack(button.callback_data)
                old = begging.BeggingButton(request_id=data.request_id, requester_id=data.requester_id,
                                            action=data.action)
                old_buttons.append(button.model_copy(update={"callback_data": old.pack()}))
            old_markup = panel.reply_markup.model_copy(update={"inline_keyboard": [old_buttons]})
            old_panel = panel.model_copy(update={"reply_markup": old_markup, "reply_to_message": request})
            refusal = await press(old_buttons[1], callback_id="decline-a", msg=old_panel)
        else:
            refusal = await press(decline, callback_id="decline-a")
        public, = [m for m in refusal if isinstance(m, EditMessageText)]
        first_line = f'<a href="tg://user?id={DONOR.id}">甲&lt;&amp;</a>路过发现个乞丐然后一脚踹开，并说哪来的野狗。'
        assert first_line in public.text and "1/2" in public.text
        assert public.message_id == panel.message_id and public.reply_markup == panel.reply_markup
        duplicate = await press(decline, callback_id="decline-a")
        assert not any(isinstance(m, EditMessageText) for m in duplicate)
        another = await press(decline, callback_id="decline-b")
        assert not any(isinstance(m, EditMessageText) for m in another)
        assert any(isinstance(m, AnswerCallbackQuery) and "一票" in m.text for m in another)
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
        if donated:
            success = await press(give)
        else:
            success = await press(decline, actor=User(id=33, first_name="路人二", is_bot=False))
        finished, = [m for m in success if isinstance(m, EditMessageText)]
        assert finished.message_id == panel.message_id and finished.reply_markup is None
        assert "本次乞求已结束" in finished.text and finished.text.count(first_line) == 1
        if donated:
            assert "1 积分" in finished.text and "积分已到账" in finished.text and "甲&lt;&amp;" in finished.text
        else:
            second_line = '<a href="tg://user?id=33">路人二</a>路过发现个乞丐然后一脚踹开，并说哪来的野狗。'
            assert second_line in finished.text and "45 秒" in finished.text
            assert finished.text.index(first_line) < finished.text.index(second_line)
        late = await press(decline if donated else give)
        assert any(isinstance(m, AnswerCallbackQuery) and "结束" in m.text for m in late)
        assert not any(isinstance(m, (SendMessage, EditMessageText)) for m in late)
        async with sessionmaker() as s:
            assert await points.balance(s, REQUESTER.id) == (10 if donated else 0)
            assert await points.balance(s, DONOR.id) == (0 if donated else 10)
            assert await s.scalar(select(func.count()).select_from(BeggingDecline)) == (0 if donated else 2)
        # A rejected opening is also cleaned up after the bot successfully explains the rule.
        await fund(51, 20)
        blocked = request.model_copy(update={"from_user": User(id=51, first_name="有钱人", is_bot=False), "message_id": 8})
        calls.reset_mock()
        await dp.feed_update(bot, Update(update_id=999, message=blocked))
        actions = [c.args[1] for c in calls.await_args_list if isinstance(c.args[1], (SendMessage, DeleteMessage))]
        assert [type(action) for action in actions] == [SendMessage, DeleteMessage]
        assert "低于 2" in actions[0].text and actions[0].reply_markup is None
        assert actions[1].message_id == blocked.message_id


async def test_two_distinct_refusals_start_personal_cooldown_across_midnight(sessionmaker, clock):
    row = await begging.open_request(GROUP_ID, 1, 11, "甲")
    first, _ = await click(row, 21, give=False)
    assert first.decline_count == 1
    for i in range(3):
        with pytest.raises(points.RuleError, match="一票"):
            await click(row, 21, give=False, callback_id=f"other-{i}")
    second, _ = await click(row, 22, give=False)
    assert second.decline_count == 2 and second.rejected_at == clock.now
    assert not (await click(row, 24))[1]
    with pytest.raises(points.RuleError, match="45 秒"):
        await begging.open_request(GROUP_ID, 2, 11, "甲")
    assert await begging.open_request(GROUP_ID, 3, 12, "乙")
    clock.now += timedelta(seconds=44, milliseconds=999)
    with pytest.raises(points.RuleError, match="1 秒"):
        await begging.open_request(GROUP_ID, 4, 11, "甲")
    clock.now += timedelta(milliseconds=1)
    assert await begging.open_request(GROUP_ID, 5, 11, "甲")
    async with sessionmaker() as s:
        assert await s.scalar(select(PointsEntry.key)) is None
        assert await s.scalar(select(func.count()).select_from(BeggingDecline)) == 2
    bot = SimpleNamespace(edit_message_text=AsyncMock())
    await begging.retry_receipts(bot)
    assert "45 秒" in bot.edit_message_text.await_args.kwargs["text"]
    assert bot.edit_message_text.await_args.kwargs["reply_markup"] is None
    await begging.retry_receipts(bot)
    assert bot.edit_message_text.await_count == 1


@pytest.mark.parametrize("give_first", [True, False])
async def test_donation_racing_second_refusal_has_one_outcome(sessionmaker, give_first):
    row = await begging.open_request(GROUP_ID, 1, 11, "甲")
    await fund(42, 10)
    await click(row, 31, give=False)
    final_clicks = [click(row, 42), click(row, 33, give=False)]
    if not give_first:
        final_clicks.reverse()
    results = await asyncio.gather(*final_clicks)
    winner, = [result for result, applied in results if applied]
    rejected = winner.rejected_at is not None
    assert rejected != (winner.donor_id is not None)
    async with sessionmaker() as s:
        assert await points.balance(s, 11) == (0 if rejected else 10)
        assert await points.balance(s, 42) == (10 if rejected else 0)
        assert await s.scalar(select(func.count()).select_from(PointsEntry)
                              .where(PointsEntry.key.like("beg:%"))) == (0 if rejected else 2)
    if rejected:
        with pytest.raises(points.RuleError, match="冷却"):
            await begging.open_request(GROUP_ID, 8, 11, "甲")
    else:
        assert await begging.open_request(GROUP_ID, 8, 11, "甲")  # Giving never starts a cooldown.


async def test_burst_of_refusals_only_two_distinct_group_members_can_vote(sessionmaker):
    row = await begging.open_request(GROUP_ID, 1, 11, "甲")
    actors = [uid for uid in range(30, 50) for _ in range(3)]
    results = await asyncio.gather(*(click(row, uid, give=False, callback_id=str(i))
                                     for i, uid in enumerate(actors)), return_exceptions=True)
    decisions = [result for result in results if isinstance(result, tuple)]
    counted = [r for r, accepted in decisions if accepted]
    assert sorted(r.decline_count for r in counted) == [1, 2]
    assert sum(r.rejected_at is not None for r in counted) == 1
    assert all("一票" in str(r) for r in results if isinstance(r, Exception))
    async with sessionmaker() as s:
        voter_ids = (await s.scalars(select(BeggingDecline.actor_id))).all()
        assert len(voter_ids) == len(set(voter_ids)) == 2


async def test_daily_cap_is_atomic_per_user_and_resets_at_beijing_midnight(sessionmaker, clock):
    requests = await asyncio.gather(*(begging.open_request(GROUP_ID, i, 11, "甲") for i in range(1, 31)),
                                    return_exceptions=True)
    opened = [row for row in requests if isinstance(row, BeggingRequest)]
    refused = [str(error) for error in requests if isinstance(error, points.RuleError)]
    assert len(opened) == len(refused) == 15 and all("15 次" in message for message in refused)
    assert all(await asyncio.gather(*(begging.bind_panel(row.id, 100 + row.id) for row in opened)))
    assert await begging.open_request(GROUP_ID, opened[0].command_id, 11, "甲") is None
    assert await begging.open_request(GROUP_ID, 41, 12, "乙")
    clock.now += timedelta(seconds=9, milliseconds=999)
    with pytest.raises(points.RuleError, match="北京时间零点"):
        await begging.open_request(GROUP_ID, 42, 11, "甲")
    clock.now += timedelta(milliseconds=1)
    assert await begging.open_request(GROUP_ID, 43, 11, "甲")


async def test_failed_and_abandoned_sends_release_quota_and_late_panels_obey_cap(sessionmaker, clock):
    clock.now -= timedelta(hours=1)
    for command in range(1, 15):
        row = await begging.open_request(GROUP_ID, command, 11, "甲")
        assert await begging.bind_panel(row.id, command + 100)
    failed = await begging.open_request(GROUP_ID, 15, 11, "甲")
    await begging.release_opening(failed)
    abandoned = await begging.open_request(GROUP_ID, 16, 11, "甲")
    with pytest.raises(points.RuleError, match="15 次"):
        await begging.open_request(GROUP_ID, 17, 11, "甲")
    clock.now += begging.SEND_RESERVATION
    final = await begging.open_request(GROUP_ID, 17, 11, "甲")
    assert await begging.bind_panel(final.id, 117)
    assert not await begging.bind_panel(abandoned.id, 116)
    with pytest.raises(points.RuleError, match="15 次"):
        await click(failed, 33, give=False, panel_id=115, reply_to_id=15)
    await begging.release_opening(final)  # A late send failure cannot release an already visible panel.
    with pytest.raises(points.RuleError, match="15 次"):
        await begging.open_request(GROUP_ID, 18, 11, "甲")


def test_all_group_copy_variants_render_names_and_amount(monkeypatch):
    row = BeggingRequest(requester_id=11, requester_name="小<&禾", units=30)
    for key in ("gifts", "refusals"):
        lines = t(f"begging.{key}").splitlines()
        assert len(set(lines)) == len(lines) >= 8
        for template in lines:
            monkeypatch.setattr(begging.secrets, "choice", lambda _, template=template: template)
            line = begging.random_line(key, row, 22, "路<&人")
            assert "路&lt;&amp;人" in line and "{" not in line
            if key == "gifts":
                assert "小&lt;&amp;禾" in line and "3 积分" in line


async def test_existing_panels_and_pending_receipt_survive_sqlite_upgrade(sessionmaker):
    async with get_engine().begin() as conn:
        for index in ("ix_begging_requester_opened", "ix_begging_requester_rejected", "ix_begging_decline_voter"):
            await conn.exec_driver_sql(f"DROP INDEX {index}")
        for column in ("opened_at", "rejected_at", "decline_count", "receipt_text", "decline_history"):
            await conn.exec_driver_sql(f"ALTER TABLE begging_requests DROP COLUMN {column}")
        for column in ("actor_id", "retry_notice"):
            await conn.exec_driver_sql(f"ALTER TABLE begging_declines DROP COLUMN {column}")
        await conn.exec_driver_sql(
            "INSERT INTO begging_requests (id, chat_id, command_id, requester_id, requester_name, panel_id) "
            "VALUES (1, ?, 1, 11, '甲', 80)", (GROUP_ID,),
        )
        await conn.exec_driver_sql("INSERT INTO begging_declines VALUES (1, 'legacy-click')")
        await conn.exec_driver_sql(
            "INSERT INTO begging_requests (id, chat_id, command_id, requester_id, requester_name, panel_id, "
            "donor_id, donor_name, units, receipt_due) VALUES (2, ?, 2, 12, '乙', 81, 23, '旧群友', 30, "
            "'2020-01-01 00:00:00.000000')", (GROUP_ID,),
        )
        await _apply_lightweight_migrations(conn)
        await _apply_lightweight_migrations(conn)
    bot = SimpleNamespace(edit_message_text=AsyncMock())
    await begging.retry_receipts(bot)
    edits = {c.kwargs["message_id"]: c.kwargs for c in bot.edit_message_text.await_args_list}
    assert "3 积分" in edits[81]["text"] and edits[81]["reply_markup"] is None
    assert edits[80]["reply_markup"] is not None
    async with sessionmaker() as s:
        row = await s.get(BeggingRequest, 1)
        assert row.opened_at is None and row.decline_count == 0
    with pytest.raises(points.RuleError, match="已处理"):
        await click(row, 31, give=False, callback_id="legacy-click")
    for uid in (31, 32):
        row, _ = await click(row, uid, give=False)
    assert row.decline_count == 2 and row.rejected_at is not None


async def test_upgrade_from_three_vote_panels_keeps_first_vote_and_closes_at_two(sessionmaker):
    async with get_engine().begin() as conn:
        await conn.exec_driver_sql("ALTER TABLE begging_requests DROP COLUMN decline_history")
        for uid, votes in ((10, 0), (11, 1), (12, 2)):
            await conn.exec_driver_sql(
                "INSERT INTO begging_requests (id, chat_id, command_id, panel_id, requester_id, requester_name, "
                "decline_count) VALUES (?, ?, ?, ?, ?, '群友', ?)", (uid, GROUP_ID, uid, uid + 100, uid, votes),
            )
            for offset in range(votes):
                await conn.exec_driver_sql(
                    "INSERT INTO begging_declines (request_id, callback_id, actor_id) VALUES (?, ?, ?)",
                    (uid, f"old-{uid}-{offset}", 31 + offset),
                )
        await _apply_lightweight_migrations(conn)
        await _apply_lightweight_migrations(conn)
    bot = SimpleNamespace(edit_message_text=AsyncMock())
    await begging.retry_receipts(bot)
    edits = {c.kwargs["message_id"]: c.kwargs for c in bot.edit_message_text.await_args_list}
    assert len(edits) == 3 and edits[110]["reply_markup"] is not None
    assert "1/2" in edits[111]["text"] and edits[111]["reply_markup"] is not None
    assert "2/2" in edits[112]["text"] and edits[112]["reply_markup"] is None
    with pytest.raises(points.RuleError, match="冷却"):
        await begging.open_request(GROUP_ID, 22, 12, "群友")
    async with sessionmaker() as s:
        single = await s.get(BeggingRequest, 11)
        double = await s.get(BeggingRequest, 12)
        assert double.rejected_at is not None and double.receipt_due is None
        assert single.rejected_at is None
    assert not (await click(double, 40, give=False, panel_id=112))[1]
    with pytest.raises(points.RuleError, match="一票"):
        await click(single, 31, give=False, panel_id=111)
    final, applied = await click(single, 40, give=False, panel_id=111)
    assert applied and final.decline_count == 2 and final.rejected_at is not None
