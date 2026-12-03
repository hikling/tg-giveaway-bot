import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import AnswerCallbackQuery, EditMessageCaption, SendPhoto
from aiogram.types import CallbackQuery, Chat, FSInputFile, Message, Update, User
from sqlalchemy import func, select

from bot.db.base import get_engine, init_db
from bot.db.models import CardTable, PointsEntry, PointsGroup
from bot.db.repo import ban_user
from bot.main import build_dispatcher
from bot.service_scope import GROUP_ID
from bot.services import blackwhite, cards, points
from bot.services.scheduler import GiveawayScheduler
from tests.test_card_posts import photo_bot
from tests.test_points import game_setup


async def start_table(bot, *, stake=2):
    tid = await cards.open_table(-1, 7, blackwhite.KIND, stake, 1, "发起人")
    await cards.publish(bot, tid)
    return tid


async def choose(tid, uid, side):
    return await blackwhite.choose(-1, 100, tid, uid, f"玩家{uid}", side)


async def expire_table(tid):
    async with points.write() as session:
        (await session.get(CardTable, tid)).closes_at = datetime.now(UTC) - timedelta(seconds=1)


async def test_command_posts_its_own_photo_then_confirms_color_privately(sessionmaker):
    async with points.write() as session:
        session.add(PointsGroup(chat_id=GROUP_ID))
        for uid in (1, 2):
            await points.change(session, uid, 50, f"fund:{uid}", "测试")
    group = Chat(id=GROUP_ID, type="supergroup")
    people = [User(id=1, is_bot=False, first_name="<群主>"), User(id=2, is_bot=False, first_name="小林")]
    now = datetime.now(UTC)
    post = Message(chat=group, message_id=100, date=now)
    async with Bot("7823123:fake-token") as bot:
        bot.session.make_request = sender = AsyncMock(return_value=post)
        bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
        dp = build_dispatcher(bot)
        dp["scheduler"] = GiveawayScheduler(bot)
        command = Message(chat=group, from_user=people[0], date=now, message_id=7, text="黑白 2")
        await dp.feed_update(bot, Update(update_id=1, message=command))
        assert sender.await_count == 1
        opening = sender.await_args.args[1]
        assert isinstance(opening, SendPhoto) and opening.show_caption_above_media is False
        assert isinstance(opening.photo, FSInputFile) and opening.photo.path.name == "blackwhite.jpg"
        assert opening.photo.path.read_bytes().startswith(b"\xff\xd8")
        assert "&lt;群主&gt;" in opening.caption and "0/9" in opening.caption and "15 秒" in opening.caption
        buttons = opening.reply_markup.inline_keyboard[0]
        assert [b.text for b in buttons] == ["⚫ 选黑", "⚪ 选白"]

        async def press(actor, button, update_id):
            query = CallbackQuery(id=str(update_id), from_user=actor, chat_instance="test",
                                  data=button.callback_data, message=post)
            await dp.feed_update(bot, Update(update_id=update_id, callback_query=query))
            ack = sender.await_args.args[1]
            assert isinstance(ack, AnswerCallbackQuery) and ack.show_alert
            return ack.text

        assert "等发起人" in await press(people[1], buttons[0], 2)
        assert "你已选白，已押 2 分" in await press(people[0], buttons[1], 3)
        assert "你已选白" in await press(people[0], buttons[0], 4)
        assert "你已选黑，已押 2 分" in await press(people[1], buttons[0], 5)
        await cards.announce_pending(bot)
        caption = sender.await_args.args[1]
        assert isinstance(caption, EditMessageCaption) and caption.message_id == post.message_id
        assert "2/9" in caption.caption and "60 秒" in caption.caption
        assert all(secret not in caption.caption for secret in ("你已选", "黑 1 人", "白 1 人", "小林"))
        assert caption.reply_markup == opening.reply_markup
        calls = sender.await_count
        await cards.announce_pending(bot)
        assert sender.await_count == calls
    async with sessionmaker() as session:
        assert [await points.balance(session, p.id) for p in people] == [30, 30]


