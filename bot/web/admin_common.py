from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from functools import wraps
from typing import TypeVar

from aiogram.exceptions import TelegramAPIError
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web
from pydantic import BaseModel, ValidationError

from bot.filters.admin import is_admin
from bot.service_scope import is_service_member

Payload = TypeVar("Payload", bound=BaseModel)
SESSION_LIFETIME = timedelta(hours=8)


class AdminError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


_FIELD_LABELS = {
    "title": "抽奖标题",
    "description": "抽奖说明",
    "channels": "必加频道",
    "groups": "必加群组",
    "publish_to_channels": "同时发布到频道",
    "condition": "开奖条件",
    "prize_mode": "发奖方式",
    "guarantee_codes": "保底账户",
    "tiers": "奖项设置",
    "request_id": "请求标识",
    "codes": "奖品内容",
    "tier": "奖项",
    "action": "操作类型",
    "user_id": "用户编号",
    "reason": "原因",
    "group": "群组",
    "kind": "地点类型",
    "reference": "地点引用",
    "keyword": "关键词",
    "reply": "回复内容",
}

_TIER_SUBFIELD_LABELS = {
    "name": "奖项名称",
    "count": "中奖名额",
    "codes": "独立码",
}


def _field_label(loc: tuple[str | int, ...]) -> str | None:
    if len(loc) >= 3 and loc[0] == "tiers" and isinstance(loc[1], int):
        sub = _TIER_SUBFIELD_LABELS.get(str(loc[2]))
        if sub:
            return f"第 {loc[1] + 1} 档{sub}"
    if loc:
        return _FIELD_LABELS.get(str(loc[-1]))
    return None


def _format_validation_error(exc: ValidationError) -> str:
    """Return a clear field error without echoing submitted secrets."""
    for err in exc.errors():
        err_type = err.get("type", "")
        if err_type == "json_invalid":
            return "提交的数据格式有误，请刷新页面后重试。"
        if err_type == "extra_forbidden":
            return "提交了不支持的字段，请刷新页面后重试。"
        loc = tuple(err.get("loc") or ())
        label = _field_label(loc)
        ctx = err.get("ctx") or {}
        if not label:
            continue
        if err_type in {"missing", "string_too_short", "too_short"}:
            return f"请填写「{label}」。"
        if err_type == "string_too_long" and "max_length" in ctx:
            return f"「{label}」内容过长，最多 {ctx['max_length']} 字。"
        if err_type == "too_long" and "max_length" in ctx:
            return f"「{label}」最多只能设置 {ctx['max_length']} 项。"
        if err_type in {"int_type", "int_parsing", "int_from_float"}:
            return f"「{label}」必须填写整数。"
        if err_type == "greater_than_equal" and "ge" in ctx:
            return f"「{label}」不能小于 {ctx['ge']}。"
        if err_type == "less_than_equal" and "le" in ctx:
            return f"「{label}」不能大于 {ctx['le']}。"
        if err_type in {"uuid_parsing", "uuid_type", "uuid_version"}:
            return f"「{label}」无效，请刷新页面后重试。"
        return f"「{label}」格式或长度有误，请检查后重试。"
    return "填写内容有误，请检查必填项、格式和长度。"


async def read_payload(request: web.Request, schema: type[Payload]) -> Payload:
    if request.content_type != "application/json":
        raise AdminError("请求格式有误。", 415)
    try:
        return schema.model_validate_json(await request.read())
    except ValidationError as exc:
        raise AdminError(_format_validation_error(exc)) from exc


def validate_prize_content(codes: Sequence[str]) -> None:
    # Reserve room for the bot's existing prize delivery message.
    try:
        oversized = any(len(code.encode("utf-16-le")) > 7_800 for code in codes)
    except UnicodeEncodeError as exc:
        raise AdminError("奖品内容包含无效字符。") from exc
    if oversized:
        raise AdminError("每份奖品最多可输入 3900 个字符。")


async def _admin_id(request: web.Request) -> int:
    settings = request.app["settings"]
    scheme, _, init_data = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "tma" or not init_data:
        raise AdminError("请从 Telegram 机器人私聊菜单打开「抽奖管理」。", 401)
    try:
        data = safe_parse_webapp_init_data(settings.bot_token, init_data)
    except ValueError as exc:
        raise AdminError("Telegram 身份验证失败，请关闭后重新打开小程序。", 401) from exc
    age = datetime.now(UTC) - data.auth_date
    if data.user is None or not -timedelta(seconds=60) <= age <= SESSION_LIFETIME:
        raise AdminError("登录已失效，请关闭后重新打开小程序。", 401)
    if not await is_admin(data.user.id, settings.admin_ids):
        raise AdminError("此页面仅供抽奖管理员使用。", 403)
    try:
        member = await is_service_member(request.app["bot"], data.user.id)
    except (TelegramAPIError, TimeoutError) as exc:
        raise AdminError("暂时无法核对服务群成员身份，请稍后重试。", 503) from exc
    if not member:
        raise AdminError("此页面仅供服务群内的管理员使用。", 403)
    return data.user.id


def admin_endpoint(handler):
    @wraps(handler)
    async def authenticated(request: web.Request) -> web.Response:
        try:
            request["admin_id"] = await _admin_id(request)
            response = await handler(request)
        except AdminError as exc:
            response = web.json_response({"error": str(exc)}, status=exc.status)
        except (TelegramAPIError, TimeoutError):
            response = web.json_response(
                {"error": "Telegram 暂时未能完成操作，请检查结果后重试。"}, status=502
            )
        except web.HTTPRequestEntityTooLarge:
            response = web.json_response({"error": "提交的内容太长，请缩短后再试。"}, status=413)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    return authenticated
