from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError

from bot.db.models import Giveaway, GiveawayPost, GiveawayStatus
from bot.services.channels import resolve_publication_targets
from bot.services.giveaway import finalize_and_publish
from bot.services.giveaway_pins import observe_forward, pending_unpin_groups
from bot.services.publication import publish_all, retry_publication
from tests.test_named_multi_publish import PostingBot, new_multi_game


class TypedPostingBot(PostingBot):
    def __init__(self):
        super().__init__()
        self.pin_chat_message = AsyncMock()

    async def send_message(self, chat_id, text, **kwargs):
        sent = await super().send_message(chat_id, text, **kwargs)
        sent.chat.type = "channel" if chat_id == -100111 else "supergroup"
        return sent


async def test_pin_failure_retries_only_the_bot_group_post(sessionmaker):
    bot = TypedPostingBot()
    gw = await new_multi_game()
    bot.pin_chat_message.side_effect = TelegramForbiddenError("pinChatMessage", "missing rights")
    first = await publish_all(bot, gw.id)
    assert first.sent == 2 and not first.failed and first.pin_pending == ("交流群",)
    async with sessionmaker() as session:
        group = await session.get(GiveawayPost, (gw.id, -100222))
        channel = await session.get(GiveawayPost, (gw.id, -100111))
        assert group.pin_pending and not channel.pin_pending
    pin = {"chat_id": -100222, "message_id": group.message_id, "disable_notification": True}
    bot.pin_chat_message.assert_awaited_once_with(**pin)
    bot.pin_chat_message.side_effect = None
    result = await publish_all(bot, gw.id)
    assert not result.pin_pending
    await publish_all(bot, gw.id)
    assert len(bot.sent) == 2
    assert bot.pin_chat_message.await_count == 2
    bot.pin_chat_message.assert_awaited_with(**pin)


async def test_channel_is_still_validated_when_used_for_membership_only():
    bot = PostingBot()
    bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(
        status="administrator", can_post_messages=False,
    ))
    targets = await resolve_publication_targets(
        bot, ["@news"], ["@group"], publish_to_channels=False,
    )
    assert [target.chat_id for target in targets] == [-100222]
    with pytest.raises(ValueError, match="发布消息权限"):
        await resolve_publication_targets(bot, ["@news"], ["@group"])
    with pytest.raises(ValueError, match="群组"):
        await resolve_publication_targets(bot, ["@news"], [], publish_to_channels=False)
    with pytest.raises(ValueError, match="类型不符"):
        await resolve_publication_targets(bot, ["@group"], ["@group"], publish_to_channels=False)


async def test_channel_result_forwards_can_be_unpinned_after_draw_without_republishing(sessionmaker):
    bot = TypedPostingBot()
    bot.unpin_chat_message = AsyncMock()
    gw = await new_multi_game()
    await publish_all(bot, gw.id)
    # The automatic copy can be delivered before Telegram returns the channel send receipt.
    send = bot.send_message
    copies = []

    async def send_with_automatic_forward(chat_id, text, **kwargs):
        sent = await send(chat_id, text, **kwargs)
        if sent.chat.type == "channel":
            copy = (-100222, 100 + sent.message_id)
            copies.append(copy)
            await observe_forward(bot, (chat_id, sent.message_id), copy)
        return sent

    bot.send_message = send_with_automatic_forward
    bot.unpin_chat_message.side_effect = TelegramForbiddenError("unpinChatMessage", "missing rights")
    async with sessionmaker.begin() as session:
        (await session.get(Giveaway, gw.id)).end_at = datetime.now(UTC) - timedelta(seconds=1)
    await finalize_and_publish(gw.id, bot)
    assert len(copies) == 1
    async with sessionmaker() as session:
        assert (await session.get(Giveaway, gw.id)).status == GiveawayStatus.finished
        assert await pending_unpin_groups(session, gw.id) == {-100222}
    bot.unpin_chat_message.side_effect = None
    posts_sent = len(bot.sent)
    result = await retry_publication(bot, gw.id)
    assert not result.discussion_pending
    assert len(bot.sent) == posts_sent
    bot.pin_chat_message.assert_awaited_once()
    bot.unpin_chat_message.assert_awaited_with(chat_id=copies[0][0], message_id=copies[0][1])
