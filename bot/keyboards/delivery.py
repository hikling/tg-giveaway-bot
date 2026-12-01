from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.callbacks.factories import DeliveryCb
from bot.i18n import t


def delivery_keyboard(
    uid: int, giveaway_id: int | None = None, tier_index: int | None = None
) -> InlineKeyboardMarkup:
    rows = []
    for accepted, label in [(True, "delivery.accept"), (False, "delivery.decline")]:
        data = DeliveryCb(
            accepted=accepted, owner=uid, giveaway_id=giveaway_id, tier_index=tier_index
        )
        rows.append([InlineKeyboardButton(text=t(label), callback_data=data.pack())])
    return InlineKeyboardMarkup(inline_keyboard=rows)
