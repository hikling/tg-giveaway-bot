from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import (
    AnswerCallbackQuery,
    ApproveChatJoinRequest,
    BanChatMember,
    DeleteMessage,
    EditMessageText,
    GetChatMember,
    RestrictChatMember,
    SendMessage,
    UnbanChatMember,
)
from aiogram.types import (
    CallbackQuery,
    Chat,
    ChatJoinRequest,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberUpdated,
    Message,
    Update,
    User,
)

from bot.db.models import JoinGate, JoinGateRestriction
from bot.handlers import build_router
from bot.services.join_members import (
    clear_restriction,
    get_restriction,
    release_group_restrictions,
    sweep_unverified_members,
)
from bot.services.scheduler import GiveawayScheduler

GROUP = Chat(id=-1006001, type="supergroup", title="交流群")
APPLICANT = User(id=73001, is_bot=False, first_name="小禾")
INBOX = Chat(id=73002, type="private")
REQUIRED_CHANNELS = [
    "-1006011|https://t.me/news_for_join|公告频道",
    "-1006012|https://t.me/+join_secret|活动频道",
]


async def _add_gate(sessionmaker):
    async with sessionmaker.begin() as session:
        session.add(JoinGate(
            chat_id=GROUP.id,
            title="&<交流群>",
            channels=REQUIRED_CHANNELS,
            invite_link="https://t.me/+group_approval",
        ))


@pytest.mark.parametrize("failure", ["permission", "rate", "not_kicked"])
async def test_gate_keeps_owned_mute_until_cleanup_succeeds(sessionmaker, failure):
    await _add_gate(sessionmaker)
    now = datetime.now(UTC)
    until = int((now + timedelta(days=365)).timestamp())
    async with sessionmaker.begin() as session:
        session.add(JoinGateRestriction(chat_id=GROUP.id, user_id=APPLICANT.id,
            expires_at=now - timedelta(seconds=1), until_timestamp=until, prompt_message_id=13))
    member = SimpleNamespace(status="restricted", is_member=True, until_date=datetime.fromtimestamp(until, UTC))
    method = GetChatMember(chat_id=GROUP.id, user_id=APPLICANT.id)
    if failure == "permission":
        lookups = [TelegramForbiddenError(method, "Forbidden"), member]
    elif failure == "rate":
        lookups = [TelegramRetryAfter(method, "Busy", retry_after=90), member]
    else:
        lookups = [member, member]
    bot = SimpleNamespace(get_chat_member=AsyncMock(side_effect=lookups),
                          ban_chat_member=AsyncMock(side_effect=[False, True] if failure == "not_kicked" else [True]),
                          unban_chat_member=AsyncMock(), delete_message=AsyncMock())

    assert await sweep_unverified_members(bot) == 0
    record = await get_restriction(GROUP.id, APPLICANT.id)
    assert record.expires_at < now
    assert record.retry_at >= now + timedelta(seconds=90 if failure == "rate" else 60)
    assert await sweep_unverified_members(bot) == 0
    bot.get_chat_member.assert_awaited_once()
    bot.delete_message.assert_not_awaited()
    async with sessionmaker.begin() as session:
        record = await session.get(JoinGateRestriction, (GROUP.id, APPLICANT.id))
        record.retry_at = now
    assert await sweep_unverified_members(bot) == 1
    assert await get_restriction(GROUP.id, APPLICANT.id) is None
    bot.delete_message.assert_awaited_once()


async def test_gate_expiry_respects_manual_unmute(sessionmaker):
    await _add_gate(sessionmaker)
    now = datetime.now(UTC)
    async with sessionmaker.begin() as session:
        session.add(JoinGateRestriction(chat_id=GROUP.id, user_id=APPLICANT.id,
            expires_at=now - timedelta(seconds=1), until_timestamp=12345, prompt_message_id=13, join_message_id=14))
    bot = SimpleNamespace(get_chat_member=AsyncMock(return_value=SimpleNamespace(status="member")),
                          ban_chat_member=AsyncMock(), delete_message=AsyncMock())
    assert await sweep_unverified_members(bot) == 0
    assert await get_restriction(GROUP.id, APPLICANT.id) is None
    bot.ban_chat_member.assert_not_awaited()
    bot.delete_message.assert_awaited_once_with(chat_id=GROUP.id, message_id=13, request_timeout=4)


