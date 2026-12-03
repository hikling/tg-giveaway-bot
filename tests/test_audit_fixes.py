from __future__ import annotations

import hmac
import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select

from bot.db.models import Giveaway, GiveawayAnnouncement, GiveawayStatus
from bot.db.repo import GiveawayView, log_winners
from bot.services import notifier
from bot.settings import Settings
from bot.utils.timeparse import parse_draw_condition, parse_end_at
from bot.web.routes import register_web_routes
from tests.conftest import ADMIN_ID

BOT_TOKEN = "123456789:AAHunit-test-token-not-real"


def _signed_init_data(user_id: int) -> str:
    payload = {
        "auth_date": str(int(datetime.now(UTC).timestamp())),
        "query_id": "AAEAAAE",
        "user": json.dumps({"id": user_id, "first_name": "Admin"}, separators=(",", ":")),
    }
    check = "\n".join(f"{k}={v}" for k, v in sorted(payload.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    payload["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(payload)


def _headers(user_id: int = ADMIN_ID) -> dict[str, str]:
    return {"Authorization": f"tma {_signed_init_data(user_id)}"}


def _draft_payload(**overrides):
    base = {
        "title": "年末抽奖",
        "description": "",
        "channels": "@chan",
        "groups": "",
        "publish_to_channels": True,
        "condition": "30分钟",
        "prize_mode": "unique",
        "guarantee_codes": "",
        "tiers": [{"name": "一等奖", "count": 1, "codes": "SECRET_CODE_VALUE"}],
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_mini_app_validation_reports_exact_field_without_leaking_codes(sessionmaker):
    app = web.Application()
    app["settings"] = Settings(
        _env_file=None,
        bot_token=BOT_TOKEN,
        admin_ids=[ADMIN_ID],
        mini_app_base_url="https://mini.example.com",
    )
    app["bot"] = AsyncMock()
    app["bot"].get_chat_member.return_value = SimpleNamespace(status="member")
    app["scheduler"] = SimpleNamespace(schedule=lambda *a, **kw: None, cancel=lambda *a, **kw: None)
    register_web_routes(app)

    async with TestClient(TestServer(app)) as client:
        cases = [
            (_draft_payload(title="   "), "「抽奖标题」"),
            (_draft_payload(condition=""), "「开奖条件」"),
            (_draft_payload(tiers=[{"name": "   ", "count": 1, "codes": ""}]), "「第 1 档奖项名称」"),
            (_draft_payload(tiers=[{"name": "一等奖", "count": 0, "codes": ""}]), "「第 1 档中奖名额」不能小于 1"),
            (_draft_payload(tiers=[{"name": "一等奖", "count": 1.5, "codes": ""}]), "「第 1 档中奖名额」必须填写整数"),
            (_draft_payload(tiers=[{"name": "一等奖", "count": None, "codes": ""}]), "「第 1 档中奖名额」必须填写整数"),
            (_draft_payload(tiers=[{"name": f"T{i}", "count": 1, "codes": ""} for i in range(41)]), "「奖项设置」最多只能设置 40 项"),
            (_draft_payload(channels="@a" * 2100), "「必加频道」内容过长"),
            (
                _draft_payload(tiers=[{"name": "一等奖", "count": 1, "codes": "SECRET_CODE_" * 6000}]),
                "「第 1 档独立码」内容过长",
            ),
        ]
        for payload, expected in cases:
            resp = await client.post("/admin/api/create/preview", json=payload, headers=_headers())
            assert resp.status == 400
            data = await resp.json()
            assert expected in data["error"]
            assert "SECRET_CODE" not in data["error"]

        bad_pub = {**_draft_payload(), "request_id": "invalid-uuid"}
        resp = await client.post("/admin/api/create", json=bad_pub, headers=_headers())
        assert resp.status == 400
        assert "「请求标识」无效" in (await resp.json())["error"]


def test_parse_datetime_local_with_seconds():
    dt = parse_end_at("2026-12-03T20:15:30", "Asia/Shanghai")
    assert dt == datetime(2026, 12, 3, 12, 15, 30, tzinfo=UTC)
    parsed = parse_draw_condition("2026-12-03T20:15:30或满50人", "Asia/Shanghai")
    assert parsed == ("either", datetime(2026, 12, 3, 12, 15, 30, tzinfo=UTC), 50)


@pytest.mark.asyncio
async def test_announcement_falls_back_when_reply_target_was_deleted(sessionmaker):
    now = datetime.now(UTC)
    async with sessionmaker() as s:
        gw = Giveaway(
            creator_id=ADMIN_ID,
            title="Reroll",
            description="",
            prize_tiers=[{"name": "一等奖", "count": 1}],
            required_channels=["@c1"],
            required_groups=[],
            end_at=now - timedelta(minutes=1),
            status=GiveawayStatus.finished,
            prize_mode="unique",
            publishing=False,
            draw_seed="a" * 64,
            draw_commit="b" * 64,
        )
        s.add(gw)
        await s.flush()
        await log_winners(s, gw.id, [(1001, "一等奖")])
        view = GiveawayView.of(gw)
        await notifier.queue_announcement(s, view, 1, shortfalls=(), pool_digest="c" * 64)
        s.add(GiveawayAnnouncement(giveaway_id=gw.id, chat_id=-100123, reply_to_message_id=55, body="开奖结果"))
        await s.commit()
        gid = gw.id

    fake_bot = AsyncMock()
    sent_calls = []

    async def send_message(chat_id, text, **kwargs):
        sent_calls.append(kwargs)
        if kwargs.get("reply_to_message_id") is not None:
            raise TelegramBadRequest(
                SendMessage(chat_id=chat_id, text=text),
                "Bad Request: message to be replied not found",
            )
        return SimpleNamespace(message_id=99, chat=SimpleNamespace(type="supergroup"))

    fake_bot.send_message = send_message
    await notifier._publish_announcements(fake_bot, gid)

    assert len(sent_calls) == 2
    assert sent_calls[0].get("reply_to_message_id") == 55
    assert "reply_to_message_id" not in sent_calls[1]
    async with sessionmaker() as s:
        remaining = list(await s.scalars(select(GiveawayAnnouncement)))
        assert remaining == []


@pytest.mark.asyncio
async def test_announcement_keeps_retry_on_unrelated_bad_request(sessionmaker):
    now = datetime.now(UTC)
    async with sessionmaker() as s:
        gw = Giveaway(
            creator_id=ADMIN_ID,
            title="BadChat",
            description="",
            prize_tiers=[{"name": "一等奖", "count": 1}],
            required_channels=["@c1"],
            required_groups=[],
            end_at=now - timedelta(minutes=1),
            status=GiveawayStatus.finished,
            prize_mode="none",
            publishing=False,
        )
        s.add(gw)
        await s.flush()
        s.add(GiveawayAnnouncement(giveaway_id=gw.id, chat_id=-100999, reply_to_message_id=10, body="结果"))
        await s.commit()
        gid = gw.id

    fake_bot = AsyncMock()
    fake_bot.send_message = AsyncMock(
        side_effect=TelegramBadRequest(
            SendMessage(chat_id=-100999, text="结果"),
            "Bad Request: chat not found",
        )
    )
    await notifier._publish_announcements(fake_bot, gid)

    assert fake_bot.send_message.await_count == 1
    async with sessionmaker() as s:
        remaining = list(await s.scalars(select(GiveawayAnnouncement)))
        assert len(remaining) == 1
