from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.callbacks.factories import GuaranteeCb, JoinCb
from bot.i18n import t


def participate_keyboard(
    giveaway_id: int, lang: str | None = None, *, guarantee: bool = False
) -> InlineKeyboardMarkup:
    join = InlineKeyboardButton(
        text=t("button.join", lang), callback_data=JoinCb(giveaway_id=giveaway_id).pack()
    )
    rows = [[join]]
    if guarantee:
        rows.append([InlineKeyboardButton(
            text="🎁 扣20积分 · 保底1个账户",
            callback_data=GuaranteeCb(giveaway_id=giveaway_id).pack(),
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)