async def test_blacklist_is_checked_for_pending_request_and_direct_join(sessionmaker):
    from bot.db.repo import ban_user

    await _add_gate(sessionmaker)
    async with sessionmaker.begin() as session:
        await ban_user(session, APPLICANT.id)
    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = calls = AsyncMock(return_value=True)
        dispatcher = _dispatcher()
        await dispatcher.feed_update(bot, _request_update())
        calls.assert_not_awaited()
        await dispatcher.feed_update(bot, _direct_join())
        assert calls.await_count == 1
        method = calls.await_args.args[1]
        assert isinstance(method, BanChatMember) and method.user_id == APPLICANT.id


def _dispatcher(**workflow_data):
    dispatcher = Dispatcher(**workflow_data)
    dispatcher.include_router(build_router())
    return dispatcher


def _request_update(**fields):
    event = ChatJoinRequest(
        chat=GROUP, from_user=APPLICANT, user_chat_id=INBOX.id, date=datetime.now(UTC),
        **fields,
    )
    return Update(update_id=1, chat_join_request=event)


def _recheck_update(bot, prompt, *, user=APPLICANT, update_id=2, chat=INBOX):
    message = Message(
        chat=chat, message_id=9, date=datetime.now(UTC), text="入群验证",
        from_user=User(id=bot.id, is_bot=True, first_name="机器人"),
        reply_markup=prompt.reply_markup,
    )
    data = next(
        button.callback_data
        for row in prompt.reply_markup.inline_keyboard
        for button in row
        if button.callback_data is not None
    )
    return Update(update_id=update_id, callback_query=CallbackQuery(
        id=str(update_id), from_user=user, chat_instance="join", data=data, message=message,
    ))


def _direct_join(actor=APPLICANT):
    return Update(update_id=10, chat_member=ChatMemberUpdated(
        chat=GROUP, from_user=actor, date=datetime.now(UTC),
        old_chat_member=ChatMemberLeft(user=APPLICANT),
        new_chat_member=ChatMemberMember(user=APPLICANT),
    ))


