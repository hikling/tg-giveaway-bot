from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram import Bot, Dispatcher
from aiogram.methods import DeleteMessage
from aiogram.types import Chat, Message, Update, User
from sqlalchemy import select

from bot.db.models import PointsAccount, PointsGroup, PrizeCode, ShopAccount
from bot.db.repo import add_admin
from bot.handlers import build_router
from bot.handlers.admin_create import GiveawayDraft
from bot.services.points import balance
from bot.services.scheduler import GiveawayScheduler


async def test_slash_commands_dispatch_permissions_groups_stock_and_drafts(
    sessionmaker, new_giveaway
):
    admin = User(id=1950, first_name="甲", is_bot=False)
    player = User(id=1951, first_name="乙", is_bot=False)
    group = Chat(id=-1003511277189, type="supergroup")
    private = Chat(id=admin.id, type="private")
    gid = await new_giveaway(prize_mode="unique")
    async with sessionmaker() as session:
        await add_admin(session, admin.id)
        await session.commit()

    async with Bot("777000:fake-token") as bot:
        bot.me = AsyncMock(return_value=SimpleNamespace(username="test_bot", active_usernames=None))
        bot.session.make_request = AsyncMock(
            return_value=Message(message_id=100, date=datetime.now(UTC), chat=private)
        )
        dispatcher = Dispatcher(scheduler=GiveawayScheduler(bot))
        dispatcher.include_router(build_router())
        ids = count(1)

        async def send(text, chat=private, user=admin):
            mid = next(ids)
            message = Message(
                message_id=mid, date=datetime.now(UTC), chat=chat, from_user=user, text=text
            )
            await dispatcher.feed_update(bot, Update(update_id=mid, message=message))

        for retired_text in ("帮助", "我的积分", "领奖 123", "新建抽奖", "兑换入库\n已停用"):
            await send(retired_text)
        await send("开启积分", group)
        bot.session.make_request.assert_not_awaited()
        await send("/pointsgroup on", group, player)
        bot.session.make_request.assert_awaited_once()
        deleted = bot.session.make_request.await_args.args[1]
        assert isinstance(deleted, DeleteMessage)
        assert (deleted.chat_id, deleted.message_id) == (group.id, 7)
        async with sessionmaker() as session:
            assert await session.get(PointsGroup, group.id) is None
        await send("/pointsgroup on", group)
        await send("/claim 123", group, player)
        async with sessionmaker() as session:
            assert await session.get(PointsGroup, group.id)
            assert await balance(session, player.id) == 0
        await send(f"/pointsgroup off {group.id}")
        async with sessionmaker() as session:
            assert await session.get(PointsGroup, group.id) is None

        await send("/pointsstock shop\n帐号一 含空格\n帐号二")
        await send(f"/pointsstock {gid}\n帐号三")
        async with sessionmaker() as session:
            guarantee_rows = await session.execute(
                select(PointsAccount.code, PointsAccount.giveaway_id)
            )
            shop_rows = list(await session.scalars(select(ShopAccount.code)))
            assert set(guarantee_rows) == {("帐号三", gid)}
            assert set(shop_rows) == {"帐号一 含空格", "帐号二"}

        state = dispatcher.fsm.get_context(bot=bot, chat_id=admin.id, user_id=admin.id)
        await send("/newgiveaway")
        assert (await state.get_state()).endswith(":waiting_title")
        await send("/list")
        assert (await state.get_state()).endswith(":waiting_title")
        await send("积分")
        assert (await state.get_data())["title"] == "积分"
        await send("/cancel")
        assert await state.get_state() is None
        await send(f"/addcodes {gid} Steam card")
        await send("/confirm")
        assert (await state.get_state()).endswith(":waiting_codes")
        await send("TO-BE-RESET")
        await send("/publish")
        await send("/reset@other_bot")
        assert (await state.get_data())["stock_pending"] == ["TO-BE-RESET"]
        await send("/reset@test_bot")
        assert (await state.get_state()).endswith(":waiting_codes")
        await send("STOCK-CODE")
        await send("/confirm")
        assert await state.get_state() is None
        async with sessionmaker() as session:
            assert list(await session.scalars(select(PrizeCode.code))) == ["STOCK-CODE"]

        await state.set_state(GiveawayDraft.waiting_confirm)
        await state.update_data(end_at_iso=(datetime.now(UTC) + timedelta(hours=1)).isoformat(), channels=[])
        await send("/confirm")
        assert await state.get_state() == GiveawayDraft.waiting_confirm.state
        assert "/publish" in bot.session.make_request.await_args.args[1].text
        await send("/publish")
        assert await state.get_state() == GiveawayDraft.waiting_channels.state
