from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiogram.filters import CommandObject
from aiogram.types import Message as TelegramMessage
from sqlalchemy import select

from bot.db.models import Giveaway, GiveawayPost
from bot.db.repo import add_admin
from bot.handlers.admin_create import ChannelPostCb, GiveawayDraft
from tests.test_named_multi_publish import PostingBot
from tests.test_prize_count_reset import ADMIN, PUBLISH, Message, context, handler


async def test_unchecked_channel_keeps_membership_and_only_sends_to_group(sessionmaker):
    bot = PostingBot()
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(
        status="administrator", can_post_messages=False,
    ))
    async with sessionmaker() as session:
        await add_admin(session, ADMIN)
        await session.commit()
    state = context()
    await state.update_data(title="测试", description="", prizes=[{"name": "奖", "count": 1}])
    await state.set_state(GiveawayDraft.waiting_channels)
    request = Message("@news")
    await handler("step_channels")(request, state, bot)
    toggle = request.responses[-1][1]["reply_markup"].inline_keyboard[0][0]
    assert toggle.text == "☑️ 同时发布到频道"
    off = ChannelPostCb.unpack(toggle.callback_data)
    query = SimpleNamespace(
        from_user=SimpleNamespace(id=ADMIN), answer=AsyncMock(), message=Mock(spec=TelegramMessage),
    )
    query.message.chat = SimpleNamespace(type="private", id=ADMIN)
    query.message.edit_reply_markup = AsyncMock()
    select_scope = handler("set_channel_post", callback=True)

    await select_scope(query, off, state)
    await select_scope(query, off, state)
    assert (await state.get_data())["publish_to_channels"] is False
    assert query.message.edit_reply_markup.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text.startswith("⬜")

    skip = Message("-")
    await handler("step_groups")(skip, state, bot)
    assert await state.get_state() == GiveawayDraft.waiting_groups.state
    assert "至少一个发布群组" in skip.responses[-1][0]
    await handler("step_groups")(Message("@group"), state, bot)
    await select_scope(query, ChannelPostCb(token=off.token, enabled=True), state)
    assert (await state.get_data())["publish_to_channels"] is False
    await handler("step_duration")(Message("满2人"), state)
    await handler("step_codes")(Message("unique-code"), state)
    confirm = Message("/confirm")
    await handler("step_codes")(confirm, state, command=CommandObject(command="confirm"))
    assert "📤 发布位置：上述必加群组" in confirm.responses[-1][0]
    await handler("step_confirm")(
        Message("/publish"), state, bot, SimpleNamespace(schedule=Mock()), command=PUBLISH
    )

    async with sessionmaker() as session:
        gw = await session.scalar(select(Giveaway))
        assert gw.required_channels == ["@news"]
        assert gw.required_groups == ["@group"]
        assert list(await session.scalars(select(GiveawayPost.chat_id))) == [-100222]
    assert [chat for chat, _, _ in bot.sent] == [-100222]


async def test_checked_channel_without_publish_rights_allows_changing_choice():
    state = context()
    bot = PostingBot()
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(
        status="administrator", can_post_messages=False,
    ))
    await state.set_state(GiveawayDraft.waiting_groups)
    await state.update_data(channels=["@news"])
    message = Message("@group")
    await handler("step_groups")(message, state, bot)
    assert "取消勾选" in message.responses[-1][0]
    assert await state.get_state() == GiveawayDraft.waiting_groups.state