async def test_direct_join_mutes_unverified_user_and_only_they_can_restore_posting(sessionmaker):
    await _add_gate(sessionmaker)
    async with Bot("777000:fake-token") as bot:
        calls = AsyncMock(side_effect=[
            SimpleNamespace(status="member"), SimpleNamespace(status="left"),
            SimpleNamespace(status="member"), True, True,
        ])
        bot.session.make_request = calls
        scheduler = GiveawayScheduler(bot)
        dispatcher = _dispatcher(scheduler=scheduler)
        await dispatcher.feed_update(bot, _direct_join())
        actions = [call.args[1] for call in calls.await_args_list]
        assert [type(action) for action in actions] == [
            GetChatMember, GetChatMember, GetChatMember, RestrictChatMember, SendMessage,
        ]
        _, _, lookup, mute, prompt = actions
        assert (lookup.chat_id, lookup.user_id) == (GROUP.id, APPLICANT.id)
        assert (mute.chat_id, mute.user_id) == (GROUP.id, APPLICANT.id)
        assert mute.permissions.can_send_messages is False
        assert prompt.chat_id == GROUP.id
        assert "60 秒" in prompt.text
        assert "https://t.me/+join_secret" not in prompt.text
        assert "活动频道" not in prompt.text
        buttons = [btn for row in prompt.reply_markup.inline_keyboard for btn in row]
        assert [btn.url for btn in buttons if btn.url] == ["https://t.me/+join_secret"]
        assert any(btn.callback_data for btn in buttons)
        timeout_before = datetime.now(UTC) + timedelta(seconds=60)
        jobs = scheduler._scheduler.get_jobs()
        assert len(jobs) == 1 and jobs[0].id == f"join-verify:{GROUP.id}:{APPLICANT.id}"
        assert timeout_before - timedelta(seconds=2) <= jobs[0].trigger.run_date <= timeout_before + timedelta(seconds=1)
        async with sessionmaker() as session:
            record = await session.get(JoinGateRestriction, (GROUP.id, APPLICANT.id))
            assert record.until_timestamp == mute.until_date
            assert record.expires_at is not None

        calls.reset_mock()
        calls.side_effect = [True]
        other = User(id=73003, is_bot=False, first_name="路人")
        await dispatcher.feed_update(bot, _recheck_update(bot, prompt, user=other, chat=GROUP))
        calls.assert_awaited_once()
        assert isinstance(calls.await_args.args[1], AnswerCallbackQuery)
        assert len(scheduler._scheduler.get_jobs()) == 1

        calls.reset_mock()
        calls.side_effect = [
            SimpleNamespace(status="member"), SimpleNamespace(status="member"),
            SimpleNamespace(
                status="restricted", is_member=True,
                until_date=datetime.fromtimestamp(mute.until_date, UTC),
            ),
            True, True, True, True,
        ]
        check = _recheck_update(bot, prompt, chat=GROUP, update_id=11)
        before = datetime.now(UTC) + timedelta(seconds=15)
        await dispatcher.feed_update(bot, check)
        after = datetime.now(UTC) + timedelta(seconds=15)
        actions = [call.args[1] for call in calls.await_args_list]
        assert [type(action) for action in actions] == [
            GetChatMember, GetChatMember, GetChatMember, RestrictChatMember, AnswerCallbackQuery, EditMessageText,
        ]
        assert actions[3].permissions.can_send_messages is True
        assert "已恢复发言" in actions[4].text
        assert "已恢复发言" in actions[-1].text
        (job,) = scheduler._scheduler.get_jobs()
        assert before <= job.trigger.run_date <= after
        await job.func(**job.kwargs)
        assert calls.await_args.args[1] == DeleteMessage(chat_id=GROUP.id, message_id=actions[-1].message_id)
        async with sessionmaker() as session:
            assert await session.get(JoinGateRestriction, (GROUP.id, APPLICANT.id)) is None


async def test_direct_join_passes_members_already_in_channels_and_skips_bot_approvals(sessionmaker):
    await _add_gate(sessionmaker)
    async with Bot("777000:fake-token") as bot:
        calls = AsyncMock(side_effect=[SimpleNamespace(status="member"), SimpleNamespace(status="member"), True])
        bot.session.make_request = calls
        dispatcher = _dispatcher()
        await dispatcher.feed_update(bot, _direct_join(User(id=bot.id, is_bot=True, first_name="机器人")))
        calls.assert_not_awaited()
        await dispatcher.feed_update(bot, _direct_join())
        actions = [call.args[1] for call in calls.await_args_list]
        assert [type(action) for action in actions] == [GetChatMember, GetChatMember, SendMessage]
        assert "频道验证通过" in actions[2].text and actions[2].reply_markup is None


async def test_direct_join_clears_its_mute_if_group_prompt_cannot_be_sent(sessionmaker):
    await _add_gate(sessionmaker)
    mute_deadline = None

    async def telegram(bot, method, timeout=None):
        nonlocal mute_deadline
        if isinstance(method, GetChatMember):
            if method.chat_id == GROUP.id and mute_deadline is not None:
                return SimpleNamespace(
                    status="restricted", is_member=True, until_date=datetime.fromtimestamp(mute_deadline, UTC),
                )
            return SimpleNamespace(status="member" if method.chat_id == GROUP.id else "left")
        if isinstance(method, RestrictChatMember):
            if method.permissions.can_send_messages is False:
                mute_deadline = method.until_date
            else:
                mute_deadline = None
            return True
        assert isinstance(method, SendMessage)
        raise TelegramForbiddenError(method, "Forbidden")

    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = AsyncMock(side_effect=telegram)
        await _dispatcher().feed_update(bot, _direct_join())
        restrictions = [
            call.args[1] for call in bot.session.make_request.await_args_list
            if isinstance(call.args[1], RestrictChatMember)
        ]
        assert [action.permissions.can_send_messages for action in restrictions] == [False, True]
    async with sessionmaker() as session:
        assert await session.get(JoinGateRestriction, (GROUP.id, APPLICANT.id)) is None