async def test_host_must_start_within_15_seconds_and_games_share_the_slot(sessionmaker):
    await game_setup(2)
    bot = photo_bot(1100)
    before = datetime.now(UTC)
    tid = await start_table(bot)
    async with sessionmaker() as session:
        table = await session.get(CardTable, tid)
        assert before + blackwhite.HOST_WINDOW <= table.closes_at <= datetime.now(UTC) + blackwhite.HOST_WINDOW
        assert table.players == [] and await points.balance(session, 1) == 200
    with pytest.raises(points.RuleError, match="已有一桌"):
        await cards.open_table(-2, 3, cards.BULL_KIND, 1, 2, "乙")
    with pytest.raises(points.RuleError, match="原消息"):
        await blackwhite.choose(-1, 101, tid, 1, "发起人", "w")
    with pytest.raises(points.RuleError, match="原消息"):
        await blackwhite.choose(-2, 100, tid, 1, "发起人", "w")
    with pytest.raises(points.RuleError, match="已停止报名"):
        await cards.join_table(-1, tid, 1, "发起人", message_id=100)
    await expire_table(tid)
    with pytest.raises(points.RuleError, match="已停止入场"):
        await choose(tid, 1, "b")
    await cards.tick(bot)
    assert "本桌未扣积分" in bot.edit_message_caption.await_args.kwargs["caption"]
    bull = await cards.open_table(-1, 9, cards.BULL_KIND, 1, 1, "甲")
    with pytest.raises(points.RuleError, match="已有一桌"):
        await cards.open_table(-1, 10, blackwhite.KIND, 2, 2, "乙")
    await cards.publish(bot, bull)
    assert bot.send_photo.await_args.args[1].path.name == "niuniu.jpg"
    with pytest.raises(points.RuleError, match="已停止入场"):
        await choose(bull, 1, "w")


@pytest.mark.parametrize(("black_count", "winning_side", "credits"), [
    (6, "白", [54, 54, 54]),
    (4, "黑", [40, 40, 41, 41]),
])
async def test_full_table_settles_immediately_and_divides_only_the_net_pool(
    sessionmaker, black_count, winning_side, credits,
):
    await game_setup(9)
    bot = photo_bot(1200 + black_count)
    tid = await start_table(bot)
    for uid in range(1, 10):
        await choose(tid, uid, "b" if uid <= black_count else "w")
    await asyncio.gather(cards.tick(bot), cards.announce_pending(bot))
    bot.send_message.assert_awaited_once()
    async with sessionmaker() as session:
        table = await session.get(CardTable, tid)
        assert table.active is None and table.announced and f"{winning_side}方胜出" in table.result
        assert f"黑 {black_count} 人" in table.result and f"白 {9 - black_count} 人" in table.result
        assert "奖池 18 分 · 抽水 1.8 分" in table.result
        wins = list(await session.scalars(select(PointsEntry).where(PointsEntry.reason == "黑白局派奖")))
        assert sorted(row.units for row in wins) == credits
        winners = list(range(1, black_count + 1)) if winning_side == "黑" else list(range(black_count + 1, 10))
        assert sorted(row.user_id for row in wins) == winners
        for row in wins:
            assert f"玩家{row.user_id}</a>　{points.fmt(row.units)} 分" in table.result
        assert sum([await points.balance(session, uid) for uid in range(1, 10)]) == 1800 - 18
    assert bot.send_message.await_args.args[1] == table.result
    bot.delete_message.assert_awaited_once_with(chat_id=-1, message_id=100)


@pytest.mark.parametrize(("sides", "expected"), [
    ("b", "不足 3 人"), ("bw", "不足 3 人"), ("bwbw", "双方平票"), ("wwwwwwwww", "全员同色"),
])
async def test_void_rounds_refund_each_player_once_without_a_fee(sessionmaker, sides, expected):
    await game_setup(len(sides))
    bot = photo_bot(1300 + len(sides))
    tid = await start_table(bot)
    for uid, side in enumerate(sides, 1):
        await choose(tid, uid, side)
    await expire_table(tid)
    await asyncio.gather(cards.settle_due(), cards.settle_due(restart=True))
    async with sessionmaker() as session:
        table = await session.get(CardTable, tid)
        assert table.active is None and expected in table.result and "抽水 0 分" in table.result
        assert all([await points.balance(session, uid) == 200 for uid in range(1, len(sides) + 1)])
        assert await session.scalar(select(func.count()).select_from(PointsEntry)
                                    .where(PointsEntry.reason == "黑白局退款")) == len(sides)


