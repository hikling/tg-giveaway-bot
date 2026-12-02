from aiogram import F
from aiogram.filters import Command
from aiogram.types import Message

STOCK_CONTROL = Command("confirm", "reset", magic=~F.args)

_BOT_COMMANDS = {
    "start", "help", "lang", "me", "myprizes", "result", "claim", "redeem", "points",
    "pointsgroup", "points7d", "baodi", "pointsstock", "pointsrelease",
    "newgiveaway", "list", "cancel", "confirm", "publish", "reset", "reroll", "gate", "ban", "unban",
    "republish", "retry", "addadmin", "admins", "prizestatus", "reclaim", "addcodes",
}


def draft_input(message: Message) -> bool:
    """Keep bot commands out of pasted draft data, including prize codes."""
    parts = (message.text or message.caption or "").split(maxsplit=1)
    if not parts or not parts[0].startswith("/"):
        return True
    return parts[0][1:].partition("@")[0] not in _BOT_COMMANDS