async def test_disabling_direct_join_only_lifts_the_bot_own_restrictions(sessionmaker):
    now = int(datetime.now(UTC).timestamp())
    manually_restricted_id = APPLICANT.id + 1
    async with sessionmaker.begin() as session:
        session.add_all([
            JoinGateRestriction(chat_id=GROUP.id, user_id=user_id, until_timestamp=now + 600)
            for user_id in (APPLICANT.id, manually_restricted_id)
        ])

    async def telegram(bot, method, timeout=None):
        if isinstance(method, GetChatMember):
            duration = 600 if method.user_id == APPLICANT.id else 1200
            return SimpleNamespace(
                status="restricted", is_member=False, until_date=datetime.fromtimestamp(now + duration, UTC),
            )
        assert isinstance(method, RestrictChatMember) and method.user_id == APPLICANT.id
        return True

    async with Bot("777000:fake-token") as bot:
        calls = AsyncMock(side_effect=telegram)
        bot.session.make_request = calls
        assert await release_group_restrictions(bot, GROUP.id) is True
        assert sum(isinstance(call.args[1], RestrictChatMember) for call in calls.await_args_list) == 1
    async with sessionmaker() as session:
        assert await session.get(JoinGateRestriction, (GROUP.id, APPLICANT.id)) is None
        assert await session.get(JoinGateRestriction, (GROUP.id, manually_restricted_id)) is None


@pytest.mark.parametrize("applied", [True, False])
async def test_lift_restriction_reconciles_ambiguous_telegram_timeout(sessionmaker, applied):
    until = int((datetime.now(UTC) + timedelta(days=1)).timestamp())
    async with sessionmaker.begin() as session:
        session.add(JoinGateRestriction(chat_id=GROUP.id, user_id=APPLICANT.id, until_timestamp=until))
    restricted = SimpleNamespace(
        status="restricted", is_member=True, until_date=datetime.fromtimestamp(until, UTC),
    )
    state = SimpleNamespace(status="member") if applied else restricted
    async with Bot("777000:fake-token") as bot:
        bot.get_chat_member = AsyncMock(side_effect=[restricted, state])
        bot.restrict_chat_member = AsyncMock(side_effect=TimeoutError("Telegram response timed out"))
        record = await get_restriction(GROUP.id, APPLICANT.id)
        assert record is not None
        if applied:
            assert await clear_restriction(bot, record) is True
            assert await get_restriction(GROUP.id, APPLICANT.id) is None
        else:
            with pytest.raises(TimeoutError):
                await clear_restriction(bot, record)
            assert await get_restriction(GROUP.id, APPLICANT.id) is not None


async def test_join_request_requires_config_and_approves_members_of_all_channels(sessionmaker):
    async with Bot("777000:fake-token") as bot:
        calls = AsyncMock(side_effect=[SimpleNamespace(status="member"), SimpleNamespace(status="creator"), True, True])
        bot.session.make_request = calls
        dispatcher = _dispatcher()

        await dispatcher.feed_update(bot, _request_update())
        calls.assert_not_awaited()

        await _add_gate(sessionmaker)
        await dispatcher.feed_update(bot, _request_update())
        check_first, check_second, notice, approval = [call.args[1] for call in calls.await_args_list]
        assert isinstance(check_first, GetChatMember) and check_first.chat_id == -1006011
        assert isinstance(check_second, GetChatMember) and check_second.chat_id == -1006012
        assert isinstance(notice, SendMessage) and notice.chat_id == INBOX.id
        assert "频道验证通过" in notice.text and notice.reply_markup is None
        assert isinstance(approval, ApproveChatJoinRequest)
        assert (approval.chat_id, approval.user_id) == (GROUP.id, APPLICANT.id)