async def test_live_votes_survive_restart_then_pay_out_at_original_deadline(sessionmaker):
    await game_setup(3)
    bot = photo_bot(1400)
    tid = await start_table(bot)
    before = datetime.now(UTC)
    await choose(tid, 1, "w")
    async with sessionmaker() as session:
        deadline = (await session.get(CardTable, tid)).closes_at
    assert before + blackwhite.ROUND_WINDOW <= deadline <= datetime.now(UTC) + blackwhite.ROUND_WINDOW
    await choose(tid, 2, "b")
    url = get_engine().url.render_as_string()
    await get_engine().dispose()
    await init_db(url)
    await cards.settle_due(restart=True)
    await cards.announce_pending(bot)
    assert "2/9" in bot.edit_message_caption.await_args.kwargs["caption"]
    async with points.write() as session:
        table = await session.get(CardTable, tid)
        assert table.active and table.closes_at == deadline
    await choose(tid, 3, "b")
    await expire_table(tid)
    await cards.tick(bot, restart=True)
    await cards.tick(bot, restart=True)
    bot.send_message.assert_awaited_once()
    async with points.write() as session:
        assert [await points.balance(session, uid) for uid in (1, 2, 3)] == [234, 180, 180]


async def test_competing_choices_and_last_seat_only_debit_committed_players(sessionmaker):
    await game_setup(10)
    tid = await start_table(photo_bot(1500))
    first = await asyncio.gather(choose(tid, 1, "b"), choose(tid, 1, "w"), return_exceptions=True)
    assert sum(isinstance(res, points.RuleError) for res in first) == 1
    for uid in range(2, 9):
        await choose(tid, uid, "w" if uid % 2 == 0 else "b")
    last = await asyncio.gather(choose(tid, 9, "b"), choose(tid, 10, "b"), return_exceptions=True)
    assert sum(isinstance(res, points.RuleError) for res in last) == 1
    async with sessionmaker() as session:
        table = await session.get(CardTable, tid)
        assert not table.active and len({p[0] for p in table.players}) == 9
        assert await session.scalar(select(func.count()).select_from(PointsEntry)
                                    .where(PointsEntry.reason == "黑白局下注")) == 9
        outsider = 9 if isinstance(last[0], points.RuleError) else 10
        assert await points.balance(session, outsider) == 200


async def test_failed_multiwinner_settlement_rolls_back_and_can_be_retried(sessionmaker, monkeypatch):
    await game_setup(9)
    tid = await start_table(photo_bot(1501))
    for uid in range(1, 9):
        await choose(tid, uid, "b" if uid <= 6 else "w")
    change = points.change

    async def interrupted(session, uid, units, key, reason):
        applied = await change(session, uid, units, key, reason)
        if reason == "黑白局派奖" and uid == 8:
            raise RuntimeError("interrupted settlement")
        return applied

    with monkeypatch.context() as patch:
        patch.setattr(points, "change", interrupted)
        with pytest.raises(RuntimeError, match="interrupted settlement"):
            await choose(tid, 9, "w")
    async with sessionmaker() as session:
        table = await session.get(CardTable, tid)
        assert table.active and not table.result and len(table.players) == 8
        assert await points.balance(session, 9) == 200
        assert await points.balance(session, 7) == 180
        assert not await session.scalar(select(PointsEntry.key).where(PointsEntry.reason == "黑白局派奖"))
    await choose(tid, 9, "w")
    async with sessionmaker() as session:
        assert all([await points.balance(session, uid) == 234 for uid in (7, 8, 9)])


async def test_delayed_headcount_does_not_delay_a_finished_round(sessionmaker):
    await game_setup(3)
    bot = photo_bot(1502)
    tid = await start_table(bot)
    await choose(tid, 1, "b")
    bot.edit_message_caption.side_effect = TimeoutError()
    await cards.announce_pending(bot)
    async with sessionmaker() as session:
        assert (await session.get(CardTable, tid)).retry_at is not None
    await choose(tid, 2, "w")
    await choose(tid, 3, "w")
    await expire_table(tid)
    await cards.tick(bot)
    assert "黑方胜出" in bot.send_message.await_args.args[1]
    async with sessionmaker() as session:
        assert await points.balance(session, 1) == 234


async def test_failed_upload_or_disabled_points_never_keep_players_stakes(sessionmaker):
    await game_setup(3)
    bot = photo_bot(1600)
    with pytest.raises(points.RuleError, match="不足"):
        await cards.open_table(-1, 1, blackwhite.KIND, 2, 999, "没有积分")
    tid = await cards.open_table(-1, 1, blackwhite.KIND, 2, 1, "甲")
    bot.send_photo.side_effect = TelegramForbiddenError("sendPhoto", "CHAT_SEND_PHOTOS_FORBIDDEN")
    with pytest.raises(TelegramForbiddenError):
        await cards.publish(bot, tid)
    bot.send_message.assert_not_awaited()
    async with sessionmaker() as session:
        assert not (await session.get(CardTable, tid)).active and await points.balance(session, 1) == 200
    bot.send_photo.side_effect = None
    second = await start_table(bot)
    await choose(second, 1, "w")
    async with points.write() as session:
        await ban_user(session, 2)
    with pytest.raises(points.RuleError, match="无法参加"):
        await choose(second, 2, "w")
    with pytest.raises(points.RuleError, match="不足"):
        await choose(second, 999, "w")
    await choose(second, 3, "b")
    async with points.write() as session:
        await cards.close_group_table(session, -1)
        await cards.close_group_table(session, -1)
    async with sessionmaker() as session:
        assert all([await points.balance(session, uid) == 200 for uid in (1, 2, 3)])


