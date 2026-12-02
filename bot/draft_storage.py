"""Keep in-memory state for active admin drafts only."""

from collections.abc import Mapping
from typing import Any

from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage


class DraftStorage(MemoryStorage):
    async def get_state(self, key: StorageKey) -> str | None:
        # The dispatcher reads state on every message, including group speech.
        record = self.storage.get(key)
        return record.state if record else None

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        record = self.storage.get(key)
        return record.data.copy() if record else {}

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        if isinstance(data, dict) and not data and await self.get_state(key) is None:
            self.storage.pop(key, None)
            return
        await super().set_data(key, data)
