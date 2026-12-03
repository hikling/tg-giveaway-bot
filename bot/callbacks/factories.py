from __future__ import annotations

from typing import Literal

from aiogram.filters.callback_data import CallbackData

from bot.utils.ids import DatabaseId


class JoinCb(CallbackData, prefix="join"):
    giveaway_id: DatabaseId


class LegacyGuaranteeCb(CallbackData, prefix="baodi"):
    giveaway_id: DatabaseId


class GuaranteeCb(CallbackData, prefix="baodi2"):
    giveaway_id: DatabaseId


class AdminGwCb(CallbackData, prefix="agw"):
    action: str
    giveaway_id: DatabaseId


class ClaimCb(CallbackData, prefix="claim"):
    """Claim button on the winner DM.

    The tier travels as an index, not as its name: tier names are free text
    and would blow past Telegram's 64-byte callback_data limit.
    """

    giveaway_id: DatabaseId
    tier_index: int


class DeliveryCb(CallbackData, prefix="terms"):
    accepted: bool
    owner: DatabaseId
    giveaway_id: DatabaseId | None = None  # None for a points redemption.
    tier_index: int | None = None


class TransferCb(CallbackData, prefix="xfer"):
    action: Literal["yes", "no"]
    owner: DatabaseId
    command_id: DatabaseId


class PoetryCb(CallbackData, prefix="poem"):
    giveaway_id: DatabaseId
    nonce: str
    choice: int


class PrizeDraftCb(CallbackData, prefix="prizedraft"):
    scope: str
    owner: DatabaseId
    token: str
    action: str
