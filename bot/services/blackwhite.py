"""Secret minority choices. Each confirmed player is stored as [id, name, side]."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.db.models import CardTable
from bot.db.repo import is_blacklisted
from bot.services import points
from bot.utils.esc import esc, user_mention
from bot.utils.ids import DatabaseId

KIND = "黑白"
HOST_WINDOW = timedelta(seconds=15)
ROUND_WINDOW = timedelta(seconds=60)
MAX_PLAYERS = 9
COLORS = {"b": "黑", "w": "白"}


class Choice(CallbackData, prefix="bw"):
    table_id: DatabaseId
    side: Literal["b", "w"]


def opening(table: CardTable) -> tuple[str, InlineKeyboardMarkup]:
    text = "\n".join([
        f"⚫⚪ <b>黑白少数派 · 第 {table.id} 桌</b>",
        f"发起人：{esc(table.host_name)}",
        f"🪙 每人 <b>{points.fmt(table.stake)} 分</b>　·　已入场 <b>{len(table.players)}/{MAX_PLAYERS}</b>",
        "",
        "点击颜色即押分入场，每人只能选一次。开牌前仅自己知道所选颜色。",
        "人数少的一方平分奖池的 90%。不足 3 人、平票或全员同色，全额退分。",
        "",
        "⏳ 发起人请在 15 秒内先选色开局。" if not table.players
        else "⏱ 正在入场 · 满 9 人立即开牌，未满则在开局 60 秒后结算。",
    ])
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⚫ 选黑", callback_data=Choice(table_id=table.id, side="b").pack()),
        InlineKeyboardButton(text="⚪ 选白", callback_data=Choice(table_id=table.id, side="w").pack()),
    ]])
    return text, markup


async def choose(chat_id: int, message_id: int, table_id: int, uid: int, name: str, side: str) -> str:
    if side not in COLORS:
        raise points.RuleError("请选择黑或白。")
    async with points.write() as session:
        table = await session.get(CardTable, table_id)
        now = datetime.now(UTC)
        if not table or table.kind != KIND or not table.active or table.closes_at <= now:
            raise points.RuleError("本桌已停止入场。")
        if table.chat_id != chat_id or not table.message_id or table.message_id != message_id:
            raise points.RuleError("请在本桌原消息上选色。")
        if not table.players and uid != table.host_id:
            raise points.RuleError("请等发起人先选色开局。")
        if await is_blacklisted(session, uid):
            raise points.RuleError("当前无法参加。")
        for player_id, _, chosen in table.players:
            if player_id == uid:
                raise points.RuleError(f"你已选{COLORS[chosen]}，本局已押 {points.fmt(table.stake)} 分。")
        debited = await points.change(session, uid, -table.stake, f"seat:{table.id}:{uid}", "黑白局下注")
        if not debited:
            raise points.RuleError("本局的押分已处理。")
        if not table.players:
            table.closes_at = now + ROUND_WINDOW
        table.players = [*table.players, [uid, " ".join(name.split())[:28] or "玩家", side]]
        # Several simultaneous votes share one public headcount refresh.
        if table.retry_at is None:
            table.retry_at = now
        if len(table.players) == MAX_PLAYERS:
            await settle(session, table)
        return f"你已选{COLORS[side]}，已押 {points.fmt(table.stake)} 分。"


async def settle(session, table: CardTable, *, cancel: bool = False) -> None:
    if not table.active:
        return
    players = table.players
    black = [p for p in players if p[2] == "b"]
    white = [p for p in players if p[2] == "w"]
    board = f"⚫ 黑 {len(black)} 人　｜　⚪ 白 {len(white)} 人"
    pot = table.stake * len(players)
    table.active = None
    table.retry_at = None
    if not players:
        reason = "开局图片未能发布，已撤桌。" if not table.message_id else "发起人未选色，已撤桌。"
        table.result = f"⚫⚪ <b>黑白已散桌 · 第 {table.id} 桌</b>\n{reason}本桌未扣积分。"
        return

    if cancel or len(players) < 3 or len(black) == len(white) or not black or not white:
        for uid, _, _ in players:
            await points.change(session, uid, table.stake, f"void:{table.id}:{uid}", "黑白局退款")
        if cancel or len(players) < 3:
            title = "黑白已散桌"
            reason = "本桌已取消。" if cancel else "到时不足 3 人。"
        else:
            title = "黑白开牌结果"
            reason = board + ("\n双方平票。" if len(black) == len(white) else "\n全员同色。")
        table.result = (
            f"⚫⚪ <b>{title} · 第 {table.id} 桌</b>\n{reason}\n"
            f"每人已退 {points.fmt(table.stake)} 分，抽水 0 分。"
        )
        return

    winners = black if len(black) < len(white) else white
    color = COLORS[winners[0][2]]
    fee = pot // 10
    share, extra = divmod(pot - fee, len(winners))
    bonus_ids = set(secrets.SystemRandom().sample([p[0] for p in winners], extra))
    lines = [
        f"⚫⚪ <b>黑白开牌结果 · 第 {table.id} 桌</b>",
        board,
        f"💰 奖池 {points.fmt(pot)} 分 · 抽水 {points.fmt(fee)} 分",
        "",
        f"🏆 <b>{color}方胜出</b> · 实际到账（含本金）",
    ]
    for uid, name, _ in winners:
        payout = share + int(uid in bonus_ids)
        await points.change(session, uid, payout, f"win:{table.id}:{uid}", "黑白局派奖")
        lines.append(f"• {user_mention(uid, name)}　{points.fmt(payout)} 分")
    if extra:
        lines.append(f"尾差已随机分配，{extra} 位赢家各多得 0.1 分。")
    table.result = "\n".join(lines)