async def test_interrupted_tie_refund_retries_after_restart_and_failed_notice(sessionmaker, monkeypatch):
    await game_setup(4)
    bot = photo_bot(1710)
    tid = await start_table(bot, stake=20)
    for uid, side in enumerate("bwbw", 1):
        await choose(tid, uid, side)
    await expire_table(tid)
    change = points.change

    async def interrupt_refund(session, uid, units, key, reason):
        applied = await change(session, uid, units, key, reason)
        if reason == "黑白局退款" and uid == 2:
            raise RuntimeError("refund interrupted")
        return applied

    with monkeypatch.context() as patch:
        patch.setattr(points, "change", interrupt_refund)
        with pytest.raises(RuntimeError, match="refund interrupted"):
            await cards.settle_due()
    async with sessionmaker() as session:
        assert (await session.get(CardTable, tid)).active
        assert all([await points.balance(session, uid) == 0 for uid in range(1, 5)])
        assert not await session.scalar(select(PointsEntry.key).where(PointsEntry.reason == "黑白局退款"))

    url = get_engine().url.render_as_string()
    await get_engine().dispose()
    await init_db(url)
    await asyncio.gather(cards.settle_due(restart=True), cards.settle_due())
    bot.send_message.side_effect = TimeoutError()
    await cards.announce_pending(bot)
    assert bot.send_message.await_count == 1
    async with points.write() as session:
        table = await session.get(CardTable, tid)
        assert not table.active and not table.announced and "双方平票" in table.result
        table.retry_at = datetime.now(UTC) - timedelta(seconds=1)
    bot.send_message.side_effect = None
    await asyncio.gather(cards.tick(bot, restart=True), cards.announce_pending(bot))
    assert bot.send_message.await_count == 2
    async with points.write() as session:
        assert (await session.get(CardTable, tid)).announced
        rows = (await session.execute(
            select(PointsEntry.reason, PointsEntry.user_id, PointsEntry.units)
            .where(PointsEntry.reason.in_(["黑白局下注", "黑白局退款", "黑白局派奖"]))
        )).all()
        expected = [(reason, uid, units) for uid in range(1, 5)
                    for reason, units in (("黑白局下注", -200), ("黑白局退款", 200))]
        assert sorted(rows) == sorted(expected)
        assert all([await points.balance(session, uid) == 200 for uid in range(1, 5)])


async def test_cancel_and_timeout_cannot_both_credit_the_same_round(sessionmaker):
    await game_setup(5)
    tid = await start_table(photo_bot(1711), stake=1)
    for uid, side in enumerate("bbwww", 1):
        await choose(tid, uid, side)
    await expire_table(tid)

    async def cancel():
        async with points.write() as session:
            await cards.close_group_table(session, -1)

    await asyncio.gather(cards.settle_due(), cancel(), cards.settle_due(restart=True))
    with pytest.raises(points.RuleError, match="已停止入场"):
        await choose(tid, 1, "w")
    async with sessionmaker() as session:
        table = await session.get(CardTable, tid)
        assert not table.active
        credits = (await session.execute(
            select(PointsEntry.user_id, PointsEntry.reason, PointsEntry.units)
            .where(PointsEntry.reason.in_(["黑白局退款", "黑白局派奖"]))
            .order_by(PointsEntry.user_id)
        )).all()
        if "取消" in table.result:
            assert credits == [(uid, "黑白局退款", 10) for uid in range(1, 6)]
        else:
            assert "黑方胜出" in table.result
            assert [(uid, reason) for uid, reason, _ in credits] == [(1, "黑白局派奖"), (2, "黑白局派奖")]
            assert sorted(units for _, _, units in credits) == [22, 23]
        paid = {uid: units for uid, _, units in credits}
        for uid in range(1, 6):
            assert await points.balance(session, uid) == 190 + paid.get(uid, 0)