@pytest.mark.parametrize("already_in_channels", [False, True])
async def test_join_notice_falls_back_to_applicant_inbox(sessionmaker, already_in_channels):
    await _add_gate(sessionmaker)
    async with Bot("777000:fake-token") as bot:
        unreachable = TelegramForbiddenError(SendMessage(chat_id=INBOX.id, text="通知"), "Forbidden")
        status = "member" if already_in_channels else "left"
        calls = AsyncMock(side_effect=[
            SimpleNamespace(status="member"), SimpleNamespace(status=status), unreachable,
            # Even if the user cannot receive any DM, approve a verified applicant.
            unreachable if already_in_channels else True, True,
        ])
        bot.session.make_request = calls
        await _dispatcher().feed_update(bot, _request_update())
        actions = [call.args[1] for call in calls.await_args_list]
        assert [action.chat_id for action in actions[2:4]] == [INBOX.id, APPLICANT.id]
        assert all(isinstance(action, SendMessage) for action in actions[2:4])
        if already_in_channels:
            assert isinstance(actions[4], ApproveChatJoinRequest)
        else:
            assert len(actions) == 4 and actions[3].reply_markup is not None


async def test_pending_request_sends_channel_links_and_only_applicant_can_recheck(sessionmaker):
    await _add_gate(sessionmaker)
    async with Bot("777000:fake-token") as bot:
        calls = AsyncMock(side_effect=[SimpleNamespace(status="member"), SimpleNamespace(status="left"), True])
        bot.session.make_request = calls
        dispatcher = _dispatcher()
        await dispatcher.feed_update(bot, _request_update())
        prompt = calls.await_args.args[1]
        assert isinstance(prompt, SendMessage) and prompt.chat_id == INBOX.id
        assert "&amp;&lt;交流群&gt;" in prompt.text
        assert "https://t.me/+join_secret" not in prompt.text
        assert "https://t.me/news_for_join" not in prompt.text
        assert "活动频道" not in prompt.text and "公告频道" not in prompt.text
        buttons = [btn for row in prompt.reply_markup.inline_keyboard for btn in row]
        assert [btn.url for btn in buttons if btn.url] == [
            "https://t.me/news_for_join",
            "https://t.me/+join_secret",
        ]

        calls.reset_mock(side_effect=True)
        calls.return_value = True
        other = User(id=73003, is_bot=False, first_name="路人")
        await dispatcher.feed_update(bot, _recheck_update(bot, prompt, user=other))
        calls.assert_awaited_once()
        response = calls.await_args.args[1]
        assert isinstance(response, AnswerCallbackQuery) and response.show_alert

        calls.reset_mock()
        calls.side_effect = [SimpleNamespace(status="member"), SimpleNamespace(status="member"), True, True, True]
        await dispatcher.feed_update(bot, _recheck_update(bot, prompt, update_id=3))
        actions = [call.args[1] for call in calls.await_args_list]
        assert [type(action) for action in actions] == [
            GetChatMember, GetChatMember, ApproveChatJoinRequest, AnswerCallbackQuery, EditMessageText,
        ]
        assert (actions[2].chat_id, actions[2].user_id) == (GROUP.id, APPLICANT.id)
        assert "验证通过" in actions[3].text and actions[4].reply_markup is None


async def test_channel_lookup_failure_leaves_request_pending(sessionmaker):
    await _add_gate(sessionmaker)
    async with Bot("777000:fake-token") as bot:
        missing_permission = TelegramForbiddenError(GetChatMember(chat_id=-1006012, user_id=APPLICANT.id), "Forbidden")
        calls = AsyncMock(side_effect=[SimpleNamespace(status="member"), missing_permission, True])
        bot.session.make_request = calls
        await _dispatcher().feed_update(bot, _request_update())
        assert [type(call.args[1]) for call in calls.await_args_list] == [GetChatMember, GetChatMember, SendMessage]


