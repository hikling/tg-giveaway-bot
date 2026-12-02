from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey

from bot.draft_storage import DraftStorage


async def test_group_traffic_and_completed_drafts_leave_no_idle_records():
    storage = DraftStorage()
    for uid in range(1000):
        key = StorageKey(bot_id=1, chat_id=-10, user_id=uid)
        assert await storage.get_state(key) is None
        assert await storage.get_data(key) == {}
    assert len(storage.storage) == 0

    draft = FSMContext(storage=storage, key=key)
    await draft.set_state("draft:prizes")
    await draft.update_data(tier="一等奖")
    assert await draft.get_data() == {"tier": "一等奖"}
    await draft.set_data({})
    assert await draft.get_state() == "draft:prizes"
    await draft.clear()
    assert len(storage.storage) == 0
