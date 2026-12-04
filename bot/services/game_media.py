"""Small reusable illustrations for group games."""

from pathlib import Path

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import FSInputFile


_ASSETS = Path(__file__).resolve().parents[1] / "assets" / "cards"
_FILES = {kind: _ASSETS / f"{kind}.jpg" for kind in ("red_packet", "passphrase", "robbery", "tip")}
_photo_ids: dict[tuple[int, str], str] = {}


async def send_game_post(bot, chat_id, kind, caption, **options):
    """Reuse Telegram's photo ID and preserve the game in text-only groups."""
    key = (bot.id, kind)
    path = _FILES[kind]
    cached = _photo_ids.get(key)
    try:
        try:
            sent = await bot.send_photo(
                chat_id=chat_id, photo=cached or FSInputFile(path), caption=caption, **options,
            )
        except TelegramBadRequest as exc:
            if not cached or "file identifier" not in str(exc).lower():
                raise
            _photo_ids.pop(key, None)
            sent = await bot.send_photo(chat_id=chat_id, photo=FSInputFile(path), caption=caption, **options)
    except (TelegramBadRequest, TelegramForbiddenError) as exc:
        reason = str(exc).lower()
        if "chat_send_photos_forbidden" not in reason and "not enough rights to send photos" not in reason:
            raise
        return await bot.send_message(chat_id=chat_id, text=caption, **options), False
    if sent.photo:
        _photo_ids[key] = sent.photo[-1].file_id
    return sent, True