@pytest.mark.skipif(not hasattr(Bot, "answer_chat_join_request_query"), reason="Requires Bot API 10.5 client")
async def test_assigned_bot_query_queues_before_standard_channel_verification(sessionmaker):
    await _add_gate(sessionmaker)
    update = _request_update(query_id="pending-join")
    async with Bot("777000:fake-token") as bot:
        calls = AsyncMock(side_effect=[True, SimpleNamespace(status="member"), SimpleNamespace(status="left"), True])
        bot.session.make_request = calls
        await _dispatcher().feed_update(bot, update)
        queue, first, second, prompt = [call.args[1] for call in calls.await_args_list]
        assert queue.__api_method__ == "answerChatJoinRequestQuery" and queue.result == "queue"
        assert isinstance(first, GetChatMember) and isinstance(second, GetChatMember)
        assert isinstance(prompt, SendMessage) and prompt.chat_id == INBOX.id


async def test_rule_updated_during_lookup_is_not_approved_using_old_channels(sessionmaker):
    await _add_gate(sessionmaker)

    async def answer_for_old_channel(bot, method, timeout=None):
        if isinstance(method, GetChatMember):
            if method.chat_id == -1006012:
                async with sessionmaker.begin() as session:
                    rule = await session.get(JoinGate, GROUP.id)
                    rule.channels = ["-1006013|https://t.me/new_rules|新要求"]
            return SimpleNamespace(status="member")
        return True

    async with Bot("777000:fake-token") as bot:
        calls = AsyncMock(side_effect=answer_for_old_channel)
        bot.session.make_request = calls
        await _dispatcher().feed_update(bot, _request_update())
        actions = [call.args[1] for call in calls.await_args_list]
        assert [type(action) for action in actions] == [GetChatMember, GetChatMember, SendMessage]
        buttons = [btn for row in actions[-1].reply_markup.inline_keyboard for btn in row]
        assert [btn.url for btn in buttons if btn.url] == ["https://t.me/new_rules"]
        assert "https://t.me/new_rules" not in actions[-1].text and "新要求" not in actions[-1].text


async def test_unverified_member_kicked_after_60s_and_join_message_deleted(sessionmaker):
    await _add_gate(sessionmaker)
    join_service_msg = Update(
        update_id=20,
        message=Message(
            message_id=55,
            date=datetime.now(UTC),
            chat=GROUP,
            from_user=APPLICANT,
            new_chat_members=[APPLICANT],
        ),
    )
    mute_deadline = None

    async def telegram(_bot, method, timeout=None):
        nonlocal mute_deadline
        if isinstance(method, GetChatMember):
            if method.chat_id == GROUP.id and mute_deadline is not None:
                return SimpleNamespace(
                    status="restricted",
                    is_member=True,
                    until_date=datetime.fromtimestamp(mute_deadline, UTC),
                )
            return SimpleNamespace(status="member" if method.chat_id == GROUP.id else "left")
        if isinstance(method, RestrictChatMember):
            mute_deadline = method.until_date
            return True
        if isinstance(method, SendMessage):
            return Message(
                message_id=88,
                date=datetime.now(UTC),
                chat=GROUP,
                from_user=User(id=777000, is_bot=True, first_name="Bot"),
                text=method.text,
                reply_markup=method.reply_markup,
            )
        if isinstance(method, (BanChatMember, UnbanChatMember, DeleteMessage)):
            return True
        raise AssertionError(f"Unexpected call: {method}")

    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = calls = AsyncMock(side_effect=telegram)
        scheduler = GiveawayScheduler(bot)
        dispatcher = _dispatcher(scheduler=scheduler)
        await dispatcher.feed_update(bot, join_service_msg)
        await dispatcher.feed_update(bot, _direct_join())

        async with sessionmaker.begin() as session:
            record = await session.get(JoinGateRestriction, (GROUP.id, APPLICANT.id))
            assert record.prompt_message_id == 88 and record.join_message_id == 55
            record.expires_at = datetime.now(UTC) - timedelta(seconds=1)

        (job,) = scheduler._scheduler.get_jobs()
        await job.func(**job.kwargs)

        actions = [call.args[1] for call in calls.await_args_list]
        assert any(isinstance(a, BanChatMember) and a.user_id == APPLICANT.id for a in actions)
        assert any(
            isinstance(a, UnbanChatMember) and a.user_id == APPLICANT.id and a.only_if_banned
            for a in actions
        )
        deleted_ids = [a.message_id for a in actions if isinstance(a, DeleteMessage)]
        assert deleted_ids == [88, 55]
        async with sessionmaker() as session:
            assert await session.get(JoinGateRestriction, (GROUP.id, APPLICANT.id)) is None


