"""鲸醒管理页的后端接口（页面在 pages/wake）。

管理员在这里做四件事：看当前醒着还是睡着、管理拉黑名单并解封（逃生口，
聊天里没有对应指令）、看待唤醒并取消、按时间段与动作筛选行动记录。

接口约定照鲸群记忆的管理页：
    - 只用 GET / POST；成功返回 {"status": "ok", "message": "", "data": {...}}，
      失败返回 {"status": "error", "message": "原因", "data": {}}，HTTP 状态码
      一律 200（面板把 status=error 转成页面里的报错文案）。
    - 解封与取消都走聊天工具用的同一套逻辑，行动记录由那一处统一写。
    - 行动记录包含动作、会话、对方、操作人与原因，不含消息正文与记忆正文。

AstrBot 更早的版本没有 register_web_api，这里静默跳过注册，聊天功能照常。

关于卸载清理：AstrBot 4.29.4 的 ``register_web_api`` 会按
``route + methods`` 替换同一条路由，但没有公开的注销接口。插件卸载/重载时
这里按 ``context.registered_web_apis`` 里自己的路由前缀清理旧实例，避免旧
实例继续响应请求。``registered_web_apis`` 是 ``Context`` 上的公开属性（加下
划线开头的才是内部属性），不是额外的非公开 import；J0 允许的唯一非公开
import 仍然只有 ``session_lock_manager``。
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from astrbot.api import logger

from .core.store import (
    ACTION_LABELS,
    DEFAULT_LOG_LIMIT,
    MAX_LOG_LIMIT,
    OPERATOR_DASHBOARD,
    BlockRecord,
    ActionRecord,
    format_ts,
    parse_time,
    read_action_keep_days,
)

if TYPE_CHECKING:
    from .main import WhaleWakePlugin

try:  # v4.26 起的插件 Web API 请求对象
    from astrbot.api.web import request as _plugin_request
except ImportError:  # 更早的版本走 Quart
    _plugin_request = None

PLUGIN_NAME = "astrbot_plugin_whale_wake"
ROUTE_PREFIX = f"/{PLUGIN_NAME}/"
LOG_PREFIX = "[whale_wake] "


class ApiError(Exception):
    """可以直接展示给管理员的错误。"""


def _ok(data: Any = None, message: str = "") -> dict:
    data = {} if data is None else data
    if message and isinstance(data, dict):
        data.setdefault("message", message)
    return {"status": "ok", "message": message, "data": data}


def _error(message: str) -> dict:
    return {"status": "error", "message": message, "data": {}}


def _query(name: str, default: str = "") -> str:
    if _plugin_request is not None:
        value = _plugin_request.query.get(name, default)
    else:
        from quart import request

        value = request.args.get(name, default)
    return str(value if value is not None else default)


async def _body() -> dict:
    if _plugin_request is not None:
        data = await _plugin_request.json(default={})
    else:
        from quart import request

        data = await request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _text(raw: Any, limit: int | None = None) -> str:
    value = str(raw if raw is not None else "")
    return value[:limit] if limit else value


def _block_info(record: BlockRecord) -> dict:
    return {
        "platformId": record.platform_id,
        "senderId": record.sender_id,
        "peerName": record.peer_name,
        "reason": record.reason,
        "createdAt": format_ts(record.created_at),
    }


def _action_info(record: ActionRecord) -> dict:
    return {
        "id": record.id,
        "time": format_ts(record.ts),
        "action": record.action,
        "label": record.label,
        "platformId": record.platform_id,
        "umo": record.umo,
        "peerName": record.peer_name,
        "peerId": record.peer_id,
        "actorName": record.actor_name,
        "target": record.target,
        "reason": record.reason,
    }


class WakeDashboard:
    """把管理页接口挂到 AstrBot 上，并实现每个接口。"""

    def __init__(self, plugin: "WhaleWakePlugin"):
        self.plugin = plugin

    # ------------------------------------------------------------ 注册

    def _routes(self) -> list[tuple[str, str, Callable[[], Awaitable[dict]], str]]:
        return [
            ("overview", "GET", self.overview, "鲸醒：睡眠状态、黑名单与待唤醒"),
            ("unblock", "POST", self.unblock, "鲸醒：管理页解封（逃生口）"),
            ("wake/cancel", "POST", self.cancel_wake, "鲸醒：取消待唤醒"),
            ("actions", "GET", self.actions, "鲸醒：按时间段与动作筛选行动记录"),
        ]

    def register(self) -> None:
        context = self.plugin.context
        register = getattr(context, "register_web_api", None)
        if not callable(register):
            logger.info(
                LOG_PREFIX
                + "当前 AstrBot 版本不支持插件 Web 接口，鲸醒管理页不可用"
                "（需要 v4.24.1 及以上），聊天功能不受影响"
            )
            return
        # 插件重载时旧实例的路由可能还在，先清掉再挂新的
        self._purge_routes()
        for path, method, handler, desc in self._routes():
            register(ROUTE_PREFIX + path, self._wrap(handler), [method], desc)

    def unregister(self) -> None:
        self._purge_routes()

    def _purge_routes(self) -> None:
        apis = getattr(self.plugin.context, "registered_web_apis", None)
        if isinstance(apis, list):
            apis[:] = [
                api
                for api in apis
                if not str(api[0] if api else "").startswith(ROUTE_PREFIX)
            ]

    @staticmethod
    def _wrap(handler: Callable[[], Awaitable[dict]]):
        async def view(*_args, **_kwargs):
            try:
                return await handler()
            except ApiError as exc:
                return _error(str(exc))
            except Exception:  # noqa: BLE001 - 接口异常不能打断面板
                logger.error(LOG_PREFIX + "鲸醒管理接口出错", exc_info=True)
                return _error("服务器内部错误，详情见 AstrBot 日志")

        view.__name__ = f"whale_wake_{handler.__name__}"
        return view

    # ------------------------------------------------------------ 接口

    async def overview(self) -> dict:
        """当前睡眠状态、待唤醒列表与拉黑名单。"""
        runtime = self.plugin.wake_runtime
        store = self.plugin.store
        pending = runtime.pending_view()
        blocks = store.list_blocks()
        sleep_until = runtime.sleep_until()
        return _ok(
            {
                "sleeping": runtime.is_sleeping(),
                "sleepUntil": (
                    format_ts(sleep_until) if sleep_until is not None else ""
                ),
                "pendingCount": len(pending),
                "blockedCount": len(blocks),
                "pending": pending,
                "blocked": [_block_info(record) for record in blocks],
                "actionLabels": ACTION_LABELS,
                "serverTime": time.strftime("%Y-%m-%d %H:%M"),
            }
        )

    async def unblock(self) -> dict:
        """管理页的解封入口：按机器人 + QQ 号解除一条拉黑。"""
        body = await _body()
        platform_id = _text(body.get("platformId")).strip()
        sender_id = _text(body.get("senderId")).strip()
        if not platform_id or not sender_id:
            raise ApiError("platformId 和 senderId 都要填。")
        record = self.plugin.store.get_block(platform_id, sender_id)
        if record is None:
            raise ApiError("黑名单里没有这个人。")
        if not await self.plugin._unblock_peer(platform_id, sender_id, actor_name=OPERATOR_DASHBOARD):
            raise ApiError("黑名单里没有这个人。")
        name = record.peer_name or sender_id
        return _ok({"message": f"已解除 {name} 的拉黑。"})

    async def cancel_wake(self) -> dict:
        """按编号取消一条待唤醒；和 whale_cancel_wakeup 工具走同一套逻辑。"""
        body = await _body()
        try:
            pending_id = int(body.get("id"))
        except (TypeError, ValueError):
            raise ApiError("待唤醒编号不对。") from None
        message = self.plugin.wake_runtime.cancel(pending_id, actor_name=OPERATOR_DASHBOARD)
        if message == "没有这个唤醒。":
            raise ApiError(message)
        return _ok({"message": message})

    async def actions(self) -> dict:
        """按时间段与动作筛选行动记录，最多 50 条。"""
        start_text = _query("start").strip()
        end_text = _query("end").strip()
        try:
            start = parse_time(start_text)
            end = parse_time(end_text, end_of_day=True)
        except ValueError as exc:
            raise ApiError(str(exc)) from None
        if start is not None and end is not None and start > end:
            raise ApiError("开始时间晚于结束时间。")
        action = _query("action").strip()
        if action and action not in ACTION_LABELS:
            raise ApiError("不知道这个动作类型。")
        try:
            limit = int(_query("limit", str(DEFAULT_LOG_LIMIT)))
        except (TypeError, ValueError):
            limit = DEFAULT_LOG_LIMIT
        limit = max(1, min(limit, MAX_LOG_LIMIT))
        records = self.plugin.store.query_actions(
            start, end, limit, action=action or None
        )
        return _ok(
            {
                "records": [_action_info(record) for record in records],
                "labels": ACTION_LABELS,
                "limit": limit,
                # 页面据此显示「仅显示近 N 天」；0 表示永久保留
                "keepDays": read_action_keep_days(self.plugin.config),
            }
        )
