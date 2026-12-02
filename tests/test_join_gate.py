from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import (
    AnswerCallbackQuery,
    ApproveChatJoinRequest,
    EditMessageText,
    GetChatMember,
    SendMessage,
)
from aiogram.types import CallbackQuery, Chat, ChatJoinRequest, Message, Update, User

from bot.db.models import JoinGate
from bot.handlers import build_router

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


def _dispatcher():
    dispatcher = Dispatcher()
    dispatcher.include_router(build_router())
    return dispatcher


def _request_update(**fields):
    event = ChatJoinRequest(
        chat=GROUP, from_user=APPLICANT, user_chat_id=INBOX.id, date=datetime.now(UTC),
        **fields,
    )
    return Update(update_id=1, chat_join_request=event)


def _recheck_update(bot, prompt, *, user=APPLICANT, update_id=2):
    message = Message(
        chat=INBOX, message_id=9, date=datetime.now(UTC), text="入群验证",
        from_user=User(id=bot.id, is_bot=True, first_name="机器人"),
        reply_markup=prompt.reply_markup,
    )
    data = prompt.reply_markup.inline_keyboard[0][0].callback_data
    return Update(update_id=update_id, callback_query=CallbackQuery(
        id=str(update_id), from_user=user, chat_instance="join", data=data, message=message,
    ))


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
        assert "&amp;&lt;交流群&gt;" in prompt.text and "https://t.me/+join_secret" in prompt.text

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
        assert "https://t.me/new_rules" in actions[-1].text