async def test_sweep_cancels_stuck_legacy_and_overdue_verifications_on_startup(sessionmaker):
    await _add_gate(sessionmaker)
    now = datetime.now(UTC)
    legacy_uid = 73010
    fresh_uid = 73011
    until = int((now + timedelta(days=365)).timestamp())
    async with sessionmaker.begin() as session:
        session.add_all([
            JoinGateRestriction(
                chat_id=GROUP.id,
                user_id=legacy_uid,
                until_timestamp=until,
                expires_at=None,
                prompt_message_id=91,
                join_message_id=92,
            ),
            JoinGateRestriction(
                chat_id=GROUP.id,
                user_id=fresh_uid,
                until_timestamp=until,
                expires_at=now + timedelta(seconds=45),
                prompt_message_id=93,
                join_message_id=94,
            ),
        ])

    async def telegram(_bot, method, timeout=None):
        if isinstance(method, GetChatMember):
            assert method.user_id == legacy_uid
            return SimpleNamespace(
                status="restricted",
                is_member=True,
                until_date=datetime.fromtimestamp(until, UTC),
            )
        if isinstance(method, (BanChatMember, UnbanChatMember, DeleteMessage)):
            return True
        raise AssertionError(f"Unexpected call: {method}")

    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = calls = AsyncMock(side_effect=telegram)
        scheduler = GiveawayScheduler(bot)
        kicked = await sweep_unverified_members(bot, scheduler=scheduler, startup=True, limit=1)
        assert kicked == 1
        actions = [call.args[1] for call in calls.await_args_list]
        assert any(isinstance(a, BanChatMember) and a.user_id == legacy_uid for a in actions)
        assert [a.message_id for a in actions if isinstance(a, DeleteMessage)] == [91, 92]
        assert [job.id for job in scheduler._scheduler.get_jobs()] == [
            f"join-verify:{GROUP.id}:{fresh_uid}"
        ]
    async with sessionmaker() as session:
        assert await session.get(JoinGateRestriction, (GROUP.id, legacy_uid)) is None
        assert await session.get(JoinGateRestriction, (GROUP.id, fresh_uid)) is not None


async def test_group_release_resumes_after_failed_page_without_skipping_members(sessionmaker, monkeypatch):
    from collections import Counter

    from bot.services import join_members

    async with sessionmaker.begin() as session:
        session.add_all(JoinGateRestriction(
            chat_id=GROUP.id, user_id=uid, until_timestamp=1234,
        ) for uid in range(1, 19))
    attempts = Counter()

    async def release(bot, row):
        attempts[row.user_id] += 1
        if row.user_id == 5 and attempts[5] == 1:
            return None
        await join_members._delete_row(row.chat_id, row.user_id, row.until_timestamp)
        return True

    monkeypatch.setattr(join_members, "clear_restriction", release)
    assert not await release_group_restrictions(None, GROUP.id)
    assert await release_group_restrictions(None, GROUP.id)
    assert attempts == Counter([*range(1, 19), 5])


async def test_join_message_arriving_after_chat_member_and_late_click_still_kick(sessionmaker):
    await _add_gate(sessionmaker)
    join_service_msg = Update(
        update_id=31,
        message=Message(
            message_id=77,
            date=datetime.now(UTC),
            chat=GROUP,
            from_user=APPLICANT,
            new_chat_members=[APPLICANT],
        ),
    )
    mute_deadline = None

    async def telegram(_bot, method, timeout=None):
        nonlocal mute_deadline
        if isinstance(method, GetChatMember):
            if method.chat_id == GROUP.id and mute_deadline is not None:
                return SimpleNamespace(
                    status="restricted",
                    is_member=True,
                    until_date=datetime.fromtimestamp(mute_deadline, UTC),
                )
            return SimpleNamespace(status="member" if method.chat_id == GROUP.id else "left")
        if isinstance(method, RestrictChatMember):
            mute_deadline = method.until_date
            return True
        if isinstance(method, SendMessage):
            return Message(
                message_id=99,
                date=datetime.now(UTC),
                chat=GROUP,
                from_user=User(id=777000, is_bot=True, first_name="Bot"),
                text=method.text,
                reply_markup=method.reply_markup,
            )
        if isinstance(method, (AnswerCallbackQuery, BanChatMember, UnbanChatMember, DeleteMessage)):
            return True
        raise AssertionError(f"Unexpected call: {method}")

    async with Bot("777000:fake-token") as bot:
        bot.session.make_request = calls = AsyncMock(side_effect=telegram)
        scheduler = GiveawayScheduler(bot)
        dispatcher = _dispatcher(scheduler=scheduler)
        await dispatcher.feed_update(bot, _direct_join())
        await dispatcher.feed_update(bot, join_service_msg)

        prompt = next(
            call.args[1] for call in calls.await_args_list if isinstance(call.args[1], SendMessage)
        )
        prompt_msg = Message(
            chat=GROUP,
            message_id=99,
            date=datetime.now(UTC),
            text=prompt.text,
            from_user=User(id=bot.id, is_bot=True, first_name="Bot"),
            reply_markup=prompt.reply_markup,
        )
        async with sessionmaker.begin() as session:
            record = await session.get(JoinGateRestriction, (GROUP.id, APPLICANT.id))
            assert record.prompt_message_id == 99 and record.join_message_id == 77
            record.expires_at = datetime.now(UTC) - timedelta(seconds=1)

        data = next(
            btn.callback_data
            for row in prompt.reply_markup.inline_keyboard
            for btn in row
            if btn.callback_data is not None
        )
        late_click = Update(
            update_id=32,
            callback_query=CallbackQuery(
                id="32",
                from_user=APPLICANT,
                chat_instance="join",
                data=data,
                message=prompt_msg,
            ),
        )
        await dispatcher.feed_update(bot, late_click)

        actions = [call.args[1] for call in calls.await_args_list]
        assert any(isinstance(a, AnswerCallbackQuery) and "超时" in a.text for a in actions)
        assert any(isinstance(a, BanChatMember) and a.user_id == APPLICANT.id for a in actions)
        assert [a.message_id for a in actions if isinstance(a, DeleteMessage)] == [99, 77]
        assert scheduler._scheduler.get_jobs() == []
    async with sessionmaker() as session:
        assert await session.get(JoinGateRestriction, (GROUP.id, APPLICANT.id)) is None


async def test_unlinked_channel_still_appears_in_prompt_body_without_buttons(sessionmaker):
    async with sessionmaker.begin() as session:
        session.add(
            JoinGate(
                chat_id=GROUP.id,
                title="内部群",
                channels=["-1006019"],
                invite_link="https://t.me/+group_approval",
            )
        )
    async with Bot("777000:fake-token") as bot:
        calls = AsyncMock(side_effect=[SimpleNamespace(status="left"), True])
        bot.session.make_request = calls
        await _dispatcher().feed_update(bot, _request_update())
        prompt = calls.await_args_list[-1].args[1]
        assert isinstance(prompt, SendMessage)
        assert "请加入频道：-1006019" in prompt.text
        buttons = [btn for row in prompt.reply_markup.inline_keyboard for btn in row]
        assert [btn.url for btn in buttons if btn.url] == []
